import logging
import tempfile
from enum import IntEnum
from itertools import pairwise

import gtfs_kit
import numpy as np
import pandas as pd
import shapely
import shapely.ops as so
from django.contrib.gis.geos import GEOSGeometry
from django.db import connection, transaction
from django.db.models import Min, OuterRef, Subquery
from django.utils.dateparse import parse_duration
from shapely.errors import EmptyPartError

from busstops.models import DataSource, Operator, Service, StopPoint

from .models import (
    Calendar,
    CalendarDate,
    Note,
    Route,
    RouteLink,
    StopTime,
    Trip,
    TripNote,
)

logger = logging.getLogger(__name__)

# gtfs_kit declares these columns as Int16, but real-world feeds (e.g. ZTM
# Warszawa's fare_attributes.transfer_duration of 86400 seconds) can exceed
# Int16's range (-32768 to 32767), causing pandas to raise a TypeError when
# reading the feed. Widen them to Int32 to match other GTFS duration fields.
gtfs_kit.constants.DTYPES["fare_attributes"]["transfer_duration"] = "Int32"
gtfs_kit.constants.DTYPES["transfers"]["min_transfer_time"] = "Int32"


class RouteType(IntEnum):
    tram = 0
    metro = 1
    rail = 2
    bus = 3
    ferry = 4
    cable_car = 6
    coach = 200
    air = 1100


MODES = {
    RouteType.tram: "tram",
    RouteType.metro: "metro",
    RouteType.rail: "rail",
    RouteType.bus: "bus",
    RouteType.ferry: "ferry",
    RouteType.cable_car: "cable car",
    RouteType.coach: "coach",
    RouteType.air: "air",
}

# extended GTFS route types
# (https://developers.google.com/transit/gtfs/reference/extended-route-types)
# - not worth their own RouteType members (nothing addresses them by name),
# just mapped straight onto the same short mode strings above. Service.mode
# is a CharField(max_length=11), so every value here has to fit in 11 chars.
MODES.update(
    {
        # 100-117: rail
        100: "rail",
        101: "rail",
        102: "rail",
        103: "rail",
        104: "rail",
        105: "rail",
        106: "rail",
        107: "rail",
        108: "rail",
        109: "rail",
        110: "rail",
        111: "rail",
        112: "rail",
        113: "rail",
        114: "rail",
        115: "rail",
        116: "rail",
        117: "rail",
        # 200-209: coach
        201: "coach",
        202: "coach",
        203: "coach",
        204: "coach",
        205: "coach",
        206: "coach",
        207: "coach",
        208: "coach",
        209: "coach",
        # 300: suburban railway
        300: "rail",
        # 400-405, 500: metro/underground/monorail
        400: "metro",
        401: "metro",
        402: "underground",
        403: "metro",
        404: "metro",
        405: "metro",  # monorail
        500: "metro",
        600: "underground",
        # 700-716: bus
        701: "bus",
        702: "bus",
        703: "bus",
        704: "bus",
        705: "bus",
        706: "bus",
        707: "bus",
        708: "bus",
        709: "bus",
        710: "bus",
        711: "bus",
        712: "bus",
        713: "bus",
        714: "bus",
        715: "bus",
        716: "bus",
        # 800: trolleybus
        800: "trolleybus",
        # 900-906: tram
        901: "tram",
        902: "tram",
        903: "tram",
        904: "tram",
        905: "tram",
        906: "tram",
        # 1000-1021: water transport/ferry
        1000: "ferry",
        1001: "ferry",
        1002: "ferry",
        1003: "ferry",
        1004: "ferry",
        1005: "ferry",
        1006: "ferry",
        1007: "ferry",
        1008: "ferry",
        1009: "ferry",
        1010: "ferry",
        1011: "ferry",
        1012: "ferry",
        1013: "ferry",
        1014: "ferry",
        1015: "ferry",
        1016: "ferry",
        1017: "ferry",
        1018: "ferry",
        1019: "ferry",
        1020: "ferry",
        1021: "ferry",
        # 1101-1114: air
        1101: "air",
        1102: "air",
        1103: "air",
        1104: "air",
        1105: "air",
        1106: "air",
        1107: "air",
        1108: "air",
        1109: "air",
        1110: "air",
        1111: "air",
        1112: "air",
        1113: "air",
        1114: "air",
        # 1200: ferry
        1200: "ferry",
        # 1300-1307: aerial lift/cable car
        1300: "cable car",
        1301: "cable car",
        1302: "cable car",
        1303: "cable car",
        1304: "cable car",
        1305: "cable car",
        1306: "cable car",
        1307: "cable car",
        # 1400-1402: funicular
        1400: "funicular",
        1401: "funicular",
        1402: "funicular",
        # 1500-1507: taxi
        1500: "taxi",
        1501: "taxi",
        1502: "taxi",
        1503: "taxi",
        1504: "taxi",
        1505: "taxi",
        1506: "taxi",
        1507: "taxi",
        # 1600-1605: self-drive hire (not really a tracked "service", but
        # included for completeness)
        1600: "self drive",
        1601: "hire car",
        1602: "hire van",
        1603: "motorbike",
        1604: "hire cycle",
        1605: "self drive",
        # 1700, 1702: miscellaneous
        1700: "other",
        1702: "horse drawn",
    }
)


def _date_str(value) -> str:
    # some feeds (e.g. Renfe) have trailing whitespace after the last column
    # of a row, which stops gtfs_kit/pandas matching that column's forced
    # "string" dtype, so it can come back as a numpy int instead of a str
    if isinstance(value, str):
        return value
    return str(value)


def get_calendars(feed, source) -> dict:
    if feed.calendar is not None:
        calendars = {
            row.service_id: Calendar(
                mon=row.monday,
                tue=row.tuesday,
                wed=row.wednesday,
                thu=row.thursday,
                fri=row.friday,
                sat=row.saturday,
                sun=row.sunday,
                start_date=_date_str(row.start_date),
                end_date=_date_str(row.end_date),
                source=source,
            )
            for row in feed.calendar.itertuples()
        }
    else:
        calendars = {}

    calendar_dates = []

    if feed.calendar_dates is not None:
        for row in feed.calendar_dates.itertuples():
            operation = row.exception_type == 1
            # 1: operates, 2: does not operate
            date = _date_str(row.date)

            if (calendar := calendars.get(row.service_id)) is None:
                calendar = Calendar(
                    start_date=date,  # dummy date
                    source=source,
                )
                calendars[row.service_id] = calendar
            calendar_dates.append(
                CalendarDate(
                    calendar=calendar,
                    start_date=date,
                    end_date=date,
                    operation=operation,
                    special=operation,  # additional date of operation
                )
            )

    Calendar.objects.bulk_create(calendars.values())
    CalendarDate.objects.bulk_create(calendar_dates)

    return calendars


def get_first_and_last_stop_times(
    stop_times: pd.DataFrame,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    sorted_stop_times = stop_times.sort_values(["trip_id", "stop_sequence"])
    first_stop_times = sorted_stop_times.drop_duplicates(
        "trip_id", keep="first"
    ).set_index("trip_id")
    last_stop_times = sorted_stop_times.drop_duplicates(
        "trip_id", keep="last"
    ).set_index("trip_id")
    return sorted_stop_times, first_stop_times, last_stop_times


def get_arrival_and_departure(arrival, departure, is_last: bool):
    """Mirror import_transxchange.py: only store an arrival time if it
    differs from the departure time, and don't store a departure time for a
    trip's last stop, since it doesn't depart from there.
    """
    if pd.isna(arrival):
        arrival = None
    if pd.isna(departure):
        departure = None
    if arrival == departure:
        arrival = None
    if is_last and arrival is None:
        arrival = departure
        departure = None
    return arrival, departure

    """An optional GTFS column may be missing entirely, or be NaN for a row"""


def get_str(row, attr: str, default=""):
    value = getattr(row, attr, None)
    if type(value) is str and value:
        return value
    return default


def get_seconds(time) -> int | None:
    return int(parse_duration(time).total_seconds()) if pd.notna(time) else None


def seconds_to_gtfs_time(seconds: int) -> str:
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def expand_frequencies(
    feed: gtfs_kit.feed.Feed,
    trips: dict,
    existing_trips: dict,
    stop_times_df: pd.DataFrame,
) -> pd.DataFrame:
    """Replace each headway-based "template" trip referenced in
    frequencies.txt with one Trip per departure between its start_time and
    end_time, each with its own (shifted) stop times.
    """
    if feed.frequencies is None or feed.frequencies.empty:
        return stop_times_df

    new_rows = []
    template_trip_ids = set()

    for trip_id, freqs in feed.frequencies.groupby("trip_id"):
        template = trips.get(trip_id)
        if template is None:
            continue
        template_trip_ids.add(trip_id)

        template_stop_times = stop_times_df[
            stop_times_df.trip_id == trip_id
        ].sort_values("stop_sequence")
        times = [
            (
                row.stop_id,
                row.stop_sequence,
                get_seconds(row.arrival_time),
                get_seconds(row.departure_time),
                row.pickup_type,
                row.drop_off_type,
                row.timepoint,
            )
            for row in template_stop_times.itertuples()
        ]
        first_departure = next(
            (
                departure
                for _, _, _, departure, _, _, _ in times
                if departure is not None
            ),
            None,
        )
        if first_departure is None:
            continue

        n = 0
        for freq in freqs.itertuples():
            start_seconds = get_seconds(freq.start_time)
            end_seconds = get_seconds(freq.end_time)
            headway_secs = int(freq.headway_secs)
            departure_time = start_seconds
            while departure_time < end_seconds:
                offset = departure_time - first_departure
                new_trip_id = f"{trip_id}:{n}"

                new_trip = Trip(
                    route=template.route,
                    calendar=template.calendar,
                    inbound=template.inbound,
                    ticket_machine_code=new_trip_id,
                    vehicle_journey_code=new_trip_id,
                    block=template.block,
                    operator=template.operator,
                    headsign=template.headsign,
                )
                existing_trip_key = (template.operator_id, new_trip_id)
                if existing_trip_key in existing_trips:
                    new_trip.id = existing_trips[existing_trip_key].id
                trips[new_trip_id] = new_trip

                for (
                    stop_id,
                    stop_sequence,
                    arrival,
                    departure,
                    pickup_type,
                    drop_off_type,
                    timepoint,
                ) in times:
                    new_rows.append(
                        {
                            "trip_id": new_trip_id,
                            "stop_id": stop_id,
                            "stop_sequence": stop_sequence,
                            "arrival_time": seconds_to_gtfs_time(arrival + offset)
                            if arrival is not None
                            else pd.NA,
                            "departure_time": seconds_to_gtfs_time(departure + offset)
                            if departure is not None
                            else pd.NA,
                            "pickup_type": pickup_type,
                            "drop_off_type": drop_off_type,
                            "timepoint": timepoint,
                        }
                    )

                n += 1
                departure_time = start_seconds + n * headway_secs

        del trips[trip_id]

    stop_times_df = stop_times_df[~stop_times_df.trip_id.isin(template_trip_ids)]
    if new_rows:
        stop_times_df = pd.concat(
            [stop_times_df, pd.DataFrame(new_rows)], ignore_index=True
        )
    return stop_times_df


def set_stop_time_defaults(feed: gtfs_kit.feed.Feed) -> None:
    defaults = {"pickup_type": 0, "drop_off_type": 0, "timepoint": 1}
    for column, default in defaults.items():
        if column not in feed.stop_times.columns:
            feed.stop_times[column] = default
    feed.stop_times = feed.stop_times.fillna(defaults)


def get_pick_up_and_set_down(row) -> tuple:
    pick_up = None
    match row.pickup_type:
        case 0:  # Regularly scheduled pickup
            pick_up = True
        case 1:  # "No pickup available"
            pick_up = False

    set_down = None
    match row.drop_off_type:
        case 0:  # Regularly scheduled drop off
            set_down = True
        case 1:  # "No drop off available"
            set_down = False

    return pick_up, set_down


def set_trip_times(
    trips: dict,
    first_stop_times: pd.DataFrame,
    last_stop_times: pd.DataFrame,
    stops: dict,
) -> list:
    """For each trip, work out its start time (the first stop's departure
    time), end time (the last stop's arrival time) and destination, using
    stop_times.txt. Trips with no stop times are set to None, and their ids
    are returned so callers can log a warning with their own logger.
    """
    missing_trip_ids = []
    for trip_id, trip in trips.items():
        start = first_stop_times.departure_time.get(trip_id)
        end = last_stop_times.arrival_time.get(trip_id)
        if pd.isna(start) or pd.isna(end):
            trips[trip_id] = None
            missing_trip_ids.append(trip_id)
        else:
            trip.start = start
            trip.end = end
            trip.destination = stops.get(last_stop_times.stop_id.get(trip_id))
    return missing_trip_ids


def copy_stop_times(
    feed: gtfs_kit.feed.Feed, trips: dict, last_stop_times: pd.DataFrame
) -> None:
    set_stop_time_defaults(feed)

    with (
        connection.cursor() as cursor,
        cursor.copy(
            "COPY bustimes_stoptime (stop_id, arrival, departure, sequence, trip_id, timing_point, pick_up, set_down) FROM STDIN"
        ) as copy,
    ):
        for row in feed.stop_times.itertuples():
            trip = trips[row.trip_id]
            if trip is None:
                continue

            pick_up, set_down = get_pick_up_and_set_down(row)

            is_last = row.stop_sequence == last_stop_times.stop_sequence.get(
                row.trip_id
            )
            arrival, departure = get_arrival_and_departure(
                row.arrival_time, row.departure_time, is_last
            )

            copy.write_row(
                (
                    row.stop_id,
                    get_seconds(arrival),
                    get_seconds(departure),
                    row.stop_sequence,
                    trip.pk,
                    bool(row.timepoint),
                    pick_up,
                    set_down,
                )
            )


def is_straight(coords) -> bool:
    # just two points, or one long (> ~5km) segment that's most of the length
    if len(coords) <= 2:
        return True
    lengths = np.hypot(*np.diff(coords, axis=0).T)
    return lengths.max() > max(0.05, 0.9 * lengths.sum())


def get_end_dist(geometry, start_dist: float, point) -> float | None:
    end_dist = geometry.project(point)
    if end_dist >= start_dist:
        return end_dist
    # nearest bit is behind - the route must use the same road more than once (loop
    # or out-and-back), so look further along
    ahead = so.substring(geometry, start_dist, geometry.length)
    if type(ahead) is so.LineString:
        end_dist = start_dist + ahead.project(point)
        if point.distance(geometry.interpolate(end_dist)) < 0.0005:  # ~50m
            return end_dist


def get_passes(geometry, point, after: float) -> list[float]:
    """distances along geometry (after `after`) of each time it passes near point"""
    coords = shapely.get_coordinates(geometry)
    lengths = np.concatenate(([0], np.cumsum(np.hypot(*np.diff(coords, axis=0).T))))
    i0 = max(np.searchsorted(lengths, after, side="right") - 1, 0)
    segments = shapely.linestrings(np.stack((coords[i0:-1], coords[i0 + 1 :]), axis=1))
    distances = shapely.distance(segments, point)
    if not len(distances):
        return []
    near = distances <= distances.min() + 0.0005  # ~50m
    # a run of nearby segments is one pass
    starts = np.flatnonzero(near & ~np.concatenate(([False], near[:-1])))
    ends = np.flatnonzero(near & ~np.concatenate((near[1:], [False])))
    passes = []
    for start, end in zip(starts, ends):
        i = start + distances[start : end + 1].argmin()
        distance = lengths[i0 + i] + segments[i].project(point)
        if distance >= after:
            passes.append(distance)
    return passes


def is_implausible(point_a, point_b, distance: float, seconds: int | None) -> bool:
    """much further than the crow flies, and too fast for the timetable"""
    if seconds is None or distance < 3 * max(point_a.distance(point_b), 0.001):
        return False
    km_per_degree = 111.2 * np.cos(np.radians(point_a.y))
    return seconds <= 0 or distance * km_per_degree / seconds * 3600 > 60  # km/h


def do_route_links(
    feed: gtfs_kit.feed.Feed,
    source,
    routes: dict,
    stops: dict,
    stop_codes: dict | None = None,
):
    try:
        trips = feed.get_trips(as_gdf=True).drop_duplicates("shape_id")
    except ValueError:
        return

    existing_route_links = {
        (rl.service_id, rl.from_stop_id, rl.to_stop_id): rl
        for rl in RouteLink.objects.filter(service__source=source)
    }
    overridden = {key for key, rl in existing_route_links.items() if rl.override}
    route_links = {}

    stop_times = feed.stop_times[feed.stop_times.trip_id.isin(trips.trip_id)]
    stop_times_by_trip = dict(tuple(stop_times.groupby("trip_id", sort=False)))

    for trip in trips.itertuples():
        if trip.geometry is None:
            continue

        service = routes[trip.route_id].service_id

        trip_stop_times = stop_times_by_trip.get(trip.trip_id)
        if trip_stop_times is None:
            continue

        start_dist = None
        prev_dist = 0

        for a, b in pairwise(trip_stop_times.itertuples()):
            from_stop_id = (
                stop_codes.get(a.stop_id, a.stop_id) if stop_codes else a.stop_id
            )
            to_stop_id = (
                stop_codes.get(b.stop_id, b.stop_id) if stop_codes else b.stop_id
            )
            key = (service, from_stop_id, to_stop_id)

            if key in route_links or key in overridden:
                start_dist = None
                continue

            stop_a = stops[a.stop_id]
            point_a = so.Point(stop_a.stop_lon, stop_a.stop_lat)
            fresh = start_dist is None
            if fresh:
                start_dist = trip.geometry.project(point_a)
            stop_b = stops[b.stop_id]
            point_b = so.Point(stop_b.stop_lon, stop_b.stop_lat)
            end_dist = get_end_dist(trip.geometry, start_dist, point_b)

            seconds = None
            if type(a.departure_time) is str and type(b.arrival_time) is str:
                departure = parse_duration(a.departure_time.strip())
                arrival = parse_duration(b.arrival_time.strip())
                if departure is not None and arrival is not None:
                    seconds = (arrival - departure).total_seconds()
            if end_dist is not None and is_implausible(
                point_a, point_b, end_dist - start_dist, seconds
            ):
                # the route passes a stop more than once, and we've picked the wrong time
                starts = (
                    get_passes(trip.geometry, point_a, prev_dist)
                    if fresh
                    else [start_dist]
                )
                end_dist = None
                for start in starts:
                    end_dist = next(
                        (
                            end
                            for end in get_passes(trip.geometry, point_b, start)
                            if not is_implausible(
                                point_a, point_b, end - start, seconds
                            )
                        ),
                        None,
                    )
                    if end_dist is not None:
                        start_dist = start
                        break

            # skip if either stop is too far from the route geometry (~1km at UK latitudes)
            projected_a = trip.geometry.interpolate(start_dist)
            if (
                end_dist is None
                or point_a.distance(projected_a) > 0.01
                or point_b.distance(trip.geometry.interpolate(end_dist)) > 0.01
            ):
                start_dist = None
                continue

            geom = so.substring(trip.geometry, start_dist, end_dist)
            if type(geom) is so.LineString and not is_straight(geom.coords):
                if key in existing_route_links:
                    rl = existing_route_links[key]
                else:
                    rl = RouteLink(
                        service_id=key[0],
                        from_stop_id=key[1],
                        to_stop_id=key[2],
                    )
                rl.geometry = geom.wkt
                route_links[key] = rl

            start_dist = prev_dist = end_dist

    RouteLink.objects.filter(
        id__in=[
            rl.id
            for key, rl in existing_route_links.items()
            if key not in route_links
            and not rl.override
            and is_straight(rl.geometry.coords)
        ]
    ).delete()
    RouteLink.objects.bulk_update(
        [rl for rl in route_links.values() if rl.id], fields=["geometry"]
    )
    RouteLink.objects.bulk_create([rl for rl in route_links.values() if not rl.id])


def do_stops(feed: gtfs_kit.feed.Feed, source) -> dict:
    stops = {
        row.stop_id: StopPoint(
            atco_code=row.stop_id,
            naptan_code=get_str(row, "stop_code", default=None),
            common_name=row.stop_name[:48],
            latlong=GEOSGeometry(f"POINT({row.stop_lon} {row.stop_lat})"),
            active=True,
            source=source,
        )
        for row in feed.stops.itertuples()
    }

    existing_stops = StopPoint.objects.in_bulk(stops)
    stops_to_create = [
        stop for stop_id, stop in stops.items() if stop_id not in existing_stops
    ]
    StopPoint.objects.bulk_create(stops_to_create)

    return StopPoint.objects.in_bulk(stops)


def get_operators(feed: gtfs_kit.feed.Feed) -> dict:
    operators = {}
    for row in feed.agency.itertuples():
        operator, _ = Operator.objects.get_or_create(
            noc=get_str(row, "agency_noc", default=row.agency_id),
            defaults={
                "name": row.agency_name,
                "url": get_str(row, "agency_url"),
                "phone": get_str(row, "agency_phone"),
                "email": get_str(row, "agency_email"),
            },
        )
        operators[row.agency_id] = operator
    return operators


def save_trips(trip_objs: list, fields: list, batch_size: int = 1000) -> list:
    """Bulk create new Trips (those with no id) and bulk update existing ones
    (reused from a previous import, so foreign keys elsewhere don't get
    orphaned by every reimport). Returns the existing ones, so callers can
    clear out their now-stale StopTimes before recreating them.
    """
    new_trips = [trip for trip in trip_objs if trip.id is None]
    existing_trips = [trip for trip in trip_objs if trip.id is not None]

    Trip.objects.bulk_create(new_trips, batch_size=batch_size)
    Trip.objects.bulk_update(existing_trips, fields=fields, batch_size=batch_size)

    return existing_trips


def set_route_start_dates(source) -> None:
    source.route_set.update(
        start_date=Subquery(
            Route.objects.filter(pk=OuterRef("pk"))
            .annotate(min_date=Min("trip__calendar__start_date"))
            .values("min_date")[:1]
        )
    )


def finish_gtfs_import(
    source, operator, routes: list, trip_objs: list, update_geometry: bool = False
) -> None:
    """Common cleanup once a GTFS import's routes, trips and stop times have
    been saved: refresh affected services' stop usages and search vectors,
    remove routes/trips that weren't in this import, mark the operator's
    other services as not current, and work out each route's start date.

    `operator` may be a single Operator (the usual case) or an iterable of
    them, for feeds that import one Operator per agency.txt row.

    `update_geometry`, if set, only fills in a bounding-box geometry for
    services that don't already have one (e.g. from the feed's shapes.txt) -
    it never overwrites a real shape.
    """
    operators = [operator] if isinstance(operator, Operator) else operator

    for service in source.service_set.filter(current=True):
        service.do_stop_usages()
        service.update_search_vector()
        if update_geometry and not service.geometry:
            service.update_geometry()

    logger.info(
        source.route_set.exclude(id__in=[route.id for route in routes]).delete()
    )
    for operator in operators:
        logger.info(
            operator.trip_set.exclude(
                id__in=[trip.id for trip in trip_objs if trip.operator_id == operator.pk]
            ).delete()
        )
        logger.info(
            operator.service_set.filter(current=True, route__isnull=True).update(
                current=False
            )
        )

    set_route_start_dates(source)


def handle_gtfs_upload(source_name, file, note=None):
    source, _ = DataSource.objects.get_or_create(name=source_name)

    with (
        tempfile.NamedTemporaryFile(suffix=".zip") as temp_file,
        transaction.atomic(),
    ):
        if note:
            note = Note.objects.get_or_create(code="", text=note)[0]

        for chunk in file.chunks():
            temp_file.write(chunk)
        temp_file.flush()

        feed = gtfs_kit.read_feed(temp_file.name, dist_units="km")

        calendars = get_calendars(feed, source)
        operators = get_operators(feed)
        stops = do_stops(feed, source)

        existing_routes = {route.code: route for route in source.route_set.all()}

        routes = {}
        route_operators = {}

        for row in feed.routes.itertuples():
            line_name = get_str(row, "route_short_name")
            description = get_str(row, "route_long_name")

            if row.route_id in existing_routes:
                route = existing_routes[row.route_id]
            else:
                route = Route(code=row.route_id, source=source)

            if not (service := route.service):
                service = Service()
                route.service = service

            service.line_name = line_name
            service.source = source
            route.line_name = line_name
            service.description = route.description = description
            service.current = True
            if row.route_type in MODES:
                service.mode = MODES[row.route_type]

            service.save()
            route.save()

            operator = operators.get(get_str(row, "agency_id"))
            if operator is None and len(operators) == 1:
                # agency_id is optional if there's only one agency
                operator = next(iter(operators.values()))
            if operator:
                service.operator.add(operator)

            routes[row.route_id] = route
            route_operators[row.route_id] = operator

        # reuse existing trip ids where possible, so foreign keys elsewhere
        # (e.g. vehicle journeys) don't get orphaned by every re-upload
        existing_trip_ids = dict(
            Trip.objects.filter(route__source=source)
            .order_by("id")
            .values_list("ticket_machine_code", "id")
        )

        trips = {}

        for row in feed.trips.itertuples():
            route = routes[row.route_id]
            trip = Trip(
                route=route,
                calendar=calendars[row.service_id],
                inbound=getattr(row, "direction_id", None) == 1,
                headsign=get_str(row, "trip_headsign"),
                ticket_machine_code=row.trip_id,
                operator=route_operators[row.route_id],
            )
            if row.trip_id in existing_trip_ids:
                trip.id = existing_trip_ids[row.trip_id]
            trips[row.trip_id] = trip

        # use stop_times.txt to work out trips' start times, end times and destinations
        _, first_stop_times, last_stop_times = get_first_and_last_stop_times(
            feed.stop_times
        )
        for trip_id in set_trip_times(trips, first_stop_times, last_stop_times, stops):
            logger.warning(f"trip {trip_id} has no stop times")

        trip_objs = [trip for trip in trips.values() if trip is not None]
        existing_trips = save_trips(
            trip_objs,
            fields=[
                "route",
                "calendar",
                "inbound",
                "headsign",
                "ticket_machine_code",
                "operator",
                "start",
                "end",
                "destination",
            ],
        )
        # clear out old stop times for reused trips, they'll be recreated below
        StopTime.objects.filter(trip__in=existing_trips).delete()

        set_stop_time_defaults(feed)

        stop_times = []

        for row in feed.stop_times.itertuples():
            trip = trips[row.trip_id]
            if trip is None:
                continue

            pick_up, set_down = get_pick_up_and_set_down(row)

            is_last = row.stop_sequence == last_stop_times.stop_sequence.get(
                row.trip_id
            )
            arrival_time, departure_time = get_arrival_and_departure(
                row.arrival_time, row.departure_time, is_last
            )

            stop_times.append(
                StopTime(
                    trip=trip,
                    stop=stops.get(row.stop_id),
                    arrival=arrival_time,
                    departure=departure_time,
                    sequence=row.stop_sequence,
                    timing_point=bool(row.timepoint),
                    pick_up=pick_up,
                    set_down=set_down,
                )
            )

        StopTime.objects.bulk_create(stop_times, batch_size=1000)

        kept_trip_ids = {trip.pk for trip in trips.values() if trip}

        # remove trips that used to belong to these routes but weren't in this upload
        Trip.objects.filter(route__in=routes.values()).exclude(
            id__in=kept_trip_ids
        ).delete()

        if note:
            TripNote.objects.bulk_create(
                [TripNote(trip_id=trip_id, note=note) for trip_id in kept_trip_ids],
                ignore_conflicts=True,
            )

        services = Service.objects.filter(
            id__in={route.service_id for route in routes.values()}
        )
        for service in services:
            service.do_stop_usages()
            service.update_search_vector()
            service.update_geometry()

        do_geometries_and_route_links(feed, source, routes, services)

        set_route_start_dates(source)

    return source


def do_geometries_and_route_links(
    feed: gtfs_kit.feed.Feed, source, routes: dict, services
) -> None:
    """If the feed has shapes.txt, use it for detailed service geometries
    (instead of just the bounding box of the stops) and route links
    """
    try:
        routes_gdf = feed.get_routes(as_gdf=True)
    except (AttributeError, EmptyPartError, ValueError):
        return

    geometries = {}
    for row in routes_gdf.itertuples():
        if row.geometry and row.route_id in routes:
            geometries.setdefault(routes[row.route_id].service_id, []).append(
                row.geometry
            )

    for service in services:
        if service.id in geometries:
            service.geometry = so.unary_union(geometries[service.id]).wkt
            service.save(update_fields=["geometry"])

    feed_stops = {row.stop_id: row for row in feed.stops.itertuples()}
    do_route_links(feed, source, routes, feed_stops)
