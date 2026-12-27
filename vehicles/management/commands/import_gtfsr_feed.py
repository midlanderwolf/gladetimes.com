import json
import logging
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import requests
from django.conf import settings
from django.core.cache import cache
from django.utils.dateparse import parse_duration
from google.protobuf import json_format
from google.protobuf.message import DecodeError
from google.transit import gtfs_realtime_pb2

from busstops.models import DataSource
from bustimes.gtfs_feeds import FEEDS
from bustimes.models import Calendar, Trip

from ...models import Operator, Service, Vehicle, VehicleJourney
from .import_gtfsr_ie import Command as GTFSRCommand

logger = logging.getLogger(__name__)


def read_varint(data: bytes, pos: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        byte = data[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
        shift += 7


def unwrap_protobufjs_longs(value):
    """Some JSON-encoded GTFS-RT feeds (e.g. data.belgianmobility.io's
    Belgian feeds) were produced with a protobufjs-based tool that
    serializes int64 fields (e.g. timestamp) as a protobufjs Long -
    {"low": ..., "high": ..., "unsigned": ...} - rather than the
    proto3-standard plain number/decimal string, which trips up
    json_format.ParseDict. Recursively replace any such dict with the
    plain int it represents.
    """
    if isinstance(value, dict):
        if value.keys() == {"low", "high", "unsigned"}:
            return (value["high"] << 32) | (value["low"] & 0xFFFFFFFF)
        return {k: unwrap_protobufjs_longs(v) for k, v in value.items()}
    if isinstance(value, list):
        return [unwrap_protobufjs_longs(v) for v in value]
    return value


def parse_feed(data: bytes, content_type: str = ""):
    """Like FeedMessage.ParseFromString, but copes with the occasional entity
    whose declared length is slightly too short for its contents
    (which makes normal parsers reject the whole feed as corrupt - Skopje)
    by trying slightly longer lengths until the entity parses.

    Some feeds (e.g. data.belgianmobility.io's Belgian feeds) publish
    JSON-encoded GTFS-RT instead of protobuf - pass the response's
    Content-Type header as content_type to parse those too.
    """
    feed = gtfs_realtime_pb2.FeedMessage()
    if "json" in content_type:
        try:
            parsed = unwrap_protobufjs_longs(json.loads(data))
            json_format.ParseDict(parsed, feed, ignore_unknown_fields=True)
        except (ValueError, json_format.ParseError):
            logger.warning("unparseable JSON feed")
            feed.Clear()
        return feed
    try:
        feed.ParseFromString(data)
        return feed
    except DecodeError:
        feed.Clear()
    pos = 0
    end = len(data)
    while pos < end:
        tag, pos = read_varint(data, pos)
        if tag & 7 != 2:  # all FeedMessage fields are length-delimited
            logger.warning("unparseable feed from offset %s", pos)
            break
        length, pos = read_varint(data, pos)
        if tag >> 3 == 1:  # header
            feed.header.ParseFromString(data[pos : pos + length])
        elif tag >> 3 == 2:  # entity
            for fudge in range(4):
                entity = gtfs_realtime_pb2.FeedEntity()
                try:
                    entity.ParseFromString(data[pos : pos + length + fudge])
                except DecodeError:
                    continue
                length += fudge
                feed.entity.append(entity)
                break
            else:
                logger.warning("skipped unparseable entity at offset %s", pos)
        pos += length
    return feed


class Command(GTFSRCommand):
    def get_vehicle_identity(self, item):
        if self.feed.vehicle_id_prefer_label and item.vehicle.vehicle.label.strip():
            return item.vehicle.vehicle.label.strip()
        return item.vehicle.vehicle.id.strip()

    @staticmethod
    def get_journey_identity(item):
        # some feeds (e.g. HSL) never give a trip_id, so (route_id, trip_id,
        # start_date) alone can't tell consecutive trips on the same route
        # apart - worst case is a vehicle (e.g. a ferry) shuttling back and
        # forth on the same route all day, which would otherwise look like
        # one never-ending journey. start_time and direction_id are constant
        # for the duration of a single trip, so adding them is always safe.
        return (
            item.vehicle.trip.route_id,
            item.vehicle.trip.trip_id,
            item.vehicle.trip.start_date,
            item.vehicle.trip.start_time,
            item.vehicle.trip.direction_id,
        )

    @staticmethod
    def add_arguments(parser):
        GTFSRCommand.add_arguments(parser)
        parser.add_argument(
            "feed",
            choices=[
                name for name, feed in FEEDS.items() if feed.vehicle_positions_url
            ],
        )

    def handle(self, feed, *args, **options):
        self.set_feed(feed)
        super().handle(*args, **options)

    def set_feed(self, feed_name):
        self.feed_name = feed_name
        self.feed = FEEDS[feed_name]
        self.source_name = self.feed.source_name
        self.vehicle_code_scheme = self.feed.vehicle_code_scheme or self.feed.source_name
        self.stop_id_prefix = self.feed.stop_id_prefix

    def do_source(self):
        self.tzinfo = ZoneInfo(self.feed.timezone)
        self.source, _ = DataSource.objects.get_or_create(name=self.source_name)
        self.url = self.feed.vehicle_positions_url
        self.session.headers["User-Agent"] = "bustimes.org"
        if self.feed.api_key_setting:
            api_key = getattr(settings, self.feed.api_key_setting)
            if self.feed.api_key_param:
                # requests.Session.params are merged into every request
                # made through this session, including the separate
                # trip_updates_url request in get_items()
                self.session.params[self.feed.api_key_param] = api_key
            else:
                header = self.feed.api_key_header or "Authorization"
                self.session.headers[header] = api_key
        if self.feed.multi_operator:
            # there's no single Operator for a multi_operator feed - each
            # vehicle's operator is looked up (by route) in get_vehicle
            self.operator = None
            self.route_operators = {}
        else:
            # feeds with no static_url never run import_gtfs_feed (which
            # would otherwise create this Operator from agency.txt), so
            # create it here instead if it doesn't already exist
            self.operator, _ = Operator.objects.get_or_create(
                noc=self.feed.noc,
                defaults={
                    "name": self.feed.operator_name or self.feed.source_name,
                    "region_id": self.feed.region or None,
                },
            )
        return self

    def get_operator(self, route_id):
        if route_id not in self.route_operators:
            service = (
                Service.objects.filter(route__code=route_id, source=self.source)
                .prefetch_related("operator")
                .first()
            )
            self.route_operators[route_id] = service and service.operator.first()
        return self.route_operators[route_id]

    def get_items(self):
        # trip updates in a separate feed
        if self.feed.trip_updates_url and self.feed.trip_updates_url != self.url:
            try:
                response = self.session.get(
                    self.feed.trip_updates_url,
                    timeout=10,
                )
                response.raise_for_status()
            except requests.RequestException as e:
                logger.warning(e)
            else:
                self.cache_trip_updates(
                    parse_feed(
                        response.content, response.headers.get("Content-Type", "")
                    )
                )

        response = self.get_response()
        if response.status_code == 304:  # not modified
            return
        feed = parse_feed(response.content, response.headers.get("Content-Type", ""))
        if feed.header.timestamp:
            self.source.datetime = datetime.fromtimestamp(feed.header.timestamp, UTC)

        # trip updates in the same feed as vehicle positions
        if self.feed.trip_updates_url == self.url:
            self.cache_trip_updates(feed)

        # (Cap Cotentin sometimes lists vehicles with a trip but no position)
        return [
            item
            for item in feed.entity
            if item.HasField("vehicle") and item.vehicle.HasField("position")
        ]

    def cache_trip_updates(self, feed):
        trip_updates = {
            entity.trip_update.trip.trip_id: json_format.MessageToDict(
                entity.trip_update
            )
            for entity in feed.entity
            if entity.HasField("trip_update") and entity.trip_update.trip.trip_id
        }
        cache.set(f"{self.feed_name}_trip_updates", trip_updates, 300)

    def get_vehicle(self, item):
        vehicle_code = self.get_vehicle_identity(item)
        operator = self.operator
        if operator is None and item.vehicle.trip.route_id:
            operator = self.get_operator(item.vehicle.trip.route_id)
        if self.feed.fleet_code_prefer_id:
            fleet_code = vehicle_code
        else:
            fleet_code = item.vehicle.vehicle.label.strip() or vehicle_code
        return Vehicle.objects.get_or_create(
            {
                "fleet_code": fleet_code[:24],
                "reg": item.vehicle.vehicle.license_plate.replace(" ", "")[:24],
            },
            operator=operator,
            code=vehicle_code,
        )

    def get_journey(self, item, vehicle):
        now = self.get_datetime(item)
        if now.year == 1970:  # no timestamp
            now = self.source.datetime
        now = now.astimezone(self.tzinfo)
        journey = VehicleJourney(code=item.vehicle.trip.trip_id, date=now.date())

        start_date = None
        start_time = None
        if item.vehicle.trip.start_date:
            start_date = datetime.strptime(
                f"{item.vehicle.trip.start_date} 12:00:00",
                "%Y%m%d %H:%M:%S",
            )
            journey.date = start_date.date()

            # start_time may be after midnight (e.g. "26:25:00")
            # at the end of the operational day
            # (the noon minus 12 hours trick copes with daylight saving time)
            # (parse_duration("") is timedelta(0), not None)
            if (
                item.vehicle.trip.start_time
                and (start_time := parse_duration(item.vehicle.trip.start_time))
                is not None
            ):
                journey.datetime = (
                    start_date.replace(tzinfo=self.tzinfo)
                    - timedelta(hours=12)
                    + start_time
                )

        journey.route_name = item.vehicle.trip.route_id

        trip = journey.code and self.trips.get(journey.code)

        if (
            not trip
            and item.vehicle.trip.route_id
            and start_date
            and start_time is not None
        ):
            # feed doesn't give a trip_id (e.g. HSL) - identify the specific
            # trip from its route, scheduled start time and direction instead
            trips = Trip.objects.filter(
                route__source=self.source,
                route__service__current=True,
                route__code=item.vehicle.trip.route_id,
                start=start_time,
                inbound=item.vehicle.trip.direction_id == 1,
            )
            if len(trips) > 1:
                calendar_ids = [t.calendar_id for t in trips]
                trips = trips.filter(
                    calendar__in=Calendar.objects.active_on(start_date, calendar_ids)
                )
            trip = trips.first()

        if trip:
            journey.trip = trip

            if start_date:
                journey.datetime = (
                    start_date.replace(tzinfo=self.tzinfo)
                    - timedelta(hours=12)
                    + trip.start
                )
                if journey.datetime - now > timedelta(hours=12):
                    # `start_date` is today but the trip's operational day is yesterday
                    journey.datetime -= timedelta(days=1)
                    journey.date -= timedelta(days=1)

            journey.service = trip.route.service

            journey.route_name = journey.service.line_name
            journey.destination = trip.headsign or ""

        if not journey.trip and item.vehicle.trip.route_id:
            try:
                journey.service = Service.objects.get(
                    route__code=item.vehicle.trip.route_id, source=self.source
                )
            except Service.DoesNotExist:
                pass
            else:
                journey.route_name = journey.service.line_name

        if not vehicle.operator_id:
            # the feed may not give a route_id on the vehicle position itself
            # (so get_vehicle couldn't look up an operator), but now that the
            # trip/service has been resolved (e.g. via trip_id), backfill it
            operator_id = None
            if trip:
                operator_id = trip.operator_id
            elif journey.service_id:
                operator = journey.service.operator.first()
                operator_id = operator and operator.id
            if operator_id:
                vehicle.operator_id = operator_id
                vehicle.save(update_fields=["operator"])

        vehicle.latest_journey_data = json_format.MessageToDict(item)

        return journey
