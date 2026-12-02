import datetime
import itertools
import logging
import math
import warnings
from datetime import timedelta
from typing import List, Dict, Union

import numpy as np
from eflips.model import Event, EventType, Rotation, Vehicle, Area, AreaType
from sqlalchemy import case, select, update

from eflips.depot import SimpleVehicle, ProcessStatus


class DelayedTripException(Exception):
    def __init__(self):
        self._delayed_trips = []

    def raise_later(self, simple_trip):
        self._delayed_trips.append(simple_trip)

    @property
    def has_errors(self):
        return len(self._delayed_trips) > 0

    def __str__(self):
        trip_names = ", ".join(
            f"{trip.ID} originally departure at {trip.std}"
            for trip in self._delayed_trips
        )

        return (
            f"The following blocks/rotations are delayed. "
            f"Ignoring this error will write related depot events into database. However, this may lead to errors due "
            f"to conflicts with driving events: {trip_names}"
        )


class UnstableSimulationException(Exception):
    def __init__(self):
        self._unstable_trips = []

    def raise_later(self, simple_trip):
        self._unstable_trips.append(simple_trip)

    @property
    def has_errors(self):
        return len(self._unstable_trips) > 0

    def __str__(self):
        trip_names = ", ".join(str(trip.ID) for trip in self._unstable_trips)
        return (
            f"The following blocks/rotations require a new vehicle. This suggests an unstable "
            f" simulation result, where a repeated schedule might require more vehicles: {trip_names}"
        )


def get_finished_schedules_per_vehicle(
    dict_of_events,
    list_of_finished_trips: List,
    db_vehicle_id: int,
    unstable_exp: UnstableSimulationException,
    delay_exp: DelayedTripException,
):
    """
    This function completes the following tasks:

    1. It gets the finished non-copy schedules of the current vehicle,
    which will be used in :func:`_update_vehicle_in_rotation()`.

    2. It fills the dictionary of events with the trip_ids of the current vehicle.

    3. It returns an earliest and a latest time according to this vehicle's schedules. Only processes happening within
    this time window will be handled later.

    Usually the earliest time is the departure time of the last copy trip in the "early-shifted" copy schedules
    and the lastest time is the departure time of the first copy trip in the "late-shifted" copy schedules.

    # If the vehicle's first trip is a non-copy trip, the earliest time is the departure time of the first trip. If the
    # vehicle's last trip is a non-copy trip, the latest time is the departure time of the last trip.

    :param dict_of_events: An ordered dictionary storing the data related to an event. The keys are the start times of
        the events.
    :param list_of_finished_trips: A list of finished trips of a vehicle directly from
        :class:`eflips.depot.simple_vehicle.SimpleVehicle` object.

    :param db_vehicle_id: The vehicle id in the database.

    :return: A tuple of three elements. The first element is a list of finished schedules of the vehicle. The second and
        third elements are the earliest and latest time of the vehicle's schedules.
    """

    list_of_finished_trips.sort(key=lambda x: x.atd)

    for i in range(len(list_of_finished_trips)):
        if list_of_finished_trips[i].atd != list_of_finished_trips[i].std:
            delay_exp.raise_later(list_of_finished_trips[i])

    non_copy_trips = [trip for trip in list_of_finished_trips if trip.is_copy is False]

    if len(non_copy_trips) == 0:
        warnings.warn(
            f"Vehicle {db_vehicle_id} has only copied trips and will not be stored in the database. "
            f"This might suggest an unstable simulation result. "
            f"Repetition of this schedule may require more vehicles."
        )

        return None, None, None

    idx_first_orig_trip = list_of_finished_trips.index(non_copy_trips[0])
    idx_last_orig_trip = list_of_finished_trips.index(non_copy_trips[-1])

    if idx_first_orig_trip == 0:
        unstable_exp.raise_later(non_copy_trips[0])
        earliest_time = non_copy_trips[0].ata

    else:
        earliest_time = list_of_finished_trips[idx_first_orig_trip - 1].ata

    if idx_last_orig_trip == len(list_of_finished_trips) - 1:
        # the last trip of this vehicle is a non-copy trip
        all_processes_current_vehicle = non_copy_trips[-1].vehicle.logger.loggedData[
            "dwd.active_processes_copy"
        ]
        time_stamps = [k for k, v in all_processes_current_vehicle.items()]
        last_time_stamp = max(time_stamps)
        if len(all_processes_current_vehicle[last_time_stamp]) == 0:
            latest_time = last_time_stamp
        else:
            current_processes = all_processes_current_vehicle[last_time_stamp]

            latest_time = 0
            for p in current_processes:
                latest_time = max((p.starts[0] + p.dur), latest_time)

    else:
        latest_time = list_of_finished_trips[idx_last_orig_trip + 1].atd

    assert earliest_time <= latest_time

    finished_schedules = []
    for non_copy_trip in non_copy_trips:
        finished_schedules.append((int(non_copy_trip.ID), db_vehicle_id))
        dict_of_events[non_copy_trip.atd] = {
            "type": "Trip",
            "id": int(non_copy_trip.ID),
        }

    return finished_schedules, earliest_time, latest_time


def generate_vehicle_events(
    dict_of_events,
    current_vehicle: SimpleVehicle,
    virtual_waiting_area_id: Union[int, Dict[int, int]],
    earliest_time: datetime.datetime,
    latest_time: datetime.datetime,
    depot_of_area: Union[Dict[int, int], None] = None,
) -> None:
    """
    This function generates and ordered dictionary storing the data related to an event.

    It returns a dictionary. The keys are the start times of the
    events. The values are also dictionaries containing:
    - type: The type of the event.
    - end: The end time of the event.
    - area: The area id of the event.
    - slot: The slot id of the event.
    - id: The id of the event-related process.

    For trips, only the type is stored.

    For waiting events, the slot is not stored for now.

    :param current_vehicle: a :class:`eflips.depot.simple_vehicle.SimpleVehicle` object.

    :param virtual_waiting_area_id: the id of the virtual waiting area. Vehicles waiting for the first process will park
        here. A vehicle that visits more than one depot needs a dictionary instead, giving the id of the virtual
        waiting area for the id of each depot. Then `depot_of_area` is needed, too.

    :param earliest_time: the earliest relevant time of the current vehicle. Any events earlier than this will not be
        handled.

    :param latest_time: the latest relevant time of the current vehicle. Any events later than this will not be handled.

    :param depot_of_area: a dictionary giving the id of the depot for the id of each area. Only needed if
        `virtual_waiting_area_id` is a dictionary.

    :return: None. The results are added to the dictionary.
    """

    logger = logging.getLogger(__name__)

    def depot_id_of(area) -> int:
        """The depot of an area as the simulation names it (a line area's rows are named "<area id>_<row>")."""
        if isinstance(virtual_waiting_area_id, int):
            # There is only one depot. Its id is not needed.
            return 0
        if depot_of_area is None:
            raise ValueError(
                "With one waiting area for each depot, depot_of_area is needed."
            )
        return depot_of_area[int(str(area).split("_")[0])]

    if isinstance(virtual_waiting_area_id, int):
        waiting_area_of_depot = {0: virtual_waiting_area_id}
    else:
        waiting_area_of_depot = virtual_waiting_area_id

    # For convenience
    area_log = current_vehicle.logger.loggedData["dwd.current_area"]
    slot_log = current_vehicle.logger.loggedData["dwd.current_slot"]
    waiting_log = current_vehicle.logger.loggedData["area_waiting_time"]

    # Handling waiting events
    waiting_log_timekeys = sorted(waiting_log.keys())

    # The area of the first process, for each depot the vehicle has been in
    first_area_of_depot: Dict[int, object] = {}
    for timekey in waiting_log_timekeys:
        first_area_of_depot.setdefault(
            depot_id_of(waiting_log[timekey]["area"]), waiting_log[timekey]["area"]
        )

    for idx in range(len(waiting_log_timekeys)):
        waiting_end_time = waiting_log_timekeys[idx]

        # Only extract events if the time is within the upper mentioned range

        if earliest_time <= waiting_end_time <= latest_time:
            waiting_info = waiting_log[waiting_end_time]

            if waiting_info["waiting_time"] == 0:
                continue

            logger.info(
                f"Vehicle {current_vehicle.ID} has been waiting for {waiting_info['waiting_time']} seconds. "
            )

            start_time = waiting_end_time - waiting_info["waiting_time"]

            depot_id = depot_id_of(waiting_info["area"])
            if waiting_info["area"] == first_area_of_depot[depot_id]:
                # if the vehicle is waiting for the first process, put it in the virtual waiting area of that depot
                waiting_area_id = waiting_area_of_depot[depot_id]
            else:
                # If the vehicle is waiting for other processes,
                # put it in the area of the prodecessor process of the waited process.
                waiting_area_id = waiting_log[waiting_log_timekeys[idx - 1]]["area"]

            dict_of_events[start_time] = {
                "type": "Standby",
                "end": waiting_end_time,
                "area": waiting_area_id,
                "is_waiting": True,
            }

    for time_stamp, process_log in current_vehicle.logger.loggedData[
        "dwd.active_processes_copy"
    ].items():
        if earliest_time <= time_stamp <= latest_time:
            if len(process_log) == 0:
                # A departure happens and this trip should already be stored in the dictionary
                pass
            else:
                for process in process_log:
                    current_area = area_log[time_stamp]
                    current_slot = slot_log[time_stamp]

                    if current_area is None or current_slot is None:
                        raise ValueError(
                            f"For process {process.ID} Area and slot should not be None."
                        )

                    match process.status:
                        case ProcessStatus.COMPLETED | ProcessStatus.CANCELLED:
                            assert (
                                len(process.starts) == 1 and len(process.ends) == 1
                            ), (
                                f"Current process {process.ID} is completed and should only contain one start and "
                                f"one end time."
                            )

                            if process.dur > 0:
                                # Valid duration
                                dict_of_events[time_stamp] = {
                                    "type": type(process).__name__,
                                    "end": process.ends[0],
                                    "area": current_area.ID,
                                    "slot": current_slot,
                                    "id": process.ID,
                                }
                            else:
                                # Duration is 0
                                assert current_area.issink is True, (
                                    f"A process with no duration could only "
                                    f"happen in the last area before dispatched"
                                )
                                start_this_event = None
                                if time_stamp in dict_of_events.keys():
                                    assert "end" in dict_of_events[time_stamp].keys(), (
                                        f"The former event of {process} "
                                        f"should have an end time."
                                    )
                                    start_this_event = dict_of_events[time_stamp]["end"]
                                else:
                                    if len(process_log) > 1:
                                        # This is for the case where the charging and standby_departure happen in the same area, and the standby_departure is the last process.
                                        for other_process in process_log:
                                            if (
                                                other_process.ID != process.ID
                                                and other_process.dur > 0
                                            ):
                                                start_this_event = other_process.ends[0]
                                                break
                                    else:
                                        # This is for the case where only standby_departure happens in the last area.
                                        start_this_event = time_stamp

                                assert (
                                    start_this_event is not None
                                ), f"Current process {process} should have a start time by now"

                                if start_this_event in dict_of_events.keys():
                                    if (
                                        dict_of_events[start_this_event]["type"]
                                        == "Trip"
                                    ):
                                        logger.info(
                                            f"Vehicle {current_vehicle.ID} must depart immediately after charged. "
                                            f"Thus there will be no STANDBY_DEPARTURE event."
                                        )

                                    else:
                                        raise ValueError(
                                            f"There is already an event "
                                            f"{dict_of_events[start_this_event]} at {start_this_event}."
                                        )

                                    continue

                                dict_of_events[start_this_event] = {
                                    "type": type(process).__name__,
                                    "area": current_area.ID,
                                    "slot": current_slot,
                                    "id": process.ID,
                                }

                        case ProcessStatus.IN_PROGRESS:
                            assert (
                                len(process.starts) == 1 and len(process.ends) == 0
                            ), f"Current process {process.ID} is marked IN_PROGRESS, but has an end."

                            if current_area is None or current_slot is None:
                                raise ValueError(
                                    f"For process {process.ID} Area and slot should not be None."
                                )

                            if process.dur > 0:
                                # Valid duration
                                dict_of_events[time_stamp] = {
                                    "type": type(process).__name__,
                                    "end": process.etc,
                                    "area": current_area.ID,
                                    "slot": current_slot,
                                    "id": process.ID,
                                }
                            else:
                                raise NotImplementedError(
                                    "We believe this should never happen. If it happens, handle it here."
                                )

                        # The following ProcessStatus possibly only happen while the simulation is running,
                        # not in the results
                        case ProcessStatus.WAITING:
                            raise NotImplementedError(
                                f"Current process {process.ID} is waiting. Not implemented yet."
                            )

                        case ProcessStatus.NOT_STARTED:
                            raise NotImplementedError(
                                f"Current process {process.ID} is not started. Not implemented yet."
                            )

                        case _:
                            raise ValueError(
                                f"Invalid process status {process.status} for process {process.ID}."
                            )


def complete_standby_departure_events(
    dict_of_events: Dict, latest_time: datetime.datetime
) -> None:
    """
    This function completes the standby departure events by adding an end time to each standby departure event.

    :param dict_of_events: a dictionary containing the events of a vehicle. The keys are the start times of the events.

    :param latest_time: the latest relevant time of the current vehicle. Any events later than this will not be handled.

    :return: None. The results are added to the dictionary.
    """
    time_keys = sorted(dict_of_events.keys())
    for i in range(len(time_keys)):
        process_dict = dict_of_events[time_keys[i]]
        if "end" not in process_dict and process_dict["type"] != "Trip":
            # End time of a standby_departure will be the start of the following trip
            if i == len(time_keys) - 1:
                # The event reaches simulation end
                end_time = max(latest_time, max(time_keys))
                # Lu: Apparently sometimes there are events going beyond the simulation end time?
            else:
                end_time = time_keys[i + 1]

            process_dict["end"] = end_time


def add_soc_to_events(dict_of_events, battery_log) -> None:
    """
    This function completes the soc of each event by looking up the battery log.

    :param dict_of_events: a dictionary containing the events of a vehicle. The keys are the start times of the events.

    :param battery_log: a list of battery logs of a vehicle.

    :return: None. The results are added to the dictionary.
    """
    battery_log_list = []
    for log in battery_log:
        # TODO this is a bypass of update events having lower energy_real than the event before. It happens in processes L 1304
        if log.event_name == "update":
            continue

        battery_log_list.append((log.t, round(log.energy / log.energy_real, 4)))

    time_keys = sorted(dict_of_events.keys())

    battery_log_times = [log[0] for log in battery_log_list]
    battery_log_socs = [log[1] for log in battery_log_list]
    battery_log_index = {t: i for i, t in enumerate(battery_log_times)}

    for i in range(len(time_keys)):
        # Get soc

        start_time = time_keys[i]
        process_dict = dict_of_events[time_keys[i]]

        match process_dict["type"]:
            case "Charge" | "ChargeSteps" | "ChargeEquationSteps":
                event_start = start_time
                event_end = process_dict["end"]
                start_time_index = battery_log_index[event_start]
                end_time_index = battery_log_index[event_end]
                time_series = {
                    "time": battery_log_times[start_time_index:end_time_index],
                    "soc": battery_log_socs[start_time_index:end_time_index],
                }

                # if there are repeated timestamps, we need to remove them
                unique_indices = np.unique(
                    time_series["time"], return_index=True, return_inverse=False
                )[1]
                time_series["time"] = [
                    time_series["time"][index] for index in unique_indices
                ]
                time_series["soc"] = [
                    time_series["soc"][index] for index in unique_indices
                ]
                process_dict["timeseries"] = time_series
                process_dict["soc_start"] = battery_log_socs[start_time_index]
                process_dict["soc_end"] = battery_log_socs[end_time_index]

            case "Serve" | "Standby":
                soc_start = np.interp(start_time, battery_log_times, battery_log_socs)
                process_dict["soc_start"] = min(float(soc_start), 1.0)
                soc_end = np.interp(
                    process_dict["end"], battery_log_times, battery_log_socs
                )
                process_dict["soc_end"] = min(float(soc_end), 1.0)
            case "Trip":
                continue
            case _:
                raise NotImplementedError


def add_events_into_database(
    db_vehicle, dict_of_events, session, scenario, simulation_start_time, area_cache
) -> None:
    """
    This function generates :class:`eflips.model.Event` objects from the dictionary of events and adds them into the.

    database.

    :param db_vehicle: vehicle object in the database

    :param dict_of_events: dictionary containing the events of a vehicle. The keys are the start times of the events.

    :param session: a :class:`sqlalchemy.orm.Session` object for database connection.

    :param scenario: the current simulated scenario

    :param simulation_start_time: simulation start time in :class:`datetime.datetime` format

    :param area_cache: a dict mapping area_id to the corresponding :class:`eflips.model.Area` object,
        pre-fetched with depot eagerly loaded.

    :return: None. The results are added to the database.
    """
    logger = logging.getLogger(__name__)

    for start_time, process_dict in dict_of_events.items():
        # Generate EventType
        match process_dict["type"]:
            case "Serve":
                event_type = EventType.SERVICE
            case "Charge" | "ChargeSteps" | "ChargeEquationSteps":  # TODO that might be problematic
                event_type = EventType.CHARGING_DEPOT
            case "Standby":
                if (
                    "is_waiting" in process_dict.keys()
                    and process_dict["is_waiting"] is True
                ):
                    event_type = EventType.STANDBY
                else:
                    event_type = EventType.STANDBY_DEPARTURE
            case "Precondition":
                event_type = EventType.PRECONDITIONING
            case "Trip":
                continue
            case _:
                raise ValueError(
                    'Invalid process type %s. Valid process types are "Serve", "Charge", '
                    '"Standby", "Precondition"'
                )

        if math.ceil(process_dict["end"]) == math.ceil(start_time):
            logger.warning("Refusing to create an event with zero duration.")
            continue

        # Get station_id of the current depot through area

        # TODO needs better implementation
        if type(process_dict["area"]) == str and "_" in process_dict["area"]:
            area_name = process_dict["area"].split("_")
            area_id = int(area_name[0])
            row = int(area_name[-1])

        else:
            area_id = int(process_dict["area"])

        current_area = area_cache[area_id]
        station_id = current_area.depot.station_id

        if current_area.area_type == AreaType.LINE:
            capacity_per_line = int(current_area.capacity / current_area.row_count)
            process_dict["slot"] = capacity_per_line * row + process_dict["slot"] - 1

        timeseries = {}
        if "timeseries" in process_dict.keys():
            # Convert "time" in timeseries to timedelta
            timeseries["time"] = [
                (timedelta(seconds=math.ceil(t)) + simulation_start_time).isoformat()
                for t in process_dict["timeseries"]["time"]
            ]
            timeseries["soc"] = process_dict["timeseries"]["soc"]

            assert all(
                timeseries["soc"][i] <= timeseries["soc"][i + 1]
                for i in range(len(timeseries["soc"]) - 1)
            ), "SOC values in the timeseries should be non-decreasing."

        current_event = Event(
            scenario=scenario,
            vehicle_type_id=db_vehicle.vehicle_type_id,
            vehicle=db_vehicle,
            station_id=station_id,
            area_id=area_id,
            subloc_no=process_dict["slot"] if "slot" in process_dict.keys() else 00,
            trip_id=None,
            time_start=timedelta(seconds=math.ceil(start_time)) + simulation_start_time,
            time_end=timedelta(seconds=math.ceil(process_dict["end"]))
            + simulation_start_time,
            soc_start=process_dict["soc_start"]
            if process_dict["soc_start"] is not None
            else process_dict["soc_end"],
            soc_end=process_dict["soc_end"]
            if process_dict["soc_end"] is not None
            else process_dict["soc_start"],  # if only one battery log is found,
            # then this is not an event with soc change
            event_type=event_type,
            description=process_dict["id"] if "id" in process_dict.keys() else None,
            timeseries=timeseries if "timeseries" in process_dict.keys() else None,
        )

        session.add(current_event)


def update_vehicle_in_rotation(session, scenario, list_of_assigned_rotations) -> None:
    """
    This function updates the vehicle id assigned to the rotations and deletes the events that are not depot events.

    :param session: a :class:`sqlalchemy.orm.Session` object for database connection.
    :param scenario: the current simulated scenario
    :param list_of_assigned_rotations: a list of tuples containing the rotation id and the vehicle id.
    :return: None. The results are added to the database.
    """
    # New rotation assignment
    session.execute(
        update(Rotation)
        .where(
            Rotation.id.in_(
                [rotation_id for rotation_id, _ in list_of_assigned_rotations]
            )
        )
        .values(
            vehicle_id=case(
                *[
                    (Rotation.id == rotation_id, vehicle_id)
                    for rotation_id, vehicle_id in list_of_assigned_rotations
                ]
            )
        )
    )

    # Delete all non-depot events
    session.query(Event).filter(
        Event.scenario == scenario,
        Event.trip_id.isnot(None)
        | (Event.station_id.isnot(None) & Event.area_id.is_(None)),
    ).delete(synchronize_session="auto")

    session.flush()

    # Delete all vehicles without rotations
    vehicle_assigned_sq = (
        session.query(Rotation.vehicle_id)
        .filter(Rotation.scenario == scenario)
        .distinct()
        .subquery()
    )

    session.query(Vehicle).filter(Vehicle.scenario == scenario).filter(
        Vehicle.id.not_in(select(vehicle_assigned_sq))
    ).delete()

    session.flush()


def update_waiting_events(session, scenario, waiting_area_id) -> None:
    """
    This function evaluates the capacity of waiting area and assigns the waiting events to corresponding slots in the.

    waiting area.

    :param session: a :class:`sqlalchemy.orm.Session` object for database connection.

    :param scenario: the current simulated scenario.

    :param waiting_area_id: id of the waiting area.

    :raise ValueError: if the waiting area capacity is less than the peak waiting occupancy.

    :return: None. The results are added to the database.
    """
    logger = logging.getLogger(__name__)

    # Process all the STANDBY (waiting) events #
    all_waiting_events = (
        session.query(Event)
        .filter(
            Event.scenario_id == scenario.id,
            Event.event_type == EventType.STANDBY,
            Event.area_id == waiting_area_id,
        )
        .all()
    )

    BUFFER_WAITING_CAPACITY = 1

    if len(all_waiting_events) < BUFFER_WAITING_CAPACITY:
        logger.info(
            f"{all_waiting_events} waiting events found. The depot has enough capacity for waiting. Change the waiting area capacity to {BUFFER_WAITING_CAPACITY} as buffer."
        )

        session.query(Area).filter(Area.id == waiting_area_id).update(
            {"capacity": BUFFER_WAITING_CAPACITY}, synchronize_session="auto"
        )

        return

    list_waiting_timestamps = []
    for event in all_waiting_events:
        list_waiting_timestamps.append(
            {"timestamp": event.time_start, "event": (event.id, 1)}
        )
        list_waiting_timestamps.append(
            {"timestamp": event.time_end, "event": (event.id, -1)}
        )

    # Sort by timestamp; break ties so check-outs (-1) come before check-ins (+1)
    # to avoid inflating peak occupancy when one vehicle departs exactly as another arrives.
    list_waiting_timestamps.sort(key=lambda x: (x["timestamp"], x["event"][1]))
    start_and_end_records = [wt["event"][1] for wt in list_waiting_timestamps]

    peak_waiting_occupancy = max(list(itertools.accumulate(start_and_end_records)))

    # Assuming that there is only one waiting area in each depot

    waiting_area = session.query(Area).filter(Area.id == waiting_area_id).first()
    if waiting_area.capacity >= peak_waiting_occupancy:
        logger.info(
            f"Current waiting area capacity {waiting_area.capacity} "
            f"is greater than the peak waiting occupancy. Updating the capacity to {peak_waiting_occupancy}."
        )
        session.query(Area).filter(Area.id == waiting_area_id).update(
            {"capacity": peak_waiting_occupancy}, synchronize_session="auto"
        )

    elif waiting_area.capacity < peak_waiting_occupancy:
        raise ValueError(
            f"Waiting area capacity is less than the peak waiting occupancy. "
            f"Waiting area capacity: {waiting_area.capacity}, peak waiting occupancy: {peak_waiting_occupancy}."
        )

    session.flush()

    # Update waiting slots
    virtual_waiting_area = [None] * peak_waiting_occupancy
    assigned_slots: dict[int, int] = {}  # event_id -> slot index
    for wt in list_waiting_timestamps:
        event_id = wt["event"][0]
        # check in
        if wt["event"][1] == 1:
            for i in range(len(virtual_waiting_area)):
                if virtual_waiting_area[i] is None:
                    virtual_waiting_area[i] = event_id
                    assigned_slots[event_id] = i
                    break
            else:
                raise AssertionError(
                    f"No free slot found for waiting event {event_id}. "
                    f"This should not happen if peak_waiting_occupancy is correct."
                )
        # check out
        else:
            for i in range(len(virtual_waiting_area)):
                if virtual_waiting_area[i] == event_id:
                    assert assigned_slots.get(event_id) == i, (
                        f"Subloc number of event {event_id} is {assigned_slots.get(event_id)}, "
                        f"expected {i}."
                    )
                    virtual_waiting_area[i] = None
                    break
            else:
                raise AssertionError(
                    f"Waiting event {event_id} not found in virtual waiting area during check-out. "
                    f"This should not happen."
                )

    session.execute(
        update(Event)
        .where(Event.id.in_(assigned_slots.keys()))
        .values(
            subloc_no=case(
                *[(Event.id == eid, slot) for eid, slot in assigned_slots.items()]
            )
        )
    )
    session.flush()
