from django.contrib.gis.geos import Point
from django.db.models import Q

from busstops.models import Service, Operator, StopPoint
from bustimes.models import Route

from ...models import VehicleJourney, VehicleLocation
from ..import_live_vehicles import ImportLiveVehiclesCommand
from .import_bod_avl import get_line_name_query
from .guess_trips import Command as GuessTripsCommand


class Command(ImportLiveVehiclesCommand):
    def add_arguments(self, parser):
        super().add_arguments(parser)
        parser.add_argument("source_name", type=str)
        parser.add_argument("--line", type=str)

    def handle(self, source_name, **options):
        self.source_name = self.vehicle_code_scheme = source_name
        self.line_filter = options.get("line")
        super().handle(**options)

    @staticmethod
    def get_vehicle_identity(item):
        return item["properties"]["vehicle"]

    @staticmethod
    def get_journey_identity(item):
        return (
            item["properties"]["line"],
            item["properties"]["direction"],
            item["properties"].get("destination", ""),
        )

    @staticmethod
    def get_item_identity(item):
        return item["geometry"]["coordinates"]

    def get_items(self):
        items = super().get_items()["features"]
        if self.line_filter:
            items = [
                item
                for item in items
                if item["properties"].get("line") == self.line_filter
            ]
        return items

    def get_operators(self, item):
        q = Q(operatorcode__source=self.source)
        try:
            q |= Q(noc=item["_embedded"]["transmodel:line"]["href"].split("/")[3])
        except KeyError:
            pass
        return Operator.objects.filter(q)

    def get_vehicle(self, item):
        code = item["properties"]["vehicle"]

        # remove "{tenant}_" prefix if present
        if "tenant" in self.source.url and "_" in code:
            parts = code.split("_", 1)
            if parts[0].islower():
                code = parts[1]

        operators = self.get_operators(item)
        defaults = {"source": self.source, "operator": operators[0], "code": code}

        try:
            defaults["reg"] = item["properties"]["meta"]["number_plate"]
        except KeyError:
            pass

        if len(code) > 4 and code[0].isalpha() and code[1] == "_":  # McGill
            defaults["fleet_code"] = code.replace("_", " ")
        elif code.isdigit():
            defaults["fleet_code"] = code

        vehicles = self.vehicles.filter(
            Q(operator__in=operators) | Q(source=self.source)
        )
        vehicle = vehicles.filter(code__iexact=code).first()

        if not vehicle and "reg" in defaults:
            vehicle = vehicles.filter(reg__iexact=defaults["reg"]).first()
            if vehicle:
                vehicle.code = code
                vehicle.save(update_fields=["code"])

        if vehicle:
            return vehicle, False

        return vehicles.get_or_create(defaults, code=code)

    def get_journey(self, item, vehicle):
        point = Point(item["geometry"]["coordinates"])
        direction = item["properties"]["direction"]
        journey = VehicleJourney(
            route_name=item["properties"]["line"],
            direction=direction,
            destination=item["properties"].get("destination", ""),
        )

        services = Service.objects.filter(
            get_line_name_query(journey.route_name),
            current=True,
            operator__in=self.get_operators(item),
        )

        try:
            journey.service = self.get_service(services, point)
        except Service.DoesNotExist:
            pass

        if journey.service:
            route = Route.objects.filter(service=journey.service).first()
            if route:
                if direction == "outbound":
                    journey.destination = "Starr Gate"
                else:
                    journey.destination = "Fleetwood Ferry"

        return journey

    def create_vehicle_location(self, item):
        return VehicleLocation(
            latlong=Point(item["geometry"]["coordinates"]),
            heading=item["properties"].get("bearing"),
        )

    def update(self):
        wait = super().update()
        self.guess_trips()
        return wait

    def guess_trips(self):
        if self.source_name == "BLAC:Tram":
            self.guess_blac_tram_trips()
        else:
            guess_command = GuessTripsCommand()
            guess_command.handle(source=self.source_name, limit=500)

    def guess_blac_tram_trips(self, limit=500):
        """Blackpool trams run a single linear corridor between Starr Gate
        and Fleetwood Ferry, so the generic guesser (which picks a
        destination by fuzzy name search, and the nearest stop out of
        every stop in the database) is both unnecessary and unreliable
        here. get_journey() above already pins journey.destination to the
        correct terminus by direction, so that can be looked up exactly;
        and restricting candidate stops to ones actually on the tram route
        means "nearest stop" reflects progress along the line, rather than
        some unrelated bus stop that happens to be physically closer.
        """
        guess_command = GuessTripsCommand()

        journeys = VehicleJourney.objects.filter(
            trip__isnull=True,
            service__isnull=False,
            source__name=self.source_name,
        ).order_by("-datetime")[:limit]

        tram_stops = None
        destination_refs = {}

        for journey in journeys:
            if tram_stops is None:
                tram_stops = list(
                    StopPoint.objects.filter(
                        stoptime__trip__route__service=journey.service,
                        naptan_code__isnull=False,
                        latlong__isnull=False,
                    ).distinct()
                )
                if not tram_stops:
                    return

            location_data = guess_command.get_journey_locations(journey)
            points = [
                Point(*loc["coordinates"], srid=4326)
                for loc in location_data
                if loc.get("coordinates")
            ]
            if not points:
                continue

            centre = Point(
                sum(p.x for p in points) / len(points),
                sum(p.y for p in points) / len(points),
                srid=4326,
            )
            nearest_stop = min(
                tram_stops, key=lambda stop: stop.latlong.distance(centre)
            )

            if journey.destination not in destination_refs:
                terminus = StopPoint.objects.filter(
                    common_name=journey.destination
                ).first()
                destination_refs[journey.destination] = (
                    terminus.atco_code if terminus else ""
                )

            trip = journey.get_trip(
                datetime=journey.datetime,
                approximate_datetime=True,
                next_stop=nearest_stop.naptan_code,
                destination_ref=destination_refs[journey.destination],
            )
            if trip:
                journey.trip = trip
                journey.save(update_fields=["trip"])
