"""This package contains the private API for the depot-related functionality in eFLIPS."""
import logging
import math
from dataclasses import dataclass
from datetime import timedelta
from enum import Enum, auto
from typing import Collection, Dict, List, Tuple, Optional

import numpy as np
import sqlalchemy.orm
from eflips.model import (
    Scenario,
    AssocPlanProcess,
    Area,
    AssocAreaProcess,
    Event,
    Process,
    Depot,
    Plan,
    AreaType,
    Rotation,
    Route,
    Trip,
    Station,
    VehicleType,
    Vehicle,
    EventType,
    EnergySource,
)
from sqlalchemy import or_
from sqlalchemy.orm import Session

from eflips.depot.api.private.results_to_database import (
    DelayedTripException,
)


class MissingVehicleDimensionError(ValueError):
    pass


@dataclass
class AreaInformation:
    """"""

    area_type: AreaType
    """Type of the area, defined in AreaType enum."""
    capacity: int
    """Capacity of the area."""
    block_length: int | None
    """Block length of the area in number of buses.

    Only needed for AreaType.LINE.
    """
    power: float
    """Charging power of the area in kW."""
    vehicle_type_id: int
    """Vehicle type ID of the area."""

    def __init__(self, area_type, capacity, power, vehicle_type_id, block_length=None):
        self.area_type = area_type
        self.capacity = capacity
        self.block_length = block_length
        self.power = power
        self.vehicle_type_id = vehicle_type_id
        # do some simple validation here
        if self.area_type == AreaType.LINE and (
            self.block_length is None
            or self.block_length <= 0
            or self.capacity % self.block_length != 0
        ):
            raise ValueError(
                "Block length must be a positive integer for LINE areas, "
                "and must be multiple of the standard block length."
            )
        if self.area_type != AreaType.LINE and self.block_length is not None:
            raise ValueError("Block length must be None for non-LINE areas.")

        if self.capacity <= 0:
            raise ValueError("Capacity must be a positive integer.")
        if self.power <= 0:
            raise ValueError("Power must be a positive float.")
        if self.vehicle_type_id <= 0:
            raise ValueError("Vehicle type ID must be a positive integer.")


@dataclass
class DepotConfigurationWish:

    """"""

    station_id: int
    """ID of the station where the depot should be located."""
    auto_generate: bool
    """True if the depot should be auto-generated, False if the depot should be created from user input."""
    default_power: float | None
    """Default charging power in kW for auto-generated depots."""
    standard_block_length: int | None
    """Default number of vehicles in a line for auto-generated depots."""
    cleaning_slots: int | None
    """Number of cleaning slots for auto-generated depots."""
    cleaning_duration: timedelta | None
    """Duration of the cleaning process for auto-generated depots."""
    shunting_slots: int | None
    """Duration of the shunting process for auto-generated depots."""
    shunting_duration: timedelta | None
    """Duration of the shunting process for auto-generated depots."""
    areas: list[AreaInformation] | None  #
    """List of AreaInformation objects representing charging area configurations for user-defined depots."""

    def __init__(
        self,
        station_id,
        auto_generate: bool = False,
        default_power: float | None = None,
        standard_block_length: int | None = None,
        cleaning_slots: int | None = None,
        cleaning_duration: timedelta | None = None,
        shunting_slots: int | None = None,
        shunting_duration: timedelta | None = None,
        areas: list[AreaInformation] | None = None,
    ):
        self.station_id = station_id
        self.auto_generate = auto_generate
        self.default_power = default_power
        self.standard_block_length = standard_block_length
        self.cleaning_slots = cleaning_slots
        self.cleaning_duration = cleaning_duration
        self.shunting_slots = shunting_slots
        self.shunting_duration = shunting_duration
        self.areas = areas

        if self.auto_generate is True:
            assert (
                self.default_power is not None
            ), "default_power must be provided if auto_generate is True"
            assert (
                self.standard_block_length is not None
            ), "standard_block_length must be provided if auto_generate is True"

            assert (
                self.cleaning_slots is None
            ), "cleaning_slots cannot be provided if auto_generate is True"
            assert (
                self.cleaning_duration is None
            ), "cleaning_duration cannot be provided if auto_generate is True"
            assert (
                self.shunting_slots is None
            ), "shunting_slots cannot be provided if auto_generate is True"
            assert (
                self.shunting_duration is None
            ), "shunting_duration cannot be provided if auto_generate is True"

            assert not areas, "areas cannot be provided if auto_generate is True"


def delete_depots(scenario: Scenario, session: Session) -> None:
    """This function deletes all depot-related data from the database for a given scenario.

    Used before a new depot in this scenario is created.

    :param scenario: The scenario to be simulated
    :param session: The database session

    :return: None. The depot-related data will be deleted from the database.
    """

    # Delete assocs
    session.query(AssocPlanProcess).filter(
        AssocPlanProcess.scenario_id == scenario.id
    ).delete()
    list_of_area = session.query(Area).filter(Area.scenario_id == scenario.id).all()

    for area in list_of_area:
        session.query(AssocAreaProcess).filter(
            AssocAreaProcess.area_id == area.id
        ).delete()
        session.query(Event).filter(Event.area_id == area.id).delete()

    # delete processes
    session.query(Process).filter(Process.scenario_id == scenario.id).delete()

    # delete areas
    session.query(Area).filter(Area.scenario_id == scenario.id).delete()
    # delete depot
    session.query(Depot).filter(Depot.scenario_id == scenario.id).delete()
    # delete plan
    session.query(Plan).filter(Plan.scenario_id == scenario.id).delete()

    # The stations that are loaded would still point to their deleted depot
    for instance in list(session.identity_map.values()):
        if isinstance(instance, Station):
            session.expire(instance, ["depot"])


def _time_to_seconds(t) -> int:
    """Convert a time object to seconds since midnight."""
    return t.hour * 3600 + t.minute * 60 + t.second


def _resolve_entry_filter_and_remap_processes(
    area: Area, scenario: Scenario, available_processes: list
) -> tuple:
    """Return (entry_filter dict, remapped available_processes list).

    Charging process IDs are replaced with per-vehicle-type variants
    (e.g. "42" -> "42vt7", "42vt9", ...).
    """
    if area.vehicle_type_id is not None:
        allowed_vt_ids = [str(area.vehicle_type_id)]
    else:
        # TODO: refueling workaround should use a proper tag/attribute, not a name check
        if area.name and "refueling" in area.name.lower():
            allowed_vt_ids = [
                str(vt.id)
                for vt in scenario.vehicle_types
                if vt.energy_source == EnergySource.DIESEL
            ]
        else:
            allowed_vt_ids = [str(vt.id) for vt in scenario.vehicle_types]

    entry_filter = {"filter_names": ["vehicle_type"], "vehicle_types": allowed_vt_ids}

    remapped = []
    for process in area.processes:
        pid = str(process.id)
        if process_type(process) == ProcessType.CHARGING:
            remapped.extend(pid + "vt" + vt_id for vt_id in allowed_vt_ids)
        else:
            remapped.append(pid)

    return entry_filter, remapped


def _build_area_entries(depot: Depot, template_resources: dict) -> tuple:
    """Phase 1: build raw area dicts and collect unique processes (in encounter order)."""
    areas: dict = {}
    seen_process_ids: set = set()
    seen_processes: list = []
    scenario = depot.scenario

    for area in depot.areas:
        area_key = str(area.id)
        entry_filter, available = _resolve_entry_filter_and_remap_processes(
            area, scenario, [str(p.id) for p in area.processes]
        )

        entry: dict = {
            "typename": "LineArea" if area.area_type == AreaType.LINE else "DirectArea",
            "capacity": area.capacity,
            "available_processes": available,
            "issink": any(
                process_type(p) == ProcessType.STANDBY_DEPARTURE for p in area.processes
            ),
            "entry_filter": entry_filter,
        }
        if area.area_type == AreaType.LINE:
            entry["row_count"] = area.row_count

        # Charging interfaces — expect at most one charging process per area
        charging_procs = [
            p for p in area.processes if process_type(p) == ProcessType.CHARGING
        ]
        if charging_procs:
            if len(charging_procs) > 1:
                logging.warning(
                    "Area %s has multiple charging processes; only the first is used for CIs.",
                    area_key,
                )
            ci_ids = []
            for _ in range(area.capacity):
                ci_id = f"ci_{len(template_resources)}"
                template_resources[ci_id] = {
                    "typename": "DepotChargingInterface",
                    "max_power": charging_procs[0].electric_power,
                }
                ci_ids.append(ci_id)
            entry["charging_interfaces"] = ci_ids

        areas[area_key] = entry

        for p in area.processes:
            if p.id not in seen_process_ids:
                seen_process_ids.add(p.id)
                seen_processes.append(p)

    return areas, seen_processes


def _expand_line_areas(areas: dict) -> dict:
    """Phase 2: replace each LineArea entry with row_count individual row entries."""
    result = {}
    for name, area in areas.items():
        if area["typename"] != "LineArea":
            result[name] = area
            continue

        row_count = area["row_count"]
        capacity_per_row = area["capacity"] // row_count
        ci_list = area.get("charging_interfaces", [])

        for i in range(row_count):
            row_entry: dict = {
                "typename": "LineArea",
                "capacity": capacity_per_row,
                "available_processes": area["available_processes"],
                "issink": area["issink"],
                "entry_filter": area["entry_filter"],
            }
            if ci_list:
                row_entry["charging_interfaces"] = ci_list[
                    i * capacity_per_row : (i + 1) * capacity_per_row
                ]
            result[f"{name}_row_{i}"] = row_entry

    return result


def _build_process_entries(processes: list, scenario: Scenario, template: dict) -> None:
    """Phase 3: fill template['processes'], ['resources'], and ['resource_switches']."""
    for process in processes:
        pid = str(process.id)
        base: dict = {
            "typename": "",
            "dur": int(process.duration.total_seconds()) if process.duration else None,
            "ismandatory": True,
            "vehicle_filter": {},
            "cancellable_for_dispatch": process.dispatchable,
        }

        # TODO: refueling workaround — replace with a proper attribute/tag on the process
        if process.name and "refueling" in process.name.lower():
            base["vehicle_filter"] = {
                "filter_names": ["vehicle_type"],
                "vehicle_types": [
                    str(vt.id)
                    for vt in scenario.vehicle_types
                    if vt.energy_source == EnergySource.DIESEL
                ],
            }

        match process_type(process):
            case ProcessType.SERVICE:
                resource_key = "workers_service" + pid
                base["typename"] = "Serve"
                base["required_resources"] = [resource_key]
                template["resources"][resource_key] = {
                    "typename": "DepotResource",
                    "capacity": sum(a.capacity for a in process.areas),
                }
                if process.availability:
                    breaks = [
                        (_time_to_seconds(s), _time_to_seconds(e))
                        for s, e in process._generate_break_intervals()
                    ]
                    template["resource_switches"]["service_switch_" + pid] = {
                        "resource": resource_key,
                        "breaks": breaks,
                        "preempt": process.preemptable
                        if process.preemptable is not None
                        else True,
                        # Strength 'full' means all workers can take a break at the same time
                        "strength": "full",
                        # Resume set to True means that the process will continue after the break
                        "resume": True,
                        # Priority -3 means this process has the highest priority
                        "priority": -3,
                    }
                template["processes"][pid] = base

            case ProcessType.CHARGING:
                # For each vehicle type, create a unique charging process with that type's
                # charging curve. The generic pid entry is intentionally not added.
                for vt in scenario.vehicle_types:
                    vt_entry = base.copy()
                    vt_entry["typename"] = "ChargeEquationSteps"
                    vt_entry["vehicle_filter"] = {
                        "filter_names": ["vehicle_type"],
                        "vehicle_types": [str(vt.id)],
                    }
                    vt_entry["peq_name"] = "charging_curve_power"
                    vt_entry["peq_params"] = {
                        "soc": [pair[0] for pair in vt.charging_curve],
                        "power": [pair[1] for pair in vt.charging_curve],
                        "precision": 0.01,
                    }
                    del vt_entry["dur"]
                    template["processes"][pid + "vt" + str(vt.id)] = vt_entry

            case ProcessType.STANDBY | ProcessType.STANDBY_DEPARTURE:
                base["typename"] = "Standby"
                base["dur"] = 0
                template["processes"][pid] = base

            case ProcessType.PRECONDITION:
                base["typename"] = "Precondition"
                base["power"] = process.electric_power
                template["processes"][pid] = base

            case _:
                raise ValueError(f"Invalid process type: {process_type(process).name}")


def _build_groups_and_plan(depot: Depot, template: dict) -> None:
    """Phase 4: build groups and the default activity plan.

    Groups collect areas that share the same process role (e.g. all charging areas).
    The plan's location list mirrors the order of processes in the depot's default plan.
    """
    template["plans"]["default"] = {"typename": "DefaultActivityPlan", "locations": []}

    for process in depot.default_plan.processes:
        if not process.areas:
            continue

        group_name = f"{process.name}_group"
        non_line_areas = [
            str(a.id) for a in process.areas if a.area_type != AreaType.LINE
        ]
        group: dict = {"typename": "AreaGroup", "stores": non_line_areas}

        for area in process.areas:
            if area.area_type == AreaType.LINE:
                group["stores"].extend(
                    f"{area.id}_row_{i}" for i in range(area.row_count)
                )

        if process_type(process) == ProcessType.STANDBY_DEPARTURE:
            group["typename"] = "ParkingAreaGroup"
            group["parking_strategy_name"] = "LINEFIRST"

        template["groups"][group_name] = group
        template["plans"]["default"]["locations"].append(group_name)


def depot_to_template(depot: Depot) -> Dict[str, str | Dict[str, str | int]]:
    """
    Converts the depot to a template for internal use in the simulation core.

    :return: A dict that can be consumed by eFLIPS-Depot.
    """
    template: dict = {
        "templatename_display": depot.name,
        "general": {
            "depotID": str(depot.id),
            "dispatch_strategy_name": "SMART",
        },
        "resources": {},
        "resource_switches": {},
        "processes": {},
        "areas": {},
        "groups": {},
        "plans": {},
    }

    # Phase 1: build area dicts and collect unique processes
    template["areas"], seen_processes = _build_area_entries(
        depot, template["resources"]
    )

    # Phase 2: expand LINE areas into individual row entries
    template["areas"] = _expand_line_areas(template["areas"])

    # Phase 3: build process entries
    _build_process_entries(seen_processes, depot.scenario, template)

    # Phase 4: build groups and plan
    _build_groups_and_plan(depot, template)

    return template


def find_first_last_stop_for_rotation_id(
    rotation: Rotation, session: sqlalchemy.orm.session.Session
) -> Tuple[Station, Station, VehicleType]:
    """
    Identifies the first stop, last stop and vehicle type for a given rotation.

    :param rotation: An :class:`eflips.model.Rotation` object
    :param session: An SQLAlchemy session object to the database
    :return: A tuple of the first stop, last stop and vehicle type
    """

    first_stop = rotation.trips[0].route.departure_station
    last_stop = rotation.trips[-1].route.arrival_station
    vehicle_type = rotation.vehicle_type
    return first_stop, last_stop, vehicle_type


def rotations_with_their_ends(
    scenario_id: int,
    session: sqlalchemy.orm.session.Session,
    rotation_ids: Optional[Collection[int]] = None,
) -> List[Rotation]:
    """
    Load the rotations of a scenario with what :attr:`eflips.model.Rotation.start_depot` and
    :attr:`eflips.model.Rotation.end_depot` need, so that reading these does not query once for each rotation.

    :param scenario_id: The id of the scenario
    :param session: An SQLAlchemy session object
    :param rotation_ids: An optional collection of rotation ids. If given, only these rotations are loaded.
    :return: The rotations
    """
    # The depot of a station is read anew (`populate_existing`): the session may have loaded the station before
    # its depot was created or deleted, e.g. by a query that does not go through the session's objects.
    trip_route = sqlalchemy.orm.joinedload(Rotation.trips).joinedload(Trip.route)
    rotations = (
        session.query(Rotation)
        .filter(Rotation.scenario_id == scenario_id)
        .options(
            trip_route.joinedload(Route.departure_station).joinedload(Station.depot)
        )
        .options(trip_route.joinedload(Route.arrival_station).joinedload(Station.depot))
        .options(sqlalchemy.orm.joinedload(Rotation.vehicle_type))
        .populate_existing()
    )
    if rotation_ids is not None:
        rotations = rotations.filter(Rotation.id.in_(rotation_ids))
    return list(rotations.all())


def group_rotations_by_start_end_stop(
    scenario_id: int,
    session: sqlalchemy.orm.session.Session,
    rotation_ids: Optional[Collection[int]] = None,
) -> Dict[Tuple[Station, Station], Dict[VehicleType, List[Rotation]]]:
    """
    For a given scenario, create a list of rotations and group them by their start and end stops.

    :param session: An SQLAlchemy session object
    :param rotation_ids: An optional collection of rotation ids. If given, only these rotations are loaded and
        grouped. This avoids loading the whole scenario's rotations (with their trips and routes) when only a
        subset is of interest.
    :return: A dictionary of rotations grouped by their start and end stops, with each group further grouped by vehicle
        type.
    """
    rotations = (
        session.query(Rotation)
        .filter(Rotation.scenario_id == scenario_id)
        .options(sqlalchemy.orm.joinedload(Rotation.trips).joinedload(Trip.route))
        .options(sqlalchemy.orm.joinedload(Rotation.vehicle_type))
    )
    if rotation_ids is not None:
        rotations = rotations.filter(Rotation.id.in_(rotation_ids))
    grouped_rotations: Dict[
        Tuple[Station, Station], Dict[VehicleType, List[Rotation]]
    ] = {}
    for rotation in rotations:
        first_stop, last_stop, vehicle_type = find_first_last_stop_for_rotation_id(
            rotation, session
        )
        if (first_stop, last_stop) not in grouped_rotations:
            grouped_rotations[(first_stop, last_stop)] = {}
        if vehicle_type not in grouped_rotations[(first_stop, last_stop)]:
            grouped_rotations[(first_stop, last_stop)][vehicle_type] = []
        grouped_rotations[(first_stop, last_stop)][vehicle_type].append(rotation)

    return grouped_rotations


class UnbalancedDepotsException(ValueError):
    """
    Over the schedule, a depot receives more (or fewer) vehicles of a type than leave it.

    The simulation repeats the schedule, so such a depot would fill up (or run out of vehicles).
    """

    def __init__(self, imbalance: Dict[Tuple[Depot, VehicleType], int]):
        self.imbalance = imbalance
        """The surplus of arriving over departing rotations, for each depot and vehicle type where it is not zero."""
        super().__init__()

    def __str__(self) -> str:
        entries = "; ".join(
            f"depot {depot.id} ({depot.name}), vehicle type {vehicle_type.id} ({vehicle_type.name}): "
            f"{abs(surplus)} more rotation(s) {'end' if surplus > 0 else 'start'} than "
            f"{'start' if surplus > 0 else 'end'} there"
            for (depot, vehicle_type), surplus in self.imbalance.items()
        )
        return (
            "The rotations do not return as many vehicles to each depot as they take from it. As the schedule is "
            f"repeated, the depots cannot be simulated: {entries}. Add trips that bring the vehicles back."
        )


def depot_flow_balance(
    scenario_id: int,
    session: sqlalchemy.orm.session.Session,
    rotation_ids: Optional[Collection[int]] = None,
    rotations: Optional[List[Rotation]] = None,
) -> Dict[Tuple[Depot, VehicleType], int]:
    """
    For each depot and vehicle type, count the rotations that end at the depot minus those that start there.

    A rotation may start at one depot and end at another one. Over the whole schedule, each depot must then get back
    as many vehicles of each type as it sends out: a positive number here is a depot that fills up, a negative one a
    depot that runs out of vehicles.

    :param scenario_id: The id of the scenario
    :param session: An SQLAlchemy session object
    :param rotation_ids: An optional collection of rotation ids. If given, only these rotations are counted.
    :param rotations: The rotations, if :func:`rotations_with_their_ends` has loaded them already. Then `rotation_ids`
        is not used.
    :return: A dictionary with the surplus of ending over starting rotations for each depot and vehicle type that has
        got at least one rotation. Ends of a rotation at a station without a depot are not counted.
    """
    if rotations is None:
        rotations = rotations_with_their_ends(scenario_id, session, rotation_ids)
    balance: Dict[Tuple[Depot, VehicleType], int] = {}
    for rotation in rotations:
        for depot, change in ((rotation.start_depot, -1), (rotation.end_depot, 1)):
            if depot is not None:
                key = (depot, rotation.vehicle_type)
                balance[key] = balance.get(key, 0) + change
    return balance


def group_rotations_by_start_depot(
    scenario_id: int,
    session: sqlalchemy.orm.session.Session,
    rotation_ids: Optional[Collection[int]] = None,
    rotations: Optional[List[Rotation]] = None,
) -> Dict[Depot, Dict[VehicleType, List[Rotation]]]:
    """
    Group the rotations by the depot they start at (the one their vehicle comes from), then by vehicle type.

    :param scenario_id: The id of the scenario
    :param session: An SQLAlchemy session object
    :param rotation_ids: An optional collection of rotation ids. If given, only these rotations are grouped.
    :param rotations: The rotations, if :func:`rotations_with_their_ends` has loaded them already. Then `rotation_ids`
        is not used.
    :return: A dictionary of the rotations for each depot and vehicle type. Rotations that do not start at a depot are
        left out.
    """
    if rotations is None:
        rotations = rotations_with_their_ends(scenario_id, session, rotation_ids)
    grouped: Dict[Depot, Dict[VehicleType, List[Rotation]]] = {}
    for rotation in rotations:
        depot = rotation.start_depot
        if depot is not None:
            grouped.setdefault(depot, {}).setdefault(rotation.vehicle_type, []).append(
                rotation
            )
    return grouped


def check_depot_flow_balance(
    scenario_id: int,
    session: sqlalchemy.orm.session.Session,
    rotation_ids: Optional[Collection[int]] = None,
    rotations: Optional[List[Rotation]] = None,
) -> None:
    """
    Make sure each depot gets back as many vehicles of each type as it sends out.

    :param scenario_id: The id of the scenario
    :param session: An SQLAlchemy session object
    :param rotation_ids: An optional collection of rotation ids. If given, only these rotations are counted.
    :param rotations: The rotations, if :func:`rotations_with_their_ends` has loaded them already. Then `rotation_ids`
        is not used.
    :raises UnbalancedDepotsException: If this is not the case. See :func:`depot_flow_balance`.
    """
    imbalance = {
        key: surplus
        for key, surplus in depot_flow_balance(
            scenario_id, session, rotation_ids=rotation_ids, rotations=rotations
        ).items()
        if surplus != 0
    }
    if len(imbalance) > 0:
        raise UnbalancedDepotsException(imbalance)


class ProcessType(Enum):
    """This class represents the types of a process in eFLIPS-Depot."""

    SERVICE = auto()
    """This process represents a bus service by workers.

    It does not require a charging_power and has a fixed
    duration.
    """
    CHARGING = auto()
    """This process represents a bus charging process.

    It requires a charging_power and has no fixed duration.
    """
    STANDBY = auto()
    """This process represents an arriving bus that is waiting for a service. It does not require a charging_power.

    and has no fixed duration.
    """
    STANDBY_DEPARTURE = auto()
    """This process represents a bus ready for departure.

    It does not require a charging_power and has no fixed
    duration.
    """
    PRECONDITION = auto()
    """This process represents a bus preconditioning process.

    It requires a charging_power and has a fixed duration.
    """


def process_type(p: Process) -> ProcessType:
    """
    The type of the process.

    See :class:`eflips.depot.api.input.ProcessType` for more information. Note that whether
    a process needs a resource or not depends on the type of the process.
    """
    if p.duration is not None and p.electric_power is None:
        return ProcessType.SERVICE
    elif p.duration is None and p.electric_power is not None:
        return ProcessType.CHARGING
    elif p.duration is not None and p.electric_power is not None:
        return ProcessType.PRECONDITION
    elif p.duration is None and p.electric_power is None:
        if p.dispatchable:
            return ProcessType.STANDBY_DEPARTURE
        else:
            return ProcessType.STANDBY
    else:
        raise ValueError("Invalid process type")


def generate_depot(
    capacity_of_areas: Dict[VehicleType, Dict[AreaType, None | int]],
    station: Station,
    scenario: Scenario,
    session: sqlalchemy.orm.session.Session,
    standard_block_length: int = 6,
    shunting_duration: None | timedelta = timedelta(minutes=5),
    num_shunting_slots: int = 10,
    cleaning_duration: None | timedelta = timedelta(minutes=30),
    num_cleaning_slots: int = 10,
    charging_power: float = 90,
    num_refueling_slots: Optional[int] = None,
    refueling_duration: None | timedelta = timedelta(minutes=15),
) -> None:
    """
    Creates a depot object with all associated data structures and adds them to the database.

    :param capacity_of_areas: A dictionary of vehicle types and the number of areas for each type.
           Example: {VehicleType<"Electric Bus">: {AreaType.LINE: 3, AreaType.DIRECT_ONESIDE: 2}}
           For no areas of a certain type, set the value to None or zero. An exception will be raised if a LINE
           area's capacity is not a multiple of the standard block length.
    :param station: The station where the depot is located.
    :param scenario: The scenario to be simulated. An Exception will be raised if this differs from the station's scenario.
    :param session: An open SQLAlchemy session.
    :param standard_block_length: The block length (number of vehicles behind each other) for LINE areas. Defaults to 6.
    :param shunting_duration: The duration of the shunting process. Defaults to 5 minutes. Set to None if not needed.
    :param num_shunting_slots: The number of slots for shunting. Defaults to 10.
    :param cleaning_duration: The duration of the cleaning process. Defaults to 30 minutes. Set to None if not needed.
    :param num_cleaning_slots: The number of slots for cleaning. Defaults to 10.
    :param charging_power: The charging power in kW. Defaults to 90 kW.
    :param num_refueling_slots: The number of slots for refueling. Set to None if not needed. Only applicable if there are diesel vehicles in the depot.
    :param refueling_duration: The duration of the refueling process. Set to None if not needed. Only applicable if there are diesel vehicles in the depot.
    :return: Nothing. Depot is added to the database.
    """

    # Sanity checks
    # Make sure the capacity of areas is valid.
    for key, value in capacity_of_areas.items():
        key: VehicleType
        value: Dict[AreaType, None | int]
        for possible_area_type in AreaType:
            if possible_area_type not in value:
                value[possible_area_type] = None
        if (
            value[AreaType.LINE] is not None
            and value[AreaType.LINE] % standard_block_length != 0
        ):
            raise ValueError(
                f"LINE area capacity for {key.name} is not a multiple of the standard block length."
            )

        if (
            value[AreaType.DIRECT_TWOSIDE] is not None
            and value[AreaType.DIRECT_TWOSIDE] % 2 != 0
        ):
            raise ValueError(
                f"DIRECT_TWOSIDE area capacity for {key.name} is not a multiple of 2."
            )

    # Make sure the scenario is the same as the station's scenario
    if station.scenario_id != scenario.id:
        raise ValueError("The scenario and station do not match.")

    # Create a simple depot
    depot = Depot(
        scenario=scenario,
        name=f"Depot at {station.name}",
        name_short=station.name_short,
        station=station,
    )
    session.add(depot)

    # Create plan
    plan = Plan(scenario=scenario, name=f"Default Plan")
    session.add(plan)

    depot.default_plan = plan

    assocs: List[AssocPlanProcess] = []

    # Create processes
    if shunting_duration is not None:
        # Create processes
        shunting_1 = Process(
            name="Shunting 1",
            scenario=scenario,
            dispatchable=False,
            duration=shunting_duration,
        )
        session.add(shunting_1)
        shunting_area_1 = Area(
            scenario=scenario,
            name=f"Shunting Area 1",
            depot=depot,
            area_type=AreaType.DIRECT_ONESIDE,
            vehicle_type=None,  # Meaning any vehicle type can be shunted here
            capacity=num_shunting_slots,
        )
        session.add(shunting_area_1)
        shunting_area_1.processes.append(shunting_1)
        assocs.append(
            AssocPlanProcess(
                scenario=scenario, process=shunting_1, plan=plan, ordinal=len(assocs)
            )
        )

    if cleaning_duration is not None:
        clean = Process(
            name="Arrival Cleaning",
            scenario=scenario,
            dispatchable=False,
            duration=cleaning_duration,
        )
        session.add(clean)
        cleaning_area = Area(
            scenario=scenario,
            name=f"Cleaning Area",
            depot=depot,
            area_type=AreaType.DIRECT_ONESIDE,
            vehicle_type=None,  # Meaning any vehicle type can be cleaned here
            capacity=num_cleaning_slots,
        )
        session.add(cleaning_area)
        cleaning_area.processes.append(clean)
        assocs.append(
            AssocPlanProcess(
                scenario=scenario, process=clean, plan=plan, ordinal=len(assocs)
            )
        )

    if shunting_duration is not None:
        shunting_2 = Process(
            name="Shunting 2",
            scenario=scenario,
            dispatchable=False,
            duration=shunting_duration,
        )
        session.add(shunting_2)
        shunting_area_2 = Area(
            scenario=scenario,
            name=f"Shunting Area 2",
            depot=depot,
            area_type=AreaType.DIRECT_ONESIDE,
            vehicle_type=None,  # Meaning any vehicle type can be shunted here
            capacity=num_shunting_slots,
        )
        session.add(shunting_area_2)
        shunting_area_2.processes.append(shunting_2)
        assocs.append(
            AssocPlanProcess(
                scenario=scenario, process=shunting_2, plan=plan, ordinal=len(assocs)
            )
        )

    if refueling_duration is not None and num_refueling_slots is not None:
        refueling = Process(
            name="Refueling",
            scenario=scenario,
            dispatchable=False,
            duration=refueling_duration,
        )
        session.add(refueling)
        refueling_area = Area(
            scenario=scenario,
            name=f"Refueling Area",
            depot=depot,
            area_type=AreaType.DIRECT_ONESIDE,
            vehicle_type=None,  # Meaning any vehicle type can be refueled here
            capacity=num_refueling_slots,
        )
        session.add(refueling_area)
        refueling_area.processes.append(refueling)
        assocs.append(
            AssocPlanProcess(
                scenario=scenario, process=refueling, plan=plan, ordinal=len(assocs)
            )
        )

        # Add another shunting process after refueling if shunting is needed
        if shunting_duration is not None:
            shunting_3 = Process(
                name="Shunting after refueling",
                scenario=scenario,
                dispatchable=False,
                duration=shunting_duration,
            )
            session.add(shunting_3)
            shunting_area_3 = Area(
                scenario=scenario,
                name=f"Shunting Area after refueling",
                depot=depot,
                area_type=AreaType.DIRECT_ONESIDE,
                vehicle_type=None,  # Meaning any vehicle type can be shunted here
                capacity=num_shunting_slots,
            )
            session.add(shunting_area_3)
            shunting_area_3.processes.append(shunting_3)
            assocs.append(
                AssocPlanProcess(
                    scenario=scenario,
                    process=shunting_3,
                    plan=plan,
                    ordinal=len(assocs),
                )
            )

    charging = Process(
        name="Charging",
        scenario=scenario,
        dispatchable=True,
        electric_power=charging_power,
    )
    session.add(charging)
    assocs.append(
        AssocPlanProcess(
            scenario=scenario, process=charging, plan=plan, ordinal=len(assocs)
        )
    )

    standby_departure = Process(
        name="Standby Pre-departure",
        scenario=scenario,
        dispatchable=True,
    )
    session.add(standby_departure)
    assocs.append(
        AssocPlanProcess(
            scenario=scenario, process=standby_departure, plan=plan, ordinal=len(assocs)
        )
    )
    session.add_all(assocs)  # It's complete, so add all at once

    # Create shared waiting area
    rotation_count = len(
        session.query(Rotation).filter(Rotation.scenario_id == scenario.id).all()
    )

    waiting_area = Area(
        scenario=scenario,
        name=f"Waiting Area for every type of vehicle",
        depot=depot,
        area_type=AreaType.DIRECT_ONESIDE,
        capacity=rotation_count * 4,
        # Initialize with 4 times of rotation count because all rotations are copied three times. Assuming each rotation needs a vehicle.
    )
    session.add(waiting_area)

    for vehicle_type, capacities in capacity_of_areas.items():
        vehicle_type: VehicleType
        capacities: Dict[AreaType, None | int]
        processes_this_area = []
        if vehicle_type.energy_source == EnergySource.BATTERY_ELECTRIC:
            processes_this_area.append(charging)
        processes_this_area.append(standby_departure)

        if capacities[AreaType.LINE] is not None and capacities[AreaType.LINE] > 0:
            # Create a number of LINE areas
            number_of_rows = capacities[AreaType.LINE] // standard_block_length

            area = Area(
                scenario=scenario,
                name=f"Line Area for {vehicle_type.name_short}",
                depot=depot,
                area_type=AreaType.LINE,
                vehicle_type=vehicle_type,
                capacity=capacities[AreaType.LINE],
                row_count=number_of_rows,
            )
            area.processes = processes_this_area
            session.add(area)

        if (
            capacities[AreaType.DIRECT_ONESIDE] is not None
            and capacities[AreaType.DIRECT_ONESIDE] > 0
        ):
            # Create a single DIRECT_ONESIDE area with the correct capacity
            area = Area(
                scenario=scenario,
                name=f"Direct Area for {vehicle_type.name_short}",
                depot=depot,
                area_type=AreaType.DIRECT_ONESIDE,
                vehicle_type=vehicle_type,
                capacity=capacities[AreaType.DIRECT_ONESIDE],
            )

            area.processes = processes_this_area
            session.add(area)

        if (
            capacities[AreaType.DIRECT_TWOSIDE] is not None
            and capacities[AreaType.DIRECT_TWOSIDE] > 0
        ):
            # Create a single DIRECT_TWOSIDE area with the correct capacity
            area = Area(
                scenario=scenario,
                name=f"Direct Area for {vehicle_type.name_short}",
                depot=depot,
                area_type=AreaType.DIRECT_TWOSIDE,
                vehicle_type=vehicle_type,
                capacity=capacities[AreaType.DIRECT_TWOSIDE],
            )

            area.processes = processes_this_area
            session.add(area)

    session.flush()


def area_needed_for_vehicle_parking(
    vehicle_type: VehicleType,
    count: int,
    area_type: AreaType,
    standard_block_length: int = 6,
    spacing: float = 0.5,
    angle=45,
) -> float:
    """
    Calculates the area (in m²) needed to park a given number of vehicles of a given type.

    DOes not take into account
    the area needed to drive in and out of the parking spots.

    - For AreaType.LINE, the vehicle count is rounded up to the next multiple of the standard block length.
    - For AreaType.DIRECT_ONESIDE, the vehicle count is used as is.
    - For AreaType.DIRECT_TWOSIDE, the vehicle count is rounded up to the next even number.

    For the DIRECT area types, an angle of 45° is assumed for the vehicles.

    :param vehicle_type: The vehicle type to calculate the area for.
    :param count: The number of vehicles to park.
    :param area_type: The type of the area to calculate the area for.
    :param standard_block_length: The standard block length to use for LINE areas. Defaults to 6 (vehicles behind each other).
    :param spacing: The space needed on the sides of the vehicles. Defaults to 0.5m.
    :param angle: The angle the vehicles are parked at in direct areas, in degrees. Defaults to 45°. *Only used for direct areas.*
    :return: The area needed in m².
    """

    length = vehicle_type.length
    width = vehicle_type.width

    if length is None or width is None:
        raise MissingVehicleDimensionError(
            f"No length or width found for VehicleType {vehicle_type}. VehicleType dimensions are required to "
            f"calculate the area needed for parking."
        )

    # This is the angle the vehicles are parked at in direct areas
    # zero is equivalent to the direction they would be parked in a line area
    # 90 means they are parked perpendicular to the line and would need to turn 90 degrees to drive out
    # This is the angle the vehicles are parked at in direct areas
    # zero is equivalent to the direction they would be parked in a line area
    # 90 means they are parked perpendicular to the line and would need to turn 90 degrees to drive out
    #
    #   LINE AREA (0°):
    #   |   |
    #   |   |
    #
    #   DIRECT AREA (45°):
    #   /
    #   /
    #
    #   DIRECT AREA (90°):
    #   -
    #   -
    angle = math.radians(angle)

    match area_type:
        case AreaType.LINE:
            # For LINE areas, we need to round up the vehicle count to the next multiple of the standard block length
            count = math.ceil(count / standard_block_length) * standard_block_length
            number_of_rows = count / standard_block_length

            # Return the total area, including the space between the vehicles
            # But the space between the vehicles is only needed between, so it's one less than the count of vehicles
            # | | | |   ^
            # | | | |   | <- area_height
            # | | | |   v
            # <-----> area_width

            area_height = length * standard_block_length + (
                spacing * (standard_block_length - 1)
            )
            area_width = width * number_of_rows + (
                spacing * max((number_of_rows - 1), 0)
            )

        case AreaType.DIRECT_ONESIDE:
            # Here, it's more complicated math, due to the vehicles being parked at an angle
            #
            # See "docs/direct_details.pdf" for a visual explanation
            # /  ^
            # /  | <- area_height
            # /  v
            # <-> area_width
            #
            # - 0°
            # / 45°
            # | 90°

            # Area height, according tho the formula in the docs
            b_0 = (
                math.cos(angle) * vehicle_type.width
                + math.sin(angle) * vehicle_type.length
            )

            # If the angle os too steep, refuse to calculate
            if math.tan(angle) > vehicle_type.length / vehicle_type.width:
                raise ValueError("The angle is too steep for the vehicle to fit")

            h = (1 / math.cos(angle)) * vehicle_type.width
            space_between = (count - 1) * math.cos(angle) * spacing
            area_height = b_0 + (count - 1) * h + space_between
            if count == 0:
                area_height = 0

            # Area width, according tho the formula in the docs
            area_width = (
                math.sin(angle) * vehicle_type.width
                + math.cos(angle) * vehicle_type.length
            )

        case AreaType.DIRECT_TWOSIDE:
            # For DIRECT_TWOSIDE, we need to round up the vehicle count to the next even number
            count = count + (count % 2)
            number_of_rows = count / 2

            # Here, it's more complicated math, due to the vehicles being parked at an angle
            # See "docs/direct_details.pdf" for a visual explanation
            #   \
            #  / \
            # / \
            #  / \
            # / \
            #  / \
            # /
            raise NotImplementedError("This area type is not yet implemented")

    return area_height * area_width


def find_peak_usage(
    depot: Depot,
    scenario: Scenario,
    session: sqlalchemy.orm.session.Session,
    resolution: timedelta = timedelta(minutes=1),
) -> Dict[VehicleType, Dict[AreaType, int]]:
    """
    Identifies the peak usage of the depot.

    :param depot: The depot to be analyzed.
    :param scenario: The scenario to be analyzed.
    :param session: An open SQLAlchemy session.
    :return: A Dict of vehicle types and the number of areas for each type.
    """
    if depot.scenario_id != scenario.id:
        raise ValueError("The scenario and depot do not match.")

    # Find the first and last CHARGING_DEPOT | STANDARD_DEPARTURE events
    event_q = (
        session.query(Event)
        .join(Area)
        .join(Depot)
        .join(VehicleType, VehicleType.id == Area.vehicle_type_id)
        .filter(Depot.id == depot.id)
        .filter(
            or_(
                Event.event_type == EventType.CHARGING_DEPOT,
                Event.event_type == EventType.STANDBY_DEPARTURE,
            )
        )
    )
    first_event_start = event_q.order_by(Event.time_start).first().time_start
    last_event_end = event_q.order_by(Event.time_end.desc()).first().time_end

    # Create an array of occupancy at each point in time
    peak_occupancy: Dict[VehicleType, Dict[AreaType, int]] = {}
    timestamps = np.arange(
        first_event_start.timestamp(),
        last_event_end.timestamp(),
        resolution.total_seconds(),
    )
    for vehicle_type in (
        session.query(VehicleType)
        .join(Event)
        .join(Area)
        .join(Depot)
        .filter(Depot.id == depot.id)
        .distinct()
    ):
        peak_occupancy[vehicle_type] = {}
        for area_type in AreaType:
            occupancy = np.zeros(len(timestamps))
            for event in event_q.filter(VehicleType.id == vehicle_type.id).filter(
                Area.area_type == area_type
            ):
                start = event.time_start.timestamp()
                end = event.time_end.timestamp()
                start_index = np.searchsorted(timestamps, start)
                end_index = np.searchsorted(timestamps, end)
                occupancy[start_index:end_index] += 1
            peak_occupancy[vehicle_type][area_type] = int(np.max(occupancy))
    return peak_occupancy


def _select_smallest_fleet_configuration(
    area_needed: Dict[int, float],
    occupancy_of_direct_areas: Dict[int, int],
    vehicle_count_per_config: Dict[int, int],
    standard_block_length: int,
) -> Dict[AreaType, int]:
    """Select the best depot layout among the successfully simulated candidates.

    The three input dictionaries are all keyed by the number of line areas in a
    candidate layout; only layouts that simulated successfully (i.e. without
    delayed trips) appear as keys.

    Line areas reduce the parking footprint but, because they park vehicles
    first-in-first-out, may require a larger fleet than the all-direct layout.
    We therefore first minimise the fleet size and, among the layouts sharing
    that fleet size, pick the one with the smallest footprint. The all-direct
    layout (0 line areas) is always among the candidates, so as long as at least
    one layout simulated successfully a valid configuration is returned.

    Note that the fleet sizes are compared *against each other* here — all of
    them measured under identical single-vehicle-type conditions. They must not
    be gated against a vehicle count from a separate all-vehicle-type
    simulation, whose value is not directly comparable and could reject every
    candidate.

    :param area_needed: Footprint in m² for each candidate layout.
    :param occupancy_of_direct_areas: Peak direct-area occupancy for each candidate.
    :param vehicle_count_per_config: Simulated fleet size for each candidate.
    :param standard_block_length: Number of vehicles per line-area block.
    :return: The area counts (per :class:`AreaType`) of the selected layout.
    """
    if not area_needed:
        raise ValueError("No successfully simulated configurations to choose from.")

    fewest_vehicles = min(vehicle_count_per_config.values())
    best_config = min(
        (
            n
            for n, count in vehicle_count_per_config.items()
            if count == fewest_vehicles
        ),
        key=lambda n: area_needed[n],
    )
    return {
        AreaType.LINE: best_config * standard_block_length,
        AreaType.DIRECT_ONESIDE: occupancy_of_direct_areas[best_config],
        AreaType.DIRECT_TWOSIDE: 0,
    }


def depot_smallest_possible_size(
    station: Station,
    scenario: Scenario,
    session: sqlalchemy.orm.session.Session,
    standard_block_length: int = 6,
    charging_power: float = 90,
    repetition_period: Optional[timedelta] = None,
) -> Dict[VehicleType, Dict[AreaType, None | int]]:
    """
    Identifies the smallest (in terms of area footprint) depot that can still fit the required vehicles.

    This is done by first creating an "all direct" depot and identifying the amount of places needed for each vehivle
    type. Then, rows of LINE areas are iteratively added until there are as many LINE areas (by area) as there are
    DIRECT areas. For each count of line areas, the amount of still-needed direct areas is calculated.

    Before calling this method:

    - An initial energy consumption simulation, creating DRIVING events for all trips, should have been run
    - The scenario must not contain any :class:`eflips.model.Depot` objects (candidate depots are created and
      rolled back internally). Rotations of other depots may remain in the database — only the rotations
      starting and ending at `station` are simulated.

    Finally, the configuration with the smallest area footprint is returned.

    :param station: The station where the depot is located. Rotations starting and ending at this station are considered.
    :param scenario: The scenario to be simulated.
    :param session: An open SQLAlchemy session.
    :return: A dictionary of vehicle types and the number of areas for each type. This can be used as input for
             :func:`generate_depot`.
    """

    # Local imports to avoid circular imports
    from eflips.depot.api import simulate_scenario

    logger = logging.getLogger(__name__)

    # Find all rotations starting and ending at this station
    grouped_rotations: Dict[
        Tuple[Station, Station], Dict[VehicleType, List[Rotation]]
    ] = group_rotations_by_start_end_stop(station.scenario_id, session)

    if (station, station) not in grouped_rotations.keys():
        raise ValueError("There are no rotations starting and ending at this station.")

    vts_and_rotations: Dict[VehicleType, List[Rotation]] = grouped_rotations[
        (station, station)
    ]

    # Resolve the rotation ids up front, as plain integers. These are passed to
    # simulate_scenario() so that only this depot's rotations (or a single
    # vehicle type's rotations) are simulated — no need to delete the other
    # rotations from the database. Plain ints also stay valid after
    # session.expire_all() below, without triggering per-object refreshes.
    all_rotation_ids: List[int] = [
        r.id for rotations in vts_and_rotations.values() for r in rotations
    ]
    rotation_ids_by_vt: Dict[VehicleType, List[int]] = {
        vt: [r.id for r in rotations] for vt, rotations in vts_and_rotations.items()
    }

    outer_savepoint = session.begin_nested()

    # THis is the nested transaction for the initial "all direct" depot creation
    savepoint = session.begin_nested()

    try:
        # Create a depot with only direct areas, one per rotation
        vts_and_counts: Dict[VehicleType, Dict[AreaType, int]] = {}
        for vt, rotations in vts_and_rotations.items():
            vts_and_counts[vt] = {
                AreaType.DIRECT_ONESIDE: len(rotations),
                AreaType.LINE: 0,
                AreaType.DIRECT_TWOSIDE: 0,
            }

        # Create the depot
        generate_depot(
            vts_and_counts,
            station,
            scenario,
            session,
            standard_block_length=standard_block_length,
            cleaning_duration=None,
            shunting_duration=None,
            charging_power=charging_power,
        )
        depot = session.query(Depot).filter(Depot.scenario_id == scenario.id).one()

        # Local imports to avoid circular imports
        from eflips.depot.api import SmartChargingStrategy

        # Simulate the depot

        simulate_scenario(
            scenario,
            smart_charging_strategy=SmartChargingStrategy.NONE,
            repetition_period=repetition_period,
            ignore_unstable_simulation=True,
            rotation_ids=all_rotation_ids,
        )

        # Find the peak usage of the depot
        peak_occupancies: Dict[VehicleType, Dict[AreaType, int]] = find_peak_usage(
            depot, scenario, session
        )
        # Find the vehicle count for each vehicle type
        vehicle_counts_all_direct: Dict[VehicleType, int] = dict()
        for vehicle_type in peak_occupancies.keys():
            vehicle_count_q = (
                session.query(Vehicle)
                .join(Event)
                .join(Area)
                .join(Depot)
                .join(
                    VehicleType,
                    onclause=VehicleType.id == Vehicle.vehicle_type_id,
                )
                .filter(Depot.id == depot.id)
                .filter(VehicleType.id == vehicle_type.id)
                .distinct()
                .count()
            )
            vehicle_counts_all_direct[vehicle_type] = vehicle_count_q
            logger.debug(
                f"Vehicle Count for {vehicle_type.name} in all-direct: {vehicle_count_q}"
            )

        # How many lines would that be if we go all lines?
        max_number_of_line_areas: Dict[VehicleType, int] = dict()
        for vt, count in peak_occupancies.items():
            max_number_of_line_areas[vt] = math.ceil(
                count[AreaType.DIRECT_ONESIDE] / standard_block_length
            )
    finally:
        savepoint.rollback()

    # Iterate over the vehicle types and line areas, calculating the total area demand.

    # Store the area needed for each vehicle type and number of line areas
    area_needed: Dict[VehicleType, Dict[int, float]] = dict()
    occupancy_of_direct_areas: Dict[VehicleType, Dict[int, int]] = dict()
    # Store the simulated vehicle count for each configuration. This is used to
    # pick the best configuration below and is measured under the exact same
    # (single-vehicle-type) conditions as the area, so the counts are directly
    # comparable to each other.
    vehicle_count_per_config: Dict[VehicleType, Dict[int, int]] = dict()
    try:
        for vt in vts_and_rotations.keys():
            # Only this vehicle type's rotations are passed to the simulation
            # (via `rotation_ids`), so the rotations of the other vehicle types
            # do not need to be (temporarily) deleted from the database.
            area_needed[vt] = dict()
            occupancy_of_direct_areas[vt] = dict()
            vehicle_count_per_config[vt] = dict()

            # Early-exit bookkeeping: once the simulated fleet size has been
            # strictly worse than the best seen so far for several successful
            # candidates in a row, adding even more line areas will not yield a
            # better configuration (selection minimizes fleet size first).
            worse_streak_limit = 3
            best_vehicle_count: Optional[int] = None
            worse_streak = 0

            for amount_of_line_areas in range(max_number_of_line_areas[vt] + 2):
                # This is the savepoint for each number of line areas
                inner_savepoint = session.begin_nested()
                try:
                    # Create a depot with the given amount of line areas
                    new_vts_and_counts = {
                        vt: {
                            AreaType.LINE: amount_of_line_areas * standard_block_length,
                            AreaType.DIRECT_ONESIDE: len(vts_and_rotations[vt])
                            + 100,  # spare direct spots so the sim never fails with "Depot is too small"
                            AreaType.DIRECT_TWOSIDE: 0,
                        }
                    }

                    # Create the depot
                    generate_depot(
                        new_vts_and_counts,
                        station,
                        scenario,
                        session,
                        standard_block_length=standard_block_length,
                        cleaning_duration=None,
                        shunting_duration=None,
                        charging_power=charging_power,
                    )
                    depot = (
                        session.query(Depot)
                        .filter(Depot.scenario_id == scenario.id)
                        .one()
                    )

                    # Simulate the depot
                    simulate_scenario(
                        scenario,
                        smart_charging_strategy=SmartChargingStrategy.NONE,
                        ignore_unstable_simulation=True,
                        rotation_ids=rotation_ids_by_vt[vt],
                    )

                    # Find the peak usage of the depot
                    peak_occupancies: Dict[
                        VehicleType, Dict[AreaType, int]
                    ] = find_peak_usage(depot, scenario, session)

                    if len(peak_occupancies.keys()) != 1:
                        raise ValueError(
                            "There should only be one vehicle type in the depot"
                        )

                    peak_occupancy = peak_occupancies[vt]
                    area_for_line_areas = area_needed_for_vehicle_parking(
                        vehicle_type=vt,
                        area_type=AreaType.LINE,
                        count=peak_occupancy[AreaType.LINE],
                        standard_block_length=standard_block_length,
                    )
                    area_for_direct_areas = area_needed_for_vehicle_parking(
                        vehicle_type=vt,
                        area_type=AreaType.DIRECT_ONESIDE,
                        count=peak_occupancy[AreaType.DIRECT_ONESIDE],
                    )

                    logger.debug(
                        f"A{vt.name} in {amount_of_line_areas} line areas configuration:\n"
                        f"{area_for_line_areas:.1f} m² for line areas, {area_for_direct_areas:.1f} m² for direct areas\n"
                        f"(total: {area_for_line_areas + area_for_direct_areas:.1f} m²)\n"
                        f"Direct areas occupancy: {peak_occupancy[AreaType.DIRECT_ONESIDE]}\n"
                        f"Line areas occupancy: {peak_occupancy[AreaType.LINE]}\n"
                    )

                    # Find the vehicle count
                    vehicle_count_q = (
                        session.query(Vehicle)
                        .join(VehicleType)
                        .join(Event)
                        .join(Area)
                        .join(Depot)
                        .filter(Depot.id == depot.id)
                        .filter(VehicleType.id == vt.id)
                        .distinct()
                        .count()
                    )
                    # Record every configuration that simulated successfully
                    # (i.e. without delayed trips). The best one is selected
                    # after the loop by comparing these vehicle counts against
                    # each other. We deliberately do *not* filter here against
                    # ``vehicle_counts_all_direct[vt]``: that count comes from a
                    # separate all-vehicle-type simulation and is not directly
                    # comparable to these single-vehicle-type counts, so using it
                    # as a hard gate can reject *every* configuration — including
                    # the all-direct layout, which is always feasible — and make
                    # the assertion below fire spuriously.
                    logger.debug(
                        f"Vehicle count for {vt.name} in {amount_of_line_areas} line areas configuration: {vehicle_count_q} "
                        f"(all-vehicle-type all-direct reference: {vehicle_counts_all_direct[vt]})."
                    )
                    occupancy_of_direct_areas[vt][
                        amount_of_line_areas
                    ] = peak_occupancy[AreaType.DIRECT_ONESIDE]
                    area_needed[vt][amount_of_line_areas] = (
                        area_for_line_areas + area_for_direct_areas
                    )
                    vehicle_count_per_config[vt][amount_of_line_areas] = vehicle_count_q

                    # Early exit: line areas park vehicles FIFO, so beyond some
                    # point more line areas only increase the fleet size. Stop
                    # once the fleet size has been strictly worse than the best
                    # seen so far for three successful candidates in a row.
                    if (
                        best_vehicle_count is None
                        or vehicle_count_q <= best_vehicle_count
                    ):
                        best_vehicle_count = vehicle_count_q
                        worse_streak = 0
                    else:
                        worse_streak += 1
                        if worse_streak >= worse_streak_limit:
                            logger.debug(
                                f"Stopping the line-area sweep for {vt.name} at "
                                f"{amount_of_line_areas} line areas: fleet size has "
                                f"been above the best seen ({best_vehicle_count}) for "
                                f"{worse_streak} consecutive candidates."
                            )
                            break

                except MissingVehicleDimensionError as e:
                    raise e
                except DelayedTripException as e:
                    logger.debug(f"Trips are delayed, suggesting depot is too small.")
                    continue
                finally:
                    inner_savepoint.rollback()
                    # The rollback discards the database rows of this candidate's
                    # simulation, but the ORM instances loaded along the way would
                    # otherwise accumulate in the session for the whole sweep.
                    session.expire_all()
        # Identify the best configuration for each vehicle type
        ret_val: Dict[VehicleType, Dict[AreaType, int]] = dict()
        for vt in vts_and_rotations.keys():
            assert area_needed[vt] != {}, (
                f"No valid configurations found for {vt.name}. Every candidate "
                f"depot layout produced delayed trips when simulated. Please "
                f"check the rotations of this vehicle type."
            )
            ret_val[vt] = _select_smallest_fleet_configuration(
                area_needed[vt],
                occupancy_of_direct_areas[vt],
                vehicle_count_per_config[vt],
                standard_block_length,
            )
        return ret_val
    finally:
        outer_savepoint.rollback()


def estimate_service_capacity(
    all_rotations_this_depot: List[Rotation], service_duration: timedelta
) -> int:
    """
    Estimate the number of service slots needed based on the rotations and a given service duration.

    It is estimated as the maximum arrivals in the time window of the service duration.
    :param all_rotations_this_depot: A list of all rotations starting and ending at the depot's station.
    :param service_duration: A timedelta representing the duration of the service.
    :return: Estimated number of service slots needed without waiting.
    """
    if not all_rotations_this_depot:
        return 0

    # Sort by the first trip’s departure time
    all_rotations_this_depot.sort(key=lambda r: r.trips[0].arrival_time)

    max_arrivals = 0
    left = 0

    # Sliding window: move right pointer
    for right, rotation in enumerate(all_rotations_this_depot):
        start_time = rotation.trips[0].departure_time

        # Shrink window from the left until within service_duration
        while (
            start_time - all_rotations_this_depot[left].trips[0].departure_time
            > service_duration
        ):
            left += 1

        # Window size = number of rotations within the service duration
        max_arrivals = max(max_arrivals, right - left + 1)

    return max_arrivals


def create_depots_from_wish(
    depot_config_wishes: List[DepotConfigurationWish],
    grouped_rotations: Dict[Tuple[Station, Station], Dict[VehicleType, List[Rotation]]],
    scenario: Scenario,
    session: Session,
) -> None:
    """
    This function only creates depots and their areas based on the provided configuration wishes.

    the result will be
    written into the database.

    :param depot_config_wishes: A list of depot configuration wishes.
    :param grouped_rotations: A dictionary of grouped rotations by (start_station, end_station)
    :param scenario: The scenario to be simulated.
    :param session: An open SQLAlchemy session.
    :return: None. The depots are added to the database.
    """
    for depot_wish in depot_config_wishes:
        station = (
            session.query(Station).filter(Station.id == depot_wish.station_id).one()
        )
        depot = Depot(
            scenario=scenario,
            name=f"Depot at {station.name}",
            name_short=station.name_short,
            station=station,
        )
        session.add(depot)

        plan = Plan(scenario=scenario, name=f"Default Plan")
        session.add(plan)

        depot.default_plan = plan

        all_rotations_with_type = grouped_rotations[station, station]
        all_rotations_this_depot = [
            r for vt, rotations in all_rotations_with_type.items() for r in rotations
        ]

        # Create processes

        plan_process_assocs: List[AssocPlanProcess] = []

        if depot_wish.shunting_duration is None:
            shunting_duration = timedelta(minutes=5)
        else:
            shunting_duration = depot_wish.shunting_duration
        if depot_wish.cleaning_duration is None:
            cleaning_duration = timedelta(minutes=30)
        else:
            cleaning_duration = depot_wish.cleaning_duration

        if depot_wish.shunting_slots is None:
            shunting_slots = estimate_service_capacity(
                all_rotations_this_depot, shunting_duration
            )
        else:
            shunting_slots = depot_wish.shunting_slots
        shunting_1 = Process(
            name="Shunting 1",
            scenario=scenario,
            dispatchable=False,
            duration=shunting_duration,
        )
        session.add(shunting_1)
        shunting_area_1 = Area(
            scenario=scenario,
            name=f"Shunting Area 1",
            depot=depot,
            area_type=AreaType.DIRECT_ONESIDE,
            vehicle_type=None,  # Meaning any vehicle type can be shunted here
            capacity=shunting_slots,
        )
        session.add(shunting_area_1)
        shunting_area_1.processes.append(shunting_1)
        plan_process_assocs.append(
            AssocPlanProcess(
                scenario=scenario,
                process=shunting_1,
                plan=plan,
                ordinal=len(plan_process_assocs),
            )
        )

        if depot_wish.cleaning_slots is None:
            cleaning_slots = estimate_service_capacity(
                all_rotations_this_depot, cleaning_duration
            )
        else:
            cleaning_slots = depot_wish.cleaning_slots
        clean = Process(
            name="Arrival Cleaning",
            scenario=scenario,
            dispatchable=False,
            duration=cleaning_duration,
        )
        session.add(clean)
        cleaning_area = Area(
            scenario=scenario,
            name=f"Cleaning Area",
            depot=depot,
            area_type=AreaType.DIRECT_ONESIDE,
            vehicle_type=None,  # Meaning any vehicle type can be cleaned here
            capacity=cleaning_slots,
        )
        session.add(cleaning_area)
        cleaning_area.processes.append(clean)
        plan_process_assocs.append(
            AssocPlanProcess(
                scenario=scenario,
                process=clean,
                plan=plan,
                ordinal=len(plan_process_assocs),
            )
        )

        shunting_2 = Process(
            name="Shunting 2",
            scenario=scenario,
            dispatchable=False,
            duration=shunting_duration,
        )
        session.add(shunting_2)
        shunting_area_2 = Area(
            scenario=scenario,
            name=f"Shunting Area 2",
            depot=depot,
            area_type=AreaType.DIRECT_ONESIDE,
            vehicle_type=None,  # Meaning any vehicle type can be shunted here
            capacity=shunting_slots,
        )
        session.add(shunting_area_2)
        shunting_area_2.processes.append(shunting_2)
        plan_process_assocs.append(
            AssocPlanProcess(
                scenario=scenario,
                process=shunting_2,
                plan=plan,
                ordinal=len(plan_process_assocs),
            )
        )

        # TODO: we only do constant charging power per depot for now. Might be possible in the future to have different
        # powers per area

        if depot_wish.auto_generate:
            charging_power = depot_wish.default_power
        else:
            charging_power = depot_wish.areas[0].power

        charging = Process(
            name="Charging",
            scenario=scenario,
            dispatchable=True,
            electric_power=charging_power,
        )
        session.add(charging)
        plan_process_assocs.append(
            AssocPlanProcess(
                scenario=scenario,
                process=charging,
                plan=plan,
                ordinal=len(plan_process_assocs),
            )
        )

        standby_departure = Process(
            name="Standby Pre-departure",
            scenario=scenario,
            dispatchable=True,
        )
        session.add(standby_departure)
        plan_process_assocs.append(
            AssocPlanProcess(
                scenario=scenario,
                process=standby_departure,
                plan=plan,
                ordinal=len(plan_process_assocs),
            )
        )
        session.add_all(plan_process_assocs)  # It's complete, so add all at once

        # Create shared waiting area
        rotation_count = len(
            session.query(Rotation).filter(Rotation.scenario_id == scenario.id).all()
        )

        waiting_area = Area(
            scenario=scenario,
            name=f"Waiting Area for every type of vehicle",
            depot=depot,
            area_type=AreaType.DIRECT_ONESIDE,
            capacity=rotation_count * 4,
            # Initialize with 4 times of rotation count because all rotations are copied three times. Assuming each rotation needs a vehicle.
        )
        session.add(waiting_area)

        for area_info in depot_wish.areas:
            area = Area(
                scenario=scenario,
                name=f"{area_info.area_type.name} Area for {session.query(VehicleType).filter(VehicleType.id == area_info.vehicle_type_id).one().name_short}",
                depot=depot,
                area_type=area_info.area_type,
                vehicle_type_id=area_info.vehicle_type_id,
                capacity=area_info.capacity,
                row_count=(
                    area_info.capacity // area_info.block_length
                    if area_info.area_type == AreaType.LINE
                    and area_info.block_length is not None
                    else None
                ),
            )
            area.processes.append(charging)
            area.processes.append(standby_departure)
            session.add(area)

        session.flush()
