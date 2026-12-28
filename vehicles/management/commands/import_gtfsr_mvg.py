"""MVG (Munich) GTFS-R feed.

Unlike every other GTFS-R feed this project imports, MVG's vehicle.vehicle.id
isn't a per-vehicle identifier at all - it (and the entity's own top-level
id, which carries the same number) changes every time a vehicle starts a new
trip, and there's no label/license_plate to fall back to either. Creating a
Vehicle per polled id (as the generic import_gtfsr_feed command does) means a
new row forever, one per trip.

So, like import_gtfsr_flixbus.py (which has the same problem), this tracks
live positions per-journey instead of per-vehicle: VehicleJourney.vehicle
stays None, and Redis entries are keyed by -journey.id rather than a real
vehicle id.
"""

import json
import logging
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import requests
from asgiref.sync import async_to_sync
from channels.exceptions import ChannelFull
from channels.layers import get_channel_layer
from django.contrib.gis.geos import Point
from django.core.cache import cache
from django.utils.dateparse import parse_duration
from google.protobuf import json_format

from busstops.models import DataSource

from ... import rtpi
from ...models import VehicleJourney
from ...utils import VEHICLE_POSITIONS_CHANNEL, calculate_bearing
from .. import import_live_vehicles
from .import_gtfsr_feed import parse_feed
from .import_gtfsr_ie import Command as GTFSRCommand

logger = logging.getLogger(__name__)

OPERATOR_NOC = "2e"  # Stadtwerke München, as imported by `import_gtfs_feed mvg`


class Command(GTFSRCommand):
    source_name = "MVG"
    stop_id_prefix = "mvg-"  # match import_gtfs_feed mvg's stop_id_prefix

    def do_source(self):
        self.tzinfo = ZoneInfo("Europe/Berlin")
        self.source, _ = DataSource.objects.get_or_create(name=self.source_name)
        self.url = "https://proxy.busone.app/mvg/gtfs-rt/vehicle-positions.pb"
        self.trip_updates_url = "https://proxy.busone.app/mvg/gtfs-rt/trip-updates.pb"
        self.session.headers["User-Agent"] = "bustimes.org"
        self.journeys = {}
        return self

    def get_items(self):
        # trip updates in a separate feed
        try:
            response = self.session.get(self.trip_updates_url, timeout=10)
            response.raise_for_status()
        except requests.RequestException as e:
            logger.warning(e)
        else:
            self.cache_trip_updates(parse_feed(response.content))

        response = self.get_response()
        if response.status_code == 304:  # not modified
            return
        feed = parse_feed(response.content)
        if feed.header.timestamp:
            self.source.datetime = datetime.fromtimestamp(feed.header.timestamp, UTC)

        return [
            item
            for item in feed.entity
            if item.HasField("vehicle") and item.vehicle.HasField("position")
        ]

    @staticmethod
    def cache_trip_updates(feed):
        trip_updates = {
            entity.trip_update.trip.trip_id: json_format.MessageToDict(
                entity.trip_update
            )
            for entity in feed.entity
            if entity.HasField("trip_update") and entity.trip_update.trip.trip_id
        }
        cache.set("mvg_trip_updates", trip_updates, 300)

    @staticmethod
    def get_vehicle_identity(item):
        # no stable vehicle id exists, so use the journey's own identity
        # instead (trips aren't expected to overlap for the same vehicle)
        return (
            item.vehicle.trip.trip_id,
            item.vehicle.trip.start_date,
            item.vehicle.trip.start_time,
        )

    def get_journey(self, trip_code, start_date, start_time):
        date = datetime.strptime(start_date, "%Y%m%d").date()

        if journey := (
            VehicleJourney.objects.filter(
                source=self.source, vehicle=None, code=trip_code, date=date
            )
            .select_related("service")
            .first()
        ):
            return journey

        journey = VehicleJourney(
            source=self.source,
            vehicle=None,
            code=trip_code,
            date=date,
        )

        # (the noon minus 12 hours trick copes with daylight saving time)
        noon = datetime.strptime(f"{start_date} 12:00:00", "%Y%m%d %H:%M:%S").replace(
            tzinfo=self.tzinfo
        )

        if trip := self.trips.get(trip_code):
            journey.trip = trip
            journey.datetime = noon - timedelta(hours=12) + trip.start
            journey.service = trip.route.service
            journey.route_name = trip.route.service.line_name
            journey.destination = trip.headsign or ""
        else:
            journey.datetime = noon - timedelta(hours=12) + parse_duration(start_time)

        if journey.datetime - self.source.datetime > timedelta(hours=12):
            # `start_date` is today but the trip's operational day is yesterday
            journey.datetime -= timedelta(days=1)
            journey.date -= timedelta(days=1)

        if journey.service and not journey.service.tracking:
            journey.service.tracking = True
            journey.service.save(update_fields=["tracking"])

        journey.save()

        return journey

    def handle_items(self, items, identities):
        for item, identity in zip(items, identities):
            self.handle_item(item)
            self.identifiers[identity] = self.get_item_identity(item)

    def handle_item(self, item):
        key = self.get_vehicle_identity(item)
        if not (journey := self.journeys.get(key)):
            journey = self.get_journey(*key)
            self.journeys[key] = journey

        updated_at = self.get_datetime(item)

        redis_client = import_live_vehicles.redis_client

        # a human editor may since have linked this journey to a real
        # Vehicle (e.g. from the admin) - prefer that id if so
        vehicle_or_journey_id = journey.vehicle_id or -journey.id

        latest = redis_client.get(f"vehicle{vehicle_or_journey_id}")
        if latest:
            latest = json.loads(latest)
            if datetime.fromisoformat(latest["datetime"]) >= updated_at:
                return

        location = self.create_vehicle_location(item)
        location.datetime = updated_at
        location.journey = journey
        location.id = vehicle_or_journey_id

        if latest and location.heading is None:
            latest_latlong = Point(*latest["coordinates"])
            if latest_latlong.equals_exact(location.latlong, 0.001):
                location.heading = latest["heading"]
            else:
                location.heading = calculate_bearing(latest_latlong, location.latlong)

        redis_json = location.get_redis_json(tz=self.tzinfo)
        if not journey.vehicle_id:
            redis_json["vehicle"] = {"name": "MVG"}
        if journey.service_id and "service" in redis_json:
            redis_json["service"]["url"] = journey.service.get_absolute_url()
        if "trip_id" in redis_json:
            try:
                rtpi.add_progress_and_delay(
                    redis_json, tzinfo=self.tzinfo, modified_at=rtpi.UNKNOWN
                )
            except Exception:
                logger.exception("error calculating progress and delay")

        pipeline = redis_client.pipeline(transaction=False)
        pipeline.geoadd(
            "vehicle_location_locations",
            [location.latlong.x, location.latlong.y, location.id],
        )
        if journey.service_id:
            pipeline.sadd(f"service{journey.service_id}vehicles", location.id)
        pipeline.sadd(f"operator{OPERATOR_NOC}vehicles", location.id)
        pipeline.set(f"vehicle{location.id}", json.dumps(redis_json), ex=3600)
        pipeline.execute()

        channel_layer = get_channel_layer()
        if channel_layer is not None:
            try:
                async_to_sync(channel_layer.send)(
                    VEHICLE_POSITIONS_CHANNEL,
                    {
                        "type": "move_vehicles",
                        "items": [
                            (
                                journey.get_redis_key(),
                                int(location.datetime.timestamp()),
                                location.latlong.x,
                                location.latlong.y,
                            )
                        ],
                    },
                )
            except ChannelFull as e:
                logger.error(e)
