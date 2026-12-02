from django.contrib.gis.geos import Point
from django.db.models import Q

from ...models import VehicleLocation
from ..import_live_vehicles import ImportLiveVehiclesCommand


class Command(ImportLiveVehiclesCommand):
    """Positions only, for West Coast Motors.

    Trip/journey/destination info already comes from SIRI-SM (the SPT
    SIRISource) - this feed has none of that, just vehicle positions - so
    get_journey() just reuses whatever journey SIRI-SM already created for
    the vehicle, rather than guessing a new one. A vehicle with no current
    SIRI-SM journey simply gets no location update.

    Unlike McGill's, West Coast Motors identifies vehicles by registration
    (both here and in the SIRI-SM feed), so there's no depot-letter prefix
    to strip.
    """

    source_name = vehicle_code_scheme = "WCM live map"
    url = "https://westcoastmotors.arcticapi.com/network/vehicles"
    operator_id = "WCMO"

    def get_items(self):
        return super().get_items()["features"]

    @staticmethod
    def get_vehicle_identity(item):
        return item["properties"]["vehicle"]

    @staticmethod
    def get_journey_identity(item):
        return (item["properties"].get("line"), item["properties"].get("direction"))

    @staticmethod
    def get_item_identity(item):
        return item["geometry"]["coordinates"]

    def get_vehicle(self, item):
        # only ever match an existing vehicle - see import_mcgills_locations
        code = self.get_vehicle_identity(item)

        vehicles = self.vehicles.filter(
            Q(operator_id=self.operator_id) | Q(source=self.source)
        )
        vehicle = vehicles.filter(
            Q(code__iexact=code) | Q(reg__iexact=code)
        ).first()
        return vehicle, False

    def get_journey(self, item, vehicle):
        return vehicle.latest_journey

    def create_vehicle_location(self, item):
        return VehicleLocation(
            latlong=Point(*item["geometry"]["coordinates"]),
            heading=item["properties"].get("bearing"),
        )
