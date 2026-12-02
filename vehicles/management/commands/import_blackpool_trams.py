from datetime import timedelta

from django.contrib.gis.geos import Point
from django.db.models import Q

from busstops.models import Service, StopPoint

from ...models import VehicleJourney, VehicleLocation
from ...utils import redis_client
from ..import_live_vehicles import ImportLiveVehiclesCommand


class Command(ImportLiveVehiclesCommand):
    """Imports Blackpool Transport's tram positions.

    This feed gives no trip or journey reference at all - just a vehicle,
    a direction, and a position - so every trip has to be guessed from the
    tram's position. Blackpool trams run a single linear corridor between
    Fleetwood Ferry and Starr Gate, so restricting candidate stops to ones
    actually on that corridor (rather than every stop in the database)
    makes "nearest stop" meaningful, and the destination can be pinned
    exactly by direction rather than guessed by fuzzy name search.
    """

    source_name = vehicle_code_scheme = "BTS"
    url = "https://bts.arcticapi.com/network/vehicles"
    operator_id = "BLAC"

    # direction -> (destination name, destination StopPoint atco code)
    destinations = {
        "outbound": ("Starr Gate", "9400ZZBPSRG1"),
        "inbound": ("Fleetwood Ferry", "2500ZZBPFWF1"),
    }

    _service = None
    _stops = None

    @property
    def service(self):
        if self._service is None:
            self._service = Service.objects.get(
                operator__noc=self.operator_id, line_name="Tram", current=True
            )
        return self._service

    @property
    def stops(self):
        if self._stops is None:
            self._stops = list(
                StopPoint.objects.filter(
                    stoptime__trip__route__service=self.service,
                    naptan_code__isnull=False,
                    latlong__isnull=False,
                ).distinct()
            )
        return self._stops

    def get_nearest_stop(self, point):
        if not self.stops:
            return None
        return min(self.stops, key=lambda stop: stop.latlong.distance(point))

    @staticmethod
    def get_vehicle_identity(item):
        return item["properties"]["vehicle"]

    @staticmethod
    def get_journey_identity(item):
        return (item["properties"]["direction"],)

    @staticmethod
    def get_item_identity(item):
        return item["geometry"]["coordinates"]

    def get_items(self):
        items = super().get_items()["features"]
        return [item for item in items if item["properties"].get("line") == "Tram"]

    def get_vehicle(self, item):
        code = item["properties"]["vehicle"]

        vehicles = self.vehicles.filter(
            Q(operator_id=self.operator_id) | Q(source=self.source)
        )
        vehicle = vehicles.filter(code__iexact=code).first()
        if vehicle:
            return vehicle, False

        defaults = {
            "source": self.source,
            "operator_id": self.operator_id,
            "code": code,
        }
        if code.isdigit():
            defaults["fleet_code"] = code
        return vehicles.get_or_create(defaults, code=code)

    def get_journey(self, item, vehicle):
        direction = item["properties"]["direction"]
        destination, destination_ref = self.destinations.get(direction, ("", ""))

        journey = VehicleJourney(
            route_name="Tram",
            direction=direction,
            destination=destination,
            service=self.service,
        )

        point = Point(*item["geometry"]["coordinates"])
        nearest_stop = self.get_nearest_stop(point)
        if nearest_stop:
            journey.trip = journey.get_trip(
                datetime=self.source.datetime,
                approximate_datetime=True,
                next_stop=nearest_stop.naptan_code,
                destination_ref=destination_ref,
            )

        return journey

    def create_vehicle_location(self, item):
        return VehicleLocation(
            latlong=Point(*item["geometry"]["coordinates"]),
            heading=item["properties"].get("bearing"),
        )

    def update(self):
        wait = super().update()
        self.guess_trips()
        return wait

    def guess_trips(self, limit=20):
        """Retry trip-matching for recent journeys that are still untripped.

        By the time this runs, there's more than the single position that
        was available when the journey was first created in get_journey(),
        so averaging recent positions gives a steadier fix on the tram's
        progress along the route than any one (possibly noisy) point.
        """
        journeys = VehicleJourney.objects.filter(
            trip__isnull=True,
            service=self.service,
            source=self.source,
        ).order_by("-datetime")[:limit]

        for journey in journeys:
            points = self.get_recent_points(journey)
            if not points:
                continue

            centre = Point(
                sum(p.x for p in points) / len(points),
                sum(p.y for p in points) / len(points),
                srid=4326,
            )
            nearest_stop = self.get_nearest_stop(centre)
            if not nearest_stop:
                continue

            _, destination_ref = self.destinations.get(journey.direction, ("", ""))

            trip = journey.get_trip(
                datetime=journey.datetime,
                approximate_datetime=True,
                next_stop=nearest_stop.naptan_code,
                destination_ref=destination_ref,
            )
            if trip:
                journey.trip = trip
                journey.save(update_fields=["trip"])

    @staticmethod
    def get_recent_points(journey, within=timedelta(hours=1)):
        try:
            locations = redis_client.lrange(journey.get_redis_key(), 0, -1)
        except Exception:
            return []

        points = []
        for raw in locations:
            try:
                decoded = VehicleLocation.decode_appendage(raw)
            except Exception:
                continue
            if abs(decoded["datetime"] - journey.datetime) > within:
                continue
            coordinates = decoded.get("coordinates")
            if coordinates:
                points.append(Point(*coordinates, srid=4326))
        return points
