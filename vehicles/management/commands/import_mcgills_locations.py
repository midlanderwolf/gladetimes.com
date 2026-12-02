import re

from django.contrib.gis.geos import Point
from django.db.models import Q

from ...models import VehicleLocation
from ..import_live_vehicles import ImportLiveVehiclesCommand


class Command(ImportLiveVehiclesCommand):
    """Positions only, for McGill's.

    Trip/journey/destination info already comes from SIRI-SM (the SPT
    SIRISource) - this feed has none of that, just vehicle positions - so
    get_journey() just reuses whatever journey SIRI-SM already created for
    the vehicle, rather than guessing a new one. A vehicle with no current
    SIRI-SM journey simply gets no location update.
    """

    source_name = vehicle_code_scheme = "McGills live map"
    url = "https://mcgills.arcticapi.com/network/vehicles"
    operator_id = "MCGL"

    def get_items(self):
        return super().get_items()["features"]

    @staticmethod
    def get_vehicle_identity(item):
        return re.sub(r"^[A-Za-z]_(?=\d+$)", "", item["properties"]["vehicle"])

    @staticmethod
    def get_journey_identity(item):
        return (item["properties"].get("line"), item["properties"].get("direction"))

    @staticmethod
    def get_item_identity(item):
        return item["geometry"]["coordinates"]

    def get_vehicle(self, item):
        # only ever match an existing vehicle - one with no SIRI-SM journey
        # can never get a location from this command anyway, so there's no
        # point creating one (and it would just end up a duplicate of
        # whatever depot-prefixed code the vehicle already has, e.g.
        # "mcgl-j-5065" for fleet number 5065)
        code = self.get_vehicle_identity(item)

        vehicles = self.vehicles.filter(
            Q(operator_id=self.operator_id) | Q(source=self.source)
        )
        vehicle = vehicles.filter(
            Q(code__iexact=code)
            | Q(code__iendswith=f"-{code}")
            | Q(code__istartswith=f"{code}_-_")
        ).first()
        return vehicle, False

    def get_journey(self, item, vehicle):
        return vehicle.latest_journey

    def create_vehicle_location(self, item):
        return VehicleLocation(
            latlong=Point(*item["geometry"]["coordinates"]),
            heading=item["properties"].get("bearing"),
        )
