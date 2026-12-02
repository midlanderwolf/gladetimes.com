import json
import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import bs4
import requests
from django.contrib.gis.geos import Point

from busstops.models import Service

from ...models import VehicleJourney, VehicleLocation
from ..import_live_vehicles import ImportLiveVehiclesCommand
from .import_vehicles import normalize_registration

logger = logging.getLogger(__name__)

TZ = ZoneInfo("Europe/London")

# the same "tmpanel"-style tracker vendor as Citylink (see import_citylink),
# but a different operator and a different instance - this one lives under a
# "skills_Medilink" tenant path, and needs no antiforgery token
BASE_URL = "https://bustracker.transittab.co.uk/skills_Medilink"

# RouteID -> used only to ask GetJourney for that route's current journeys;
# the response itself carries the service number (RouteNo), so there's no
# need to also hardcode those. Scraped from the "Search by Service Number"
# dropdown on https://bustracker.transittab.co.uk/skills_Medilink/Tracking -
# there's no API to list these, so if Skills adds a service to the tracker
# this list needs updating
ROUTE_IDS = (
    "1",  # MEDI
    "4",  # PPS1
)

HEADERS = {
    "X-Requested-With": "XMLHttpRequest",
    "Referer": f"{BASE_URL}/Tracking",
    "User-Agent": "bustimes.org",
}


class Command(ImportLiveVehiclesCommand):
    source_name = vehicle_code_scheme = "skills"
    operator = "SKIL"
    url = BASE_URL
    tzinfo = TZ

    def get_live_journeys(self, route_id):
        try:
            response = self.session.post(
                f"{BASE_URL}/Tracking/GetJourney",
                headers=HEADERS,
                data={
                    "FromStop": "",
                    "ToStop": "",
                    "RouteID": route_id,
                    "TicketNumber": "",
                    "IsStopSelection": "false",
                },
                timeout=10,
            )
            response.raise_for_status()
            data = response.json()
        except (requests.RequestException, ValueError):
            logger.exception("skills: GetJourney %s failed", route_id)
            return []

        if data.get("OpStatus") != "SUCCESS":
            return []

        soup = bs4.BeautifulSoup(data.get("JourneyList") or "", "html.parser")
        return [
            div
            for div in soup.find_all("div", attrs={"data-jrnyid": True})
            # "live" journeys that haven't actually started yet still get
            # data-islive="1" with no journey id to track GPS against
            if div.get("data-islive") == "1" and div.get("data-journeyid") != "0"
        ]

    def get_journey_stop(self, jrny_id, journey_id):
        try:
            response = self.session.post(
                f"{BASE_URL}/Tracking/GetJourneyStop",
                headers=HEADERS,
                data={"JrnyID": jrny_id, "JourneyID": journey_id},
                timeout=10,
            )
            response.raise_for_status()
            data = response.json()
        except (requests.RequestException, ValueError):
            logger.exception("skills: GetJourneyStop %s failed", jrny_id)
            return None

        if data.get("OpStatus") != "SUCCESS":
            return None

        # "entity" is itself a JSON string, not a nested object
        entity = json.loads(data["entity"])
        positions = entity.get("Table2")
        return positions[0] if positions else None

    def get_items(self):
        items = []
        for route_id in ROUTE_IDS:
            for div in self.get_live_journeys(route_id):
                jrny_id = div["data-jrnyid"]
                journey_id = div["data-journeyid"]

                position = self.get_journey_stop(jrny_id, journey_id)
                if not position or not position.get("Lat") or not position.get("Lng"):
                    continue

                reg = normalize_registration(
                    position.get("BusReg") or div.get("data-busreg")
                )
                if not reg:
                    continue

                # the tracker only gives a start *date* and separate start/end
                # *times* - combine them into full datetimes (stored as
                # isoformat strings, not datetime objects, since this dict
                # ends up saved verbatim into Vehicle.latest_journey_data, a
                # JSONField that can't serialize a raw datetime)
                start = datetime.strptime(
                    div["data-startdate"], "%d/%m/%Y %H:%M:%S"
                ).replace(tzinfo=TZ)
                end_time = datetime.strptime(div["data-endtime"], "%H:%M").time()
                end = datetime.combine(start.date(), end_time, tzinfo=TZ)
                if end < start:
                    end += timedelta(days=1)  # journey runs past midnight

                geo_dt_time = datetime.fromisoformat(position["GeoDtTime"]).replace(
                    tzinfo=TZ
                )

                items.append(
                    {
                        "BusReg": reg,
                        "JrnyID": jrny_id,
                        "JourneyID": journey_id,
                        "RouteID": route_id,
                        "RouteNo": div.get("data-routeno", ""),
                        "StartStop": div.get("data-startstop", ""),
                        "EndStop": div.get("data-endstop", ""),
                        "Start": start.isoformat(),
                        "End": end.isoformat(),
                        "Lat": float(position["Lat"]),
                        "Lng": float(position["Lng"]),
                        "GeoDtTime": geo_dt_time.isoformat(),
                        "BusStatus": position.get("BusStatus", ""),
                        "Deviation": position.get("Deviation", ""),
                        "Occupancy": position.get("Occupancy", ""),
                    }
                )
        return items

    @staticmethod
    def get_datetime(item):
        return datetime.fromisoformat(item["GeoDtTime"])

    @staticmethod
    def get_vehicle_identity(item):
        return item["BusReg"]

    @staticmethod
    def get_journey_identity(item):
        return (item["JrnyID"], item["Start"])

    @staticmethod
    def get_item_identity(item):
        return item["GeoDtTime"]

    @staticmethod
    def get_line_name(item):
        return item["RouteNo"]

    def get_vehicle(self, item):
        reg = item["BusReg"]
        vehicle = self.vehicles.filter(operator_id=self.operator, reg=reg).first()
        if vehicle:
            return vehicle, False
        return self.vehicles.get_or_create(
            {"source": self.source, "reg": reg},
            operator_id=self.operator,
            code=reg,
        )

    def get_journey(self, item, vehicle):
        journey = VehicleJourney()
        journey.code = item["JrnyID"]
        journey.route_name = self.get_line_name(item)
        journey.destination = item["EndStop"]
        journey.datetime = datetime.fromisoformat(item["Start"])
        journey.service = Service.objects.filter(
            line_name=journey.route_name,
            operator=self.operator,
            current=True,
        ).first()
        if journey.service:
            journey.trip = journey.get_trip(departure_time=journey.datetime)
        return journey

    def create_vehicle_location(self, item):
        return VehicleLocation(latlong=Point(item["Lng"], item["Lat"]))
