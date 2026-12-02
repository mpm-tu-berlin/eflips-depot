"""Rotations that start at one depot and end at another one."""

from datetime import datetime, timedelta, timezone
from typing import Dict, List

import pytest
from eflips.model import (
    Area,
    AreaType,
    AssocPlanProcess,
    AssocRouteStation,
    Depot,
    Event,
    Line,
    Plan,
    Process,
    Rotation,
    Route,
    Scenario,
    Station,
    StopTime,
    Trip,
    TripType,
    Vehicle,
    VehicleType,
)
from geoalchemy2.shape import from_shape
from shapely import Point

from eflips.depot.api import (
    UnbalancedDepotsException,
    depot_flow_balance,
    generate_depot_layout,
    generate_depot_optimal_size,
    simple_consumption_simulation,
    simulate_scenario,
)
from tests.api.test_api import TestHelpers

DAYS = 3


def build_scenario(
    session,
    scenario: Scenario,
    per_day: Dict[str, int],
    with_depots: bool = True,
) -> None:
    """
    Fill a scenario with two depot stations "A" and "B" and a terminus "T".

    :param per_day: The number of rotations for each day, for each of "AA", "BB", "AB" and "BA": the stations a
        rotation starts and ends at.
    :param with_depots: Whether to create a depot at each of "A" and "B".
    """
    vehicle_type = VehicleType(
        scenario=scenario,
        name="Bus",
        battery_capacity=300,
        charging_curve=[[0, 150], [1, 150]],
        opportunity_charging_capable=False,
        consumption=1,
        length=12,
        width=2.5,
        height=3,
    )
    session.add(vehicle_type)
    line = Line(scenario=scenario, name="Line", name_short="L")
    session.add(line)

    stations = {}
    for i, name in enumerate(["A", "B", "T"]):
        stations[name] = Station(
            scenario=scenario,
            name=f"Station {name}",
            name_short=name,
            geom=from_shape(Point(13 + i * 0.1, 52, 0), srid=4326),
            is_electrified=False,
        )
        session.add(stations[name])

    routes = {}
    for start, end in [("A", "T"), ("T", "A"), ("B", "T"), ("T", "B")]:
        route = Route(
            scenario=scenario,
            name=f"{start} -> {end}",
            name_short=f"{start}{end}",
            departure_station=stations[start],
            arrival_station=stations[end],
            line=line,
            distance=10000,
        )
        route.assoc_route_stations = [
            AssocRouteStation(
                scenario=scenario,
                station=stations[start],
                route=route,
                elapsed_distance=0,
            ),
            AssocRouteStation(
                scenario=scenario,
                station=stations[end],
                route=route,
                elapsed_distance=10000,
            ),
        ]
        session.add(route)
        routes[(start, end)] = route

    first_day = datetime(2024, 1, 1, tzinfo=timezone.utc)
    for day in range(DAYS):
        number = 0
        for start_end, count in per_day.items():
            start, end = start_end
            for i in range(count):
                rotation = Rotation(
                    scenario=scenario,
                    vehicle_type=vehicle_type,
                    allow_opportunity_charging=False,
                    name=f"Day {day} {start_end} {i}",
                )
                session.add(rotation)
                # Six times to the terminus and back. The last trip goes to where the rotation ends.
                time = first_day + timedelta(days=day, hours=6, minutes=20 * number)
                for leg in range(12):
                    if leg % 2 == 0:
                        route = routes[(start, "T")]
                    elif leg == 11:
                        route = routes[("T", end)]
                    else:
                        route = routes[("T", start)]
                    trip = Trip(
                        scenario=scenario,
                        route=route,
                        trip_type=TripType.PASSENGER,
                        departure_time=time,
                        arrival_time=time + timedelta(minutes=30),
                        rotation=rotation,
                    )
                    trip.stop_times = [
                        StopTime(
                            scenario=scenario,
                            station=route.departure_station,
                            arrival_time=time,
                        ),
                        StopTime(
                            scenario=scenario,
                            station=route.arrival_station,
                            arrival_time=time + timedelta(minutes=30),
                        ),
                    ]
                    session.add(trip)
                    time += timedelta(minutes=30)
                number += 1

    if with_depots:
        for name in ["A", "B"]:
            depot = Depot(
                scenario=scenario,
                name=f"Depot {name}",
                name_short=f"D{name}",
                station=stations[name],
            )
            plan = Plan(scenario=scenario, name=f"Plan {name}")
            depot.default_plan = plan
            waiting = Area(
                scenario=scenario,
                name=f"{name} Waiting",
                depot=depot,
                area_type=AreaType.DIRECT_ONESIDE,
                capacity=30,
            )
            cleaning = Area(
                scenario=scenario,
                name=f"{name} Cleaning",
                depot=depot,
                area_type=AreaType.DIRECT_ONESIDE,
                capacity=5,
                vehicle_type=vehicle_type,
            )
            charging = Area(
                scenario=scenario,
                name=f"{name} Charging",
                depot=depot,
                area_type=AreaType.DIRECT_ONESIDE,
                capacity=30,
                vehicle_type=vehicle_type,
            )
            clean = Process(
                name=f"{name} Clean",
                scenario=scenario,
                dispatchable=False,
                duration=timedelta(minutes=30),
            )
            charge = Process(
                name=f"{name} Charge",
                scenario=scenario,
                dispatchable=False,
                electric_power=150,
            )
            standby = Process(
                name=f"{name} Standby departure",
                scenario=scenario,
                dispatchable=True,
            )
            cleaning.processes.append(clean)
            charging.processes.append(charge)
            charging.processes.append(standby)
            session.add_all(
                [depot, plan, waiting, cleaning, charging, clean, charge, standby]
            )
            session.add_all(
                [
                    AssocPlanProcess(
                        scenario=scenario, process=process, plan=plan, ordinal=ordinal
                    )
                    for ordinal, process in enumerate([clean, charge, standby])
                ]
            )
    session.commit()


def simulate(session, scenario: Scenario) -> None:
    """The simulations in their usual order."""
    simple_consumption_simulation(scenario, initialize_vehicles=True)
    simulate_scenario(scenario)
    session.commit()
    session.expire_all()
    simple_consumption_simulation(scenario, initialize_vehicles=False)
    session.commit()
    session.expire_all()


def check_vehicles_stay_where_they_are(session, scenario: Scenario) -> None:
    """
    Each vehicle is in the depot its last rotation ended at, and starts its next rotation from there.
    """
    depot_of_station = {
        depot.station_id: depot
        for depot in session.query(Depot).filter(Depot.scenario_id == scenario.id)
    }
    rotations = session.query(Rotation).filter(Rotation.scenario_id == scenario.id)
    assert all(rotation.vehicle_id is not None for rotation in rotations)

    for vehicle in session.query(Vehicle).filter(Vehicle.scenario_id == scenario.id):
        its_rotations: List[Rotation] = sorted(
            vehicle.rotations, key=lambda rotation: rotation.trips[0].departure_time
        )
        depot_events = (
            session.query(Event)
            .filter(Event.vehicle_id == vehicle.id, Event.area_id.isnot(None))
            .all()
        )
        for i, rotation in enumerate(its_rotations):
            end_station_id = rotation.trips[-1].route.arrival_station_id
            end_time = rotation.trips[-1].arrival_time
            if i + 1 < len(its_rotations):
                next_trip = its_rotations[i + 1].trips[0]
                assert next_trip.route.departure_station_id == end_station_id
                next_time = next_trip.departure_time
            else:
                next_time = datetime.max.replace(tzinfo=timezone.utc)

            events_after = [
                event
                for event in depot_events
                if end_time <= event.time_start < next_time
            ]
            assert len(events_after) > 0
            for event in events_after:
                assert event.area.depot == depot_of_station[end_station_id]
                assert event.station_id is None or event.station_id == end_station_id


class TestAsymmetricRotations(TestHelpers):
    def vehicle_count(self, session, scenario: Scenario) -> int:
        return session.query(Vehicle).filter(Vehicle.scenario_id == scenario.id).count()

    def test_same_depot(self, session, scenario):
        """The usual case, to compare the others with."""
        build_scenario(session, scenario, {"AA": 4, "BB": 4})
        simulate(session, scenario)

        assert self.vehicle_count(session, scenario) == 8
        check_vehicles_stay_where_they_are(session, scenario)

    def test_other_depot(self, session, scenario):
        """Each day, two vehicles go from each depot to the other one."""
        build_scenario(session, scenario, {"AA": 2, "BB": 2, "AB": 2, "BA": 2})
        assert all(
            surplus == 0
            for surplus in depot_flow_balance(scenario.id, session).values()
        )
        simulate(session, scenario)

        # No more vehicles than if each of them came back to its depot
        assert self.vehicle_count(session, scenario) == 8
        check_vehicles_stay_where_they_are(session, scenario)

        # Some vehicles have been in both depots
        depots_of_vehicle = {}
        for event in session.query(Event).filter(
            Event.scenario_id == scenario.id, Event.area_id.isnot(None)
        ):
            depots_of_vehicle.setdefault(event.vehicle_id, set()).add(
                event.area.depot_id
            )
        assert sum(1 for depots in depots_of_vehicle.values() if len(depots) == 2) == 4

    def test_only_other_depot(self, session, scenario):
        """No rotation ends at the depot it started at."""
        build_scenario(session, scenario, {"AB": 2, "BA": 2})
        simulate(session, scenario)

        assert self.vehicle_count(session, scenario) == 4
        check_vehicles_stay_where_they_are(session, scenario)

    @pytest.mark.parametrize(
        "per_day", [{"AA": 4, "BB": 4, "AB": 1}, {"AA": 2, "BB": 4, "AB": 2}, {"AB": 4}]
    )
    def test_unbalanced(self, session, scenario, per_day):
        """More vehicles go from A to B than come back."""
        build_scenario(session, scenario, per_day)
        simple_consumption_simulation(scenario, initialize_vehicles=True)

        balance = {
            depot.name_short: surplus
            for (depot, _), surplus in depot_flow_balance(scenario.id, session).items()
        }
        assert balance == {
            "DA": -DAYS * per_day["AB"],
            "DB": DAYS * per_day["AB"],
        }

        with pytest.raises(UnbalancedDepotsException) as exception_info:
            simulate_scenario(scenario)
        assert len(exception_info.value.imbalance) == 2
        assert "Depot A" in str(exception_info.value)

    def test_generate_depot_layout(self, session, scenario):
        """The simple layout counts a rotation at both of its depots."""
        build_scenario(
            session,
            scenario,
            {"AA": 2, "BB": 2, "AB": 2, "BA": 2},
            with_depots=False,
        )
        generate_depot_layout(scenario, charging_power=150)
        session.commit()

        depots = session.query(Depot).filter(Depot.scenario_id == scenario.id).all()
        assert sorted(depot.station.name_short for depot in depots) == ["A", "B"]

        simulate(session, scenario)
        assert self.vehicle_count(session, scenario) == 8
        check_vehicles_stay_where_they_are(session, scenario)

    def test_generate_depot_optimal_size_refuses(self, session, scenario):
        """Finding the size of a depot is not there yet for such rotations. It says so."""
        build_scenario(
            session,
            scenario,
            {"AA": 2, "BB": 2, "AB": 2, "BA": 2},
            with_depots=False,
        )
        simple_consumption_simulation(scenario, initialize_vehicles=True)
        with pytest.raises(ValueError, match="not supported"):
            generate_depot_optimal_size(scenario)
