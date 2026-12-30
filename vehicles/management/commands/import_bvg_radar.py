"""Live BVG (Berlin) vehicle positions, via the community-run
v6.bvg.transport.rest wrapper around BVG's own app backend.

VBB's own official GTFS-R feed (https://production.gtfsrt.vbb.de/data) only
publishes TripUpdate entities - no VehiclePosition ones - so there's nothing
to track on the live map from that. This radar endpoint fills that gap, but
it's a different API shape entirely (plain JSON, not GTFS-RT protobuf), and:

- it covers the whole VBB area (S-Bahn, regional trains, other operators'
  buses), not just BVG - so movements are filtered to only those whose
  line.operator.id is exactly "berliner-verkehrsbetriebe"
- there's no vehicle id at all, stable or otherwise - only a HAFAS-style
  tripId per journey (confirmed stable across polls by hand) - so, like
  import_gtfsr_mvg.py, this tracks positions per-journey rather than
  per-vehicle (VehicleJourney.vehicle stays None)
- tripId doesn't match the trip_id in VBB's own static GTFS feed (different
  id schemes entirely) - so a movement is linked to an already-imported Trip
  on a best-effort basis: same line_name, running today, and (if more than
  one candidate) whichever's scheduled time at a shared stop is closest to
  the movement's own next-stopover time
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
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from busstops.models import DataSource
from bustimes.models import Calendar, StopTime, Trip

from ...models import VehicleJourney, VehicleLocation
from ...utils import VEHICLE_POSITIONS_CHANNEL, calculate_bearing
from .. import import_live_vehicles
from ..import_live_vehicles import ImportLiveVehiclesCommand

logger = logging.getLogger(__name__)

# v6.bvg.transport.rest's operator id for BVG - other operators (S-Bahn
# Berlin, ODEG, regional DB services etc.) also show up in /radar since it
# covers the whole VBB area, and are dropped
OPERATOR_ID = "berliner-verkehrsbetriebe"
OPERATOR_NOC = "6w"
SOURCE_NAME = "VBB"  # same DataSource as import_gtfs_feed vbb's static data
STOP_PREFIX = "vbb-"

# the whole of Berlin, with a little margin for BVG routes that cross into
# Brandenburg - /radar caps results at 1500 regardless of the "results"
# param, so full-fleet coverage at absolute peak isn't guaranteed
BBOX = {"north": 52.68, "west": 13.08, "south": 52.33, "east": 13.78}


class Command(ImportLiveVehiclesCommand):
    source_name = SOURCE_NAME
    url = "https://v6.bvg.transport.rest/radar"

    def do_source(self):
        self.tzinfo = ZoneInfo("Europe/Berlin")
        self.source, _ = DataSource.objects.get_or_create(name=SOURCE_NAME)
        self.session.headers["User-Agent"] = "bustimes.org"
        self.journeys = {}
        return self

    def get_items(self):
        try:
            response = self.session.get(
                self.url, params=BBOX | {"results": 1500}, timeout=20
            )
            response.raise_for_status()
        except requests.RequestException as e:
            logger.warning(e)
            return []

        data = response.json()
        if updated_at := data.get("realtimeDataUpdatedAt"):
            self.source.datetime = datetime.fromtimestamp(updated_at, UTC)

        return [
            item
            for item in data.get("movements", ())
            if item.get("line", {}).get("operator", {}).get("id") == OPERATOR_ID
        ]

    @staticmethod
    def get_vehicle_identity(item):
        return item["tripId"]

    # there's no separate concept of "same vehicle, different journey" here -
    # tripId already identifies the journey itself
    get_journey_identity = get_vehicle_identity

    @staticmethod
    def get_item_identity(item):
        location = item["location"]
        return (location["latitude"], location["longitude"])

    def find_trip(self, line_name, when, stopovers):
        candidates = list(
            Trip.objects.filter(
                route__source=self.source, route__line_name=line_name
            ).select_related("route__service")
        )
        if not candidates:
            return None

        calendar_ids = {trip.calendar_id for trip in candidates if trip.calendar_id}
        active_calendar_ids = set(
            Calendar.objects.active_on(when, calendar_ids).values_list(
                "id", flat=True
            )
        )
        candidates = [t for t in candidates if t.calendar_id in active_calendar_ids]
        if not candidates:
            return None
        if len(candidates) == 1:
            return candidates[0]

        midnight = datetime.combine(when, datetime.min.time(), tzinfo=self.tzinfo)
        best, best_diff = None, None
        for ifopt, planned in stopovers:
            if not ifopt or not planned:
                continue
            for stop_time in StopTime.objects.filter(
                trip__in=candidates,
                stop__atco_code__startswith=f"{STOP_PREFIX}{ifopt}:",
            ).select_related("trip"):
                seconds = (
                    stop_time.departure
                    if stop_time.departure is not None
                    else stop_time.arrival
                )
                if seconds is None:
                    continue
                diff = abs((midnight + seconds - planned).total_seconds())
                if diff < 600 and (best_diff is None or diff < best_diff):
                    best, best_diff = stop_time.trip, diff
            if best:
                break
        return best

    def get_journey(self, item):
        trip_id = item["tripId"]

        if journey := (
            VehicleJourney.objects.filter(
                source=self.source, vehicle=None, code=trip_id
            )
            .select_related("service", "trip__route__service")
            .first()
        ):
            return journey

        line_name = item.get("line", {}).get("name") or ""
        direction = item.get("direction") or ""
        stopovers = [
            (
                stopover.get("stop", {}).get("ids", {}).get("ifopt"),
                parse_datetime(
                    stopover.get("plannedDeparture")
                    or stopover.get("plannedArrival")
                    or ""
                ),
            )
            for stopover in item.get("nextStopovers") or []
        ][:3]

        journey = VehicleJourney(
            source=self.source,
            vehicle=None,
            code=trip_id,
            route_name=line_name,
            destination=direction[:255],
        )

        now_local = timezone.localtime(self.source.datetime, self.tzinfo)
        candidate_dates = [now_local.date()]
        if now_local.hour < 4:
            # a trip that started before midnight is still "yesterday's"
            candidate_dates.append(now_local.date() - timedelta(days=1))

        trip = None
        journey.date = candidate_dates[0]
        for a_date in candidate_dates:
            if trip := self.find_trip(line_name, a_date, stopovers):
                journey.date = a_date
                break

        if trip:
            journey.trip = trip
            journey.service = trip.route.service
            journey.route_name = trip.route.service.line_name
            journey.destination = trip.headsign or direction[:255]
            midnight = datetime.combine(
                journey.date, datetime.min.time(), tzinfo=self.tzinfo
            )
            journey.datetime = midnight + trip.start
            if not journey.service.tracking:
                journey.service.tracking = True
                journey.service.save(update_fields=["tracking"])
        else:
            journey.datetime = self.source.datetime

        journey.save()

        return journey

    def create_vehicle_location(self, item):
        location = item["location"]
        return VehicleLocation(latlong=Point(location["longitude"], location["latitude"]))

    def handle_items(self, items, identities):
        for item, identity in zip(items, identities):
            self.handle_item(item)
            self.identifiers[identity] = self.get_item_identity(item)

    def handle_item(self, item):
        trip_id = item["tripId"]
        if not (journey := self.journeys.get(trip_id)):
            journey = self.get_journey(item)
            self.journeys[trip_id] = journey

        updated_at = self.source.datetime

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
            redis_json["vehicle"] = {
                "name": "BVG",
                "colour": "#FFE500",
                "css": "#FFE500",
                "right_css": "#FFE500",
            }
        if journey.service_id and "service" in redis_json:
            redis_json["service"]["url"] = journey.service.get_absolute_url()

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
