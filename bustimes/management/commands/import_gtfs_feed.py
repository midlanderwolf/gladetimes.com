import logging
import re
import sys
import warnings
from datetime import UTC, datetime
from pathlib import Path

import gtfs_kit
import pandas as pd
from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import transaction
from tqdm import tqdm

from busstops.models import DataSource, Operator, Service, ServiceColour, StopPoint
from vehicles.models import normalise_colour

from ...download_utils import download, download_if_modified
from ...gtfs_feeds import FEEDS
from ...gtfs_utils import (
    MODES,
    do_route_links,
    finish_gtfs_import,
    get_arrival_and_departure,
    get_calendars,
    get_first_and_last_stop_times,
    get_operators,
    get_str,
    merge_feed,
    resolve_existing_operators,
    save_trips,
    set_stop_time_defaults,
    set_trip_times,
)
from ...models import Route, StopTime, Trip

logger = logging.getLogger(__name__)

# insert StopTimes in chunks of this size, instead of building one huge list
# in memory - a feed the size of GTFS.de can have tens of millions of rows
STOP_TIME_BATCH_SIZE = 50_000


# all-caps town name, then a stop name with some lowercase letters
TOWN_IN_STOP_NAME = re.compile(r"([A-ZÀ-Þ'-]+(?: [A-ZÀ-Þ'-]+)*) (.*[a-zß-ÿ].*)")


def get_platform_code(stop) -> str:
    # may have been parsed as a number
    value = getattr(stop, "platform_code", None)
    if pd.isna(value):
        return ""
    if isinstance(value, float):
        return f"{value:g}"
    return str(value)


class Command(BaseCommand):
    def add_arguments(self, parser):
        parser.add_argument(
            "feed",
            choices=[
                name
                for name, feed in FEEDS.items()
                if feed.static_url or feed.static_path
            ]
            + ["all"],
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Import data even if the GTFS feeds haven't changed",
        )
        parser.add_argument(
            "--progress",
            action="store_true",
            default=sys.stdout.isatty() and not settings.TEST,
            help="Show progress bars (default: auto-detect based on terminal)",
        )

    def handle(self, feed, force, progress, *args, **options):
        self.show_progress = progress
        if feed == "all":
            feeds = [
                name
                for name, feed_config in FEEDS.items()
                if feed_config.static_url or feed_config.static_path
            ]
            for name in feeds:
                try:
                    self.handle_feed(name, force)
                except Exception:
                    logger.exception(f"error importing {name}")
            return
        self.handle_feed(feed, force)

    def handle_feed(self, feed, force):
        feed_name = feed
        feed_config = FEEDS[feed]
        prefix = feed_config.stop_id_prefix
        timezone = feed_config.timezone

        source, _ = DataSource.objects.get_or_create(name=feed_config.source_name)

        if feed_config.static_path:
            path = settings.DATA_DIR / feed_config.static_path
            last_modified = datetime.fromtimestamp(path.stat().st_mtime, UTC)
            modified = force or source.last_modified != last_modified
            if modified:
                source.last_modified = last_modified
                source.save(update_fields=["last_modified"])
        else:
            path = settings.DATA_DIR / Path(f"{feed}_gtfs.zip")
            source.url = feed_config.static_url
            modified, last_modified = download_if_modified(
                path, source, extra_ca_certs=feed_config.extra_ca_certs
            )

        if not modified and not force:
            return  # no new data to import
        source.datetime = last_modified

        logger.info(f"{source} {last_modified}")

        logger.info("reading feed")
        with warnings.catch_warnings():
            # harmless - caused by non-standard extension columns (e.g.
            # platform_code, trip_note) that gtfs_kit doesn't have a dtype
            # for, which pandas then infers per chunk
            warnings.filterwarnings("ignore", category=pd.errors.DtypeWarning)
            feed = gtfs_kit.read_feed(path, dist_units="km")

        for i, extra_url in enumerate(feed_config.extra_static_urls):
            extra_path = settings.DATA_DIR / Path(f"{feed_name}_gtfs_extra{i}.zip")
            download(extra_path, extra_url)
            logger.info(f"merging {extra_url}")
            with warnings.catch_warnings():
                warnings.filterwarnings("ignore", category=pd.errors.DtypeWarning)
                extra_feed = gtfs_kit.read_feed(extra_path, dist_units="km")
            feed = merge_feed(feed, extra_feed)

        if "location_type" in feed.stops:
            # not stations, entrances etc
            feed.stops = feed.stops[feed.stops.location_type.fillna(0) == 0]
        logger.info(
            f"{len(feed.stops)} stops, {len(feed.routes)} routes, "
            f"{len(feed.trips)} trips, {len(feed.stop_times)} stop times"
        )

        set_stop_time_defaults(feed)

        self.cleanup_operator_nocs = set()

        if feed_config.multi_operator:
            if "agency_noc" not in feed.agency.columns:
                # Operator.noc is max_length=10 - agency_id may be longer.
                # Apply agency_noc_prefix (if set) to namespace agency_id,
                # which is often just a small sequential integer with no
                # namespacing of its own, and so can otherwise collide with
                # another multi_operator feed's agency_id (e.g. GTFS.be's
                # and GTFS.de's agency_ids overlap) and wrongly reuse that
                # feed's Operator
                feed.agency["agency_noc"] = (
                    feed_config.agency_noc_prefix + feed.agency["agency_id"]
                ).str[:10]

            if feed_config.included_operators:
                # the opposite of excluded_operators - skip every agency
                # *except* these
                skip_mask = ~feed.agency["agency_noc"].isin(
                    feed_config.included_operators
                )
            elif feed_config.excluded_operators:
                skip_mask = feed.agency["agency_noc"].isin(
                    feed_config.excluded_operators
                )
            else:
                skip_mask = None

            if skip_mask is not None:
                excluded_agency_ids = set(feed.agency.loc[skip_mask, "agency_id"])
                if excluded_agency_ids:
                    self.cleanup_operator_nocs = resolve_existing_operators(
                        feed.agency[feed.agency["agency_id"].isin(excluded_agency_ids)],
                        region_id=feed_config.region or None,
                    )
                    # drop that agency's routes/trips/stop_times too, not
                    # just the agency row - routes.txt/trips.txt reference
                    # route_id/trip_id, which get looked up later assuming
                    # every remaining row belongs to a kept route/trip
                    feed.agency = feed.agency[
                        ~feed.agency["agency_id"].isin(excluded_agency_ids)
                    ]
                    excluded_route_ids = set(
                        feed.routes.loc[
                            feed.routes["agency_id"].isin(excluded_agency_ids),
                            "route_id",
                        ]
                    )
                    feed.routes = feed.routes[
                        ~feed.routes["route_id"].isin(excluded_route_ids)
                    ]
                    excluded_trip_ids = set(
                        feed.trips.loc[
                            feed.trips["route_id"].isin(excluded_route_ids),
                            "trip_id",
                        ]
                    )
                    feed.trips = feed.trips[
                        ~feed.trips["trip_id"].isin(excluded_trip_ids)
                    ]
                    feed.stop_times = feed.stop_times[
                        ~feed.stop_times["trip_id"].isin(excluded_trip_ids)
                    ]

            operators = get_operators(feed, region_id=feed_config.region or None)
        else:
            agency = next(feed.agency.itertuples())
            operator = Operator.objects.get_or_create(
                noc=feed_config.noc,
                defaults={
                    "name": feed_config.operator_name or agency.agency_name,
                    "url": get_str(agency, "agency_url"),
                    "timezone": timezone,
                    "region_id": feed_config.region or None,
                },
            )[0]
            operators = {None: operator}

        existing_routes = {
            route.code: route
            for route in source.route_set.select_related("service").prefetch_related(
                "service__operator"
            )
        }
        existing_services = {}
        if feed_config.route_group_regex:
            # route_short_name isn't a reliable Service identity key for this
            # feed (see route_group_regex's docstring) - key off whatever
            # route_group_regex extracted from each existing route's code
            # instead, so a route whose route_id we've seen before keeps
            # getting matched to the same Service even if its displayed
            # line_name has since changed
            for route in existing_routes.values():
                if route.service_id is None:
                    continue
                if m := feed_config.route_group_regex.match(route.code):
                    for operator in route.service.operator.all():
                        existing_services[(operator.pk, m.group(1))] = route.service
        else:
            for operator in operators.values():
                for service in operator.service_set.all():
                    existing_services[(operator.pk, service.line_name)] = service
        routes = []

        # upsert stops
        logger.info("importing stops")
        stops = {}
        new_stops = []
        stops_by_atco_code_upper = {}
        stop_rows = feed.stops.itertuples()
        if self.show_progress:
            stop_rows = tqdm(stop_rows, desc="stops", total=len(feed.stops))
        for stop in stop_rows:
            stop_id = stop.stop_id
            if feed_config.stop_ids_are_uuids:
                stop_id = stop_id.replace("-", "")
            if feed_config.strip_stop_id_prefix and stop_id.startswith(
                feed_config.strip_stop_id_prefix
            ):
                stop_id = stop_id[len(feed_config.strip_stop_id_prefix) :]
            atco_code = f"{prefix}{stop_id}"
            # some feeds (e.g. Belgium's TEC) contain distinct stop_ids that
            # differ only by letter case, which collide with our atco_code
            # uniqueness (case-insensitive) - treat them as the same stop
            if existing_stop := stops_by_atco_code_upper.get(atco_code.upper()):
                stops[stop.stop_id] = existing_stop
                continue
            stop_point = StopPoint(
                atco_code=atco_code,
                common_name=stop.stop_name,
                indicator=get_platform_code(stop),
                active=True,
                source=source,
                latlong=f"POINT({stop.stop_lon} {stop.stop_lat})",
                timezone=timezone,
                bearing=stop.stop_name[0]
                if stop.stop_name[:3].upper() in ("NB ", "EB ", "SB ", "WB ")
                else "",
            )
            new_stops.append(stop_point)
            stops[stop.stop_id] = stop_point
            stops_by_atco_code_upper[atco_code.upper()] = stop_point
        for stop in new_stops:
            if feed_config.town_in_stop_names and (
                match := TOWN_IN_STOP_NAME.fullmatch(stop.common_name)
            ):
                stop.town, stop.common_name = match.groups()
            stop.common_name = stop.common_name[:48]
        StopPoint.objects.bulk_create(
            new_stops,
            update_conflicts=True,
            unique_fields=["atco_code"],
            update_fields=["common_name", "indicator", "latlong", "bearing", "town"],
        )

        logger.info("importing calendars")
        calendars = get_calendars(feed, source)

        colours = {
            (colour.background, colour.foreground): colour
            for colour in ServiceColour.objects.all()
        }

        route_operators = {}
        # routes with no useful route_short_name/route_long_name to show, or
        # whose route_long_name is unhelpful (feed_config.overwrite_route_long_name)
        # - their description gets derived from stop names further down, once
        # we know each route's representative trip and its first/last stops
        routes_needing_derived_description = []

        logger.info("importing routes")
        has_shapes = feed.shapes is not None
        route_rows = feed.get_routes(as_gdf=has_shapes)
        route_iter = route_rows.itertuples()
        if self.show_progress:
            route_iter = tqdm(route_iter, desc="routes", total=len(route_rows))
        for row in route_iter:
            operator = operators.get(get_str(row, "agency_id"))
            if operator is None and len(operators) == 1:
                # agency_id is optional if there's only one agency
                operator = next(iter(operators.values()))
            route_operators[row.route_id] = operator

            line_name = get_str(row, "route_short_name")
            long_name = get_str(row, "route_long_name")
            if feed_config.route_group_regex and (
                m := feed_config.route_group_regex.match(row.route_id)
            ):
                services_key = (operator.pk, m.group(1))
            else:
                services_key = (operator.pk, line_name)
            if services_key in existing_services:
                service = existing_services[services_key]
            else:
                service = Service(line_name=line_name)
                existing_services[services_key] = service
            service.line_name = line_name

            if row.route_id in existing_routes:
                route = existing_routes[row.route_id]
            else:
                route = Route(code=row.route_id)
            route.timezone = timezone
            route.source = source
            route.service = service
            route.line_name = line_name
            service.source = source
            service.description = route.description = long_name.removeprefix(
                f"{route.line_name} "
            )
            service.current = True

            if feed_config.overwrite_route_long_name or not (line_name or long_name):
                routes_needing_derived_description.append(route)

            if route_color := get_str(row, "route_color"):
                bg = normalise_colour(f"#{route_color}")
                fg = normalise_colour(f"#{get_str(row, 'route_text_color', '000000')}")
                if (bg, fg) not in colours:
                    colours[(bg, fg)] = ServiceColour.objects.create(
                        background=bg, foreground=fg
                    )
                service.colour = colours[(bg, fg)]

            if row.route_type in MODES:
                service.mode = MODES[row.route_type]
            if has_shapes and row.geometry:
                service.geometry = row.geometry.wkt

            service.save()
            service.operator.add(operator)
            route.save()

            routes.append(route)

            existing_routes[route.code] = route  # deals with duplicate rows

        logger.info("importing trips")
        existing_trips = {}
        for operator in operators.values():
            for trip in operator.trip_set.all():
                existing_trips[(operator.pk, trip.vehicle_journey_code)] = trip
        trips = {}
        # a representative trip id for each route, used below to derive a
        # route's description from its first and last stop names
        route_trip_ids = {}
        trip_rows = feed.trips.itertuples()
        if self.show_progress:
            trip_rows = tqdm(trip_rows, desc="trips", total=len(feed.trips))
        for row in trip_rows:
            route = existing_routes[row.route_id]
            operator = route_operators[row.route_id]
            route_trip_ids.setdefault(row.route_id, row.trip_id)
            headsign = get_str(row, "trip_headsign").removeprefix(f"{route.line_name} ")
            direction_id = getattr(row, "direction_id", None)
            ticket_machine_code = row.trip_id
            if feed_config.trip_id_strip_schedule_prefix and "_" in ticket_machine_code:
                ticket_machine_code = ticket_machine_code.split("_", 1)[1]
            trip = Trip(
                route=route,
                calendar=calendars[row.service_id],
                inbound=pd.notna(direction_id) and direction_id == 1,
                ticket_machine_code=ticket_machine_code,
                vehicle_journey_code=row.trip_id,
                block=re.sub(
                    r"^\d{4}-\d{2}-\d{2}:", "", get_str(row, "block_id", None) or ""
                )
                or None,
                operator=operator,
                headsign=headsign,
            )
            existing_trip_key = (operator.pk, trip.vehicle_journey_code)
            if existing_trip_key in existing_trips:
                # reuse existing trip id
                trip.id = existing_trips[existing_trip_key].id
            trips[trip.vehicle_journey_code] = trip
        del existing_trips

        logger.info("sorting stop times")
        stop_times_df = feed.stop_times.copy()
        # trim leading " " from times
        stop_times_df["arrival_time"] = stop_times_df.arrival_time.str.lstrip()
        stop_times_df["departure_time"] = stop_times_df.departure_time.str.lstrip()
        sorted_stop_times, first_stop_times, last_stop_times = (
            get_first_and_last_stop_times(stop_times_df)
        )
        del stop_times_df

        for trip_id in set_trip_times(trips, first_stop_times, last_stop_times, stops):
            logger.warning(f"trip {trip_id} has no stop times")

        if routes_needing_derived_description:
            logger.info("deriving route names from stop names")
            for route in routes_needing_derived_description:
                trip_id = route_trip_ids.get(route.code)
                if trip_id is None:
                    continue
                first_stop = stops.get(first_stop_times.stop_id.get(trip_id))
                last_stop = stops.get(last_stop_times.stop_id.get(trip_id))
                if not first_stop or not last_stop:
                    continue
                description = f"{first_stop.common_name} - {last_stop.common_name}"
                if description != route.description:
                    route.description = route.service.description = description
                    route.save(update_fields=["description"])
                    route.service.save(update_fields=["description"])

        logger.info("doing route links")
        feed_stops = {row.stop_id: row for row in feed.stops.itertuples()}
        stop_codes = {stop_id: stop.atco_code for stop_id, stop in stops.items()}
        do_route_links(feed, source, existing_routes, feed_stops, stop_codes)

        with transaction.atomic():
            logger.info("saving trips")
            trip_objs = [trip for trip in trips.values() if trip is not None]
            existing_trips = save_trips(
                trip_objs,
                fields=[
                    "route",
                    "calendar",
                    "start",
                    "end",
                    "destination",
                    "block",
                    "vehicle_journey_code",
                    "ticket_machine_code",
                    "inbound",
                    "headsign",
                ],
            )

            StopTime.objects.filter(trip__in=existing_trips).delete()

            # build and insert stop times in batches, rather than holding
            # every StopTime object (there can be tens of millions, for a
            # big feed like GTFS.de) in memory at once
            logger.info("importing stop times")
            stop_time_rows = sorted_stop_times.itertuples()
            if self.show_progress:
                stop_time_rows = tqdm(
                    stop_time_rows, desc="stop times", total=len(sorted_stop_times)
                )
            stop_times_batch = []
            for row in stop_time_rows:
                trip = trips[row.trip_id]

                is_last = (
                    row.stop_sequence == last_stop_times.stop_sequence[row.trip_id]
                )
                arrival, departure = get_arrival_and_departure(
                    row.arrival_time, row.departure_time, is_last
                )

                stop_time = StopTime(
                    arrival=arrival,
                    departure=departure,
                    sequence=row.stop_sequence,
                    trip=trip,
                    timing_point=bool(row.timepoint),
                    pick_up=(row.pickup_type != 1),
                    set_down=(row.drop_off_type != 1),
                )

                stop_time.stop = stops[row.stop_id]

                stop_times_batch.append(stop_time)
                if len(stop_times_batch) >= STOP_TIME_BATCH_SIZE:
                    StopTime.objects.bulk_create(stop_times_batch)
                    stop_times_batch = []
            if stop_times_batch:
                StopTime.objects.bulk_create(stop_times_batch)

            logger.info("finishing import")
            finish_gtfs_import(
                source,
                list(operators.values()),
                routes,
                trip_objs,
                update_geometry=True,
            )

            if self.cleanup_operator_nocs:
                # finish_gtfs_import already deleted this source's stale
                # Routes (and cascaded Trips/StopTimes) for skipped operators
                # (excluded_operators, or everyone but included_operators),
                # since they were left out of `operators`/`routes` above -
                # but it only marks a processed operator's now-routeless
                # Services as not current, via operator.trip_set, which is
                # operator-wide rather than scoped to this source. Doing
                # that for a skipped operator here instead (scoped to
                # `source`) avoids wiping that operator's Trips from its
                # *other*, dedicated source, while still clearing up this
                # source's now-empty Services for it.
                source.service_set.filter(
                    operator__noc__in=self.cleanup_operator_nocs,
                    current=True,
                    route__isnull=True,
                ).update(current=False)

            source.save(update_fields=["url", "datetime"])

        logger.info("done")
