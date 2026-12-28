import json
import logging
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import bs4
import requests
from asgiref.sync import async_to_sync
from channels.exceptions import ChannelFull
from channels.layers import get_channel_layer
from django.contrib.gis.geos import Point

from busstops.models import Service

from ... import rtpi
from ...models import Livery, VehicleJourney, VehicleLocation
from ...utils import VEHICLE_POSITIONS_CHANNEL, calculate_bearing
from .. import import_live_vehicles
from ..import_live_vehicles import ImportLiveVehiclesCommand

logger = logging.getLogger(__name__)

TZ = ZoneInfo("Europe/Dublin")

# the same tmpanel "Standard" tracker software as Skills' first tracker (see
# the git history of import_skills.py) and Citylink, but Wexford Bus's own
# instance, and unlike either of those, this one sends no vehicle
# identification whatsoever - no registration, no fleet number, nothing, in
# any field of any response. So, like import_gtfsr_flixbus, this tracks
# journeys directly with no underlying Vehicle record, rather than inventing
# a fake one that would either get reused across different real vehicles
# (misleading vehicle history) or pile up a new junk Vehicle row every day
BASE_URL = "https://tracking.wexfordbus.com"
PAGE_URL = f"{BASE_URL}/Standard"

# (RouteGroupID, Direction) pairs to ask GetJourney about. Scraped from the
# "DrpSearchStopRoute" dropdown on https://tracking.wexfordbus.com/Standard,
# where each route option's value is "1|RouteGroupID|Direction|RouteNo|..." -
# there's no API to list these, so if Wexford Bus adds a route to the
# tracker this list needs updating. The response itself carries the service
# number (RouteNo), so there's no need to also hardcode those
ROUTE_GROUPS = (
    ("8", "0"),
    ("8", "11"),  # 340
    ("9", "0"),
    ("9", "11"),  # 376
    ("3", "0"),
    ("3", "11"),  # 740
    ("7", "0"),
    ("7", "11"),  # 740A
    ("6", "0"),
    ("6", "11"),  # 740X
    ("10", "0"),
    ("10", "11"),  # UM11
    ("11", "0"),
    ("11", "11"),  # WI08
    ("12", "0"),  # WX1 - a loop, so only one direction
    ("13", "0"),  # WX2 - likewise
)

HEADERS = {
    "X-Requested-With": "XMLHttpRequest",
    "Referer": PAGE_URL,
    "User-Agent": "bustimes.org",
}

# the token the tracker's own JS reads out of the page and sends back in the
# "RequestVerificationToken" header - without it every endpoint just returns
# {"OpStatus": "NOTAUTH2"}
TOKEN_RE = re.compile(r"TokenHeaderValue = '([^']+)'")

# the journey list is HTML, and each journey's details are only in the onclick
# handler: ActiveStopRoute(this, JrnyID, MyStageName, IsRealTime, JourneyID,
# RouteNo, StartStage, EndStage, JourneyStartTime, JourneyEndTime)
ONCLICK_RE = re.compile(
    r"ActiveStopRoute\(this," + ",".join([r"'([^']*)'"] * 9) + r"\)"
)

# the position of the bus is only in a <script> the server generates, as the
# first element of a "markersLiveTT" array of [lat, lng, popupHtml] triples
MARKERS_RE = re.compile(
    r"markersLiveTT\s*=\s*\[\s*\[\s*(-?[\d.]+)\s*,\s*(-?[\d.]+)\s*,"
)

# "Last updated: 19 May 2022 09:00:33", in both the "LastUpdated" field and
# the marker popup. When the journey hasn't started the field is prose
# instead ("Journey not started yet."), hence matching rather than parsing
LAST_UPDATED_RE = re.compile(r"(\d{1,2} \w{3,} \d{4} \d{2}:\d{2}:\d{2})")


def parse_last_updated(match):
    """The month is sometimes abbreviated ("19 May 2022"), sometimes not"""
    for format in ("%d %b %Y %H:%M:%S", "%d %B %Y %H:%M:%S"):
        try:
            return datetime.strptime(match.group(1), format).replace(tzinfo=TZ)
        except ValueError:
            continue
    logger.error("wexfordbus: couldn't parse timestamp %s", match.group(1))


class Command(ImportLiveVehiclesCommand):
    # a distinct name from the "Wexford Bus" DataSource the GTFS timetable
    # import already uses - sharing that name would mean this command's
    # frequent polling clobbers the timetable source's own DataSource.datetime
    source_name = "WexfordBusTracking"

    # the user-facing label shown on the map (the "tab" in the vehicle
    # popup, and what we look up a Livery by) - deliberately NOT the same as
    # source_name above
    display_name = "Wexford Bus"

    operator = "ie-7778193"
    url = BASE_URL
    tzinfo = TZ

    token = None

    def do_source(self):
        # a real Livery is optional - if Wexford Bus doesn't have one (yet),
        # the vehicle dict we inject below just goes out with a name and no
        # colour, which the frontend renders with a default marker style
        self.livery = Livery.objects.filter(name=self.display_name).first()
        self.journeys = {}  # journey identity -> VehicleJourney, so we don't
        # have to hit the database again for every poll of a journey already
        # live from a previous poll
        return super().do_source()

    def get_token(self, force=False):
        """Scrape the antiforgery token out of the tracker page.

        It's reused across updates - it only gets re-scraped when the
        tracker starts rejecting it, so that a token isn't fetched every
        update
        """
        if self.token and not force:
            return self.token
        try:
            response = self.session.get(PAGE_URL, headers=HEADERS, timeout=10)
            response.raise_for_status()
        except requests.RequestException:
            logger.exception("wexfordbus: couldn't load %s", PAGE_URL)
            return None
        match = TOKEN_RE.search(response.text)
        if not match:
            logger.error("wexfordbus: no RequestVerificationToken in %s", PAGE_URL)
            return None
        self.token = match.group(1)
        return self.token

    def post(self, path, data, retried=False):
        token = self.get_token()
        if not token:
            return None
        try:
            response = self.session.post(
                f"{BASE_URL}/{path}",
                headers={**HEADERS, "RequestVerificationToken": token},
                data=data,
                timeout=10,
            )
            response.raise_for_status()
            json_response = response.json()
        except (requests.RequestException, ValueError):
            logger.exception("wexfordbus: %s failed", path)
            return None

        if json_response.get("OpStatus") == "NOTAUTH2" and not retried:
            # the token has expired - scrape a new one and try once more
            self.get_token(force=True)
            return self.post(path, data, retried=True)

        return json_response

    def get_journeys(self, route_group_id, direction):
        """The journeys the tracker is currently listing for a route.

        It's a list of *scheduled* journeys - whether any of them is
        actually running is only knowable by asking NewGetJourneyTraking
        about each one
        """
        json_response = self.post(
            "Standard/GetJourney",
            {
                "RouteGroupID": route_group_id,
                "MyStageName": "",
                "Direction": direction,
            },
        )
        if not json_response or json_response.get("OpStatus") != "SUCCESS":
            # "No journey available" outside the hours the route runs
            return []

        soup = bs4.BeautifulSoup(json_response.get("JourneyList") or "", "html.parser")
        journeys = []
        for div in soup.find_all("div", onclick=True):
            match = ONCLICK_RE.search(div["onclick"])
            if match:
                journeys.append(match.groups())
        return journeys

    def get_tracking(self, journey):
        (
            jrny_id,
            my_stage_name,
            _is_real_time,
            journey_id,
            route_no,
            start_stage,
            end_stage,
            start_time,
            end_time,
        ) = journey
        return self.post(
            "Standard/NewGetJourneyTraking",
            {
                "JrnyID": jrny_id,
                "MyStageName": my_stage_name,
                "Zoomlevel": "11",
                # the tracker only needs to send back the route geometry when
                # the map is first drawn, which it never is here
                "RouteDraw": "0",
                "IsRefresh": "1",
                "JourneyID": journey_id,
                "RouteNo": route_no,
                "StartStage": start_stage,
                "EndStage": end_stage,
                "JourneyStartTime": start_time,
                "JourneyEndTime": end_time,
                "Reload": "0",
            },
        )

    def get_items(self):
        items = []
        now = self.source.datetime or datetime.now(TZ)
        today = now.astimezone(TZ).date()

        current_keys = set()
        for route_group_id, direction in ROUTE_GROUPS:
            for journey in self.get_journeys(route_group_id, direction):
                tracking = self.get_tracking(journey)
                if not tracking or tracking.get("IsLiveJourney") != "1":
                    continue

                script = tracking.get("StrScriptHtml") or ""
                position = MARKERS_RE.search(script)
                if not position:
                    continue

                (
                    jrny_id,
                    _my_stage_name,
                    _is_real_time,
                    _journey_id,
                    route_no,
                    start_stage,
                    end_stage,
                    start_time,
                    _end_time,
                ) = journey

                # the tracker only gives a time of day, not a date
                start = datetime.combine(
                    today, datetime.strptime(start_time, "%H:%M").time(), tzinfo=TZ
                )
                if start - now > timedelta(hours=12):
                    start -= timedelta(days=1)  # journey started yesterday
                elif now - start > timedelta(hours=12):
                    start += timedelta(days=1)  # journey starts tomorrow

                # a timestamp for the position, out of "LastUpdated" if it's
                # there, else out of the marker popup, else the fetch time -
                # stored as an isoformat string, not a datetime object, since
                # this dict gets handled as plain JSON throughout
                last_updated = LAST_UPDATED_RE.search(
                    tracking.get("LastUpdated") or ""
                ) or LAST_UPDATED_RE.search(script)
                datetime_ = parse_last_updated(last_updated) if last_updated else None
                if datetime_ is None:
                    datetime_ = now

                item = {
                    "JrnyID": jrny_id,
                    "RouteNo": route_no,
                    "StartStage": start_stage,
                    "EndStage": end_stage,
                    "Start": start.isoformat(),
                    "Lat": float(position.group(1)),
                    "Lng": float(position.group(2)),
                    "LastUpdated": datetime_.isoformat(),
                }
                current_keys.add(self.get_vehicle_identity(item))
                items.append(item)

        # drop any cached journeys that aren't live any more
        self.journeys = {
            key: journey
            for key, journey in self.journeys.items()
            if key in current_keys
        }
        return items

    @staticmethod
    def get_datetime(item):
        return datetime.fromisoformat(item["LastUpdated"])

    @staticmethod
    def get_vehicle_identity(item):
        # there's no vehicle identity on this feed at all - key on the
        # journey itself instead (see get_journey_for_key/handle_item)
        return (item["JrnyID"], item["Start"])

    @staticmethod
    def get_journey_identity(item):
        return (item["JrnyID"], item["Start"])

    @staticmethod
    def get_item_identity(item):
        return item["LastUpdated"]

    def get_journey_for_key(self, jrny_id, start):
        start = datetime.fromisoformat(start)

        existing = (
            VehicleJourney.objects.filter(
                source=self.source, vehicle=None, code=jrny_id, datetime=start
            )
            .select_related("service")
            .first()
        )
        if existing:
            return existing

        journey = VehicleJourney(
            source=self.source,
            vehicle=None,
            code=jrny_id,
            datetime=start,
            date=start.date(),
        )
        return journey

    def finish_journey(self, journey, item):
        """Fill in a newly-created journey's route/service/trip, then save it"""
        journey.route_name = item["RouteNo"]
        journey.destination = item["EndStage"]
        journey.service = Service.objects.filter(
            line_name=journey.route_name,
            operator=self.operator,
            current=True,
        ).first()
        if journey.service:
            journey.trip = journey.get_trip(departure_time=journey.datetime)
        journey.save()
        return journey

    def handle_items(self, items, identities):
        for item, identity in zip(items, identities):
            self.handle_item(item)
            self.identifiers[identity] = self.get_item_identity(item)

    def handle_item(self, item):
        key = self.get_vehicle_identity(item)
        journey = self.journeys.get(key)
        if not journey:
            journey = self.get_journey_for_key(*key)
            if not journey.id:
                journey = self.finish_journey(journey, item)
            self.journeys[key] = journey

        updated_at = self.get_datetime(item)

        redis_client = import_live_vehicles.redis_client
        # there's never a real vehicle id to switch over to here (unlike
        # import_gtfsr_flixbus, which can inherit one from another source),
        # but using the same "journey.vehicle_id or -journey.id" shape keeps
        # this consistent with that pattern, and costs nothing
        vehicle_or_journey_id = journey.vehicle_id or -journey.id

        latest = redis_client.get(f"vehicle{vehicle_or_journey_id}")
        if latest:
            latest = json.loads(latest)
            if datetime.fromisoformat(latest["datetime"]) >= updated_at:
                return

        location = VehicleLocation(latlong=Point(item["Lng"], item["Lat"]))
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
            # this is what makes the vehicle show up at all - get_vehicle_locations
            # (vehicles/views.py) only looks a vehicle up in the database when
            # "vehicle" isn't already in the item, and there's no database Vehicle
            # row behind a negative id for it to find
            redis_json["vehicle"] = {"name": self.display_name}
            if self.livery:
                redis_json["vehicle"]["livery"] = self.livery.id
                redis_json["vehicle"]["colour"] = self.livery.colour

        if journey.service_id and "service" in redis_json:
            redis_json["service"]["url"] = journey.service.get_absolute_url()

        if "trip_id" in redis_json:
            try:
                rtpi.add_progress_and_delay(
                    redis_json, tzinfo=self.tzinfo, modified_at=rtpi.UNKNOWN
                )
            except Exception:
                logger.exception("wexfordbus: error calculating progress and delay")

        pipeline = redis_client.pipeline(transaction=False)
        pipeline.geoadd(
            "vehicle_location_locations",
            [location.latlong.x, location.latlong.y, location.id],
        )
        if journey.service_id:
            pipeline.sadd(f"service{journey.service_id}vehicles", location.id)
        pipeline.sadd(f"operator{self.operator}vehicles", location.id)
        pipeline.set(f"vehicle{location.id}", json.dumps(redis_json), ex=3600)
        pipeline.execute()

        # push straight to any browser tab with the map already open, so it
        # doesn't have to wait for its next poll to see this move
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
                # distribute_vehicle_locations worker isn't keeping up (or is
                # down) - drop this update rather than blocking the importer
                logger.error(e)
