from django.core.management.base import BaseCommand

from vehicles.models import Vehicle, VehicleCode


class Command(BaseCommand):
    help = (
        "Delete stray Scottish Citylink (SCLK) Vehicle/VehicleCode/VehicleJourney "
        "records created from SPT's SIRI-SM feed, before log_vehicle_journey and "
        "SiriSmDepartures were updated to ignore SCLK (Citylink has its own "
        "dedicated tracker via import_citylink.py)."
    )

    @staticmethod
    def add_arguments(parser):
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **options):
        dry_run = options["dry_run"]

        vehicles = Vehicle.objects.filter(
            operator__noc="SCLK", source__name="SPT"
        )
        codes = VehicleCode.objects.filter(
            scheme="SPT", code__startswith="SCLK:"
        ).exclude(vehicle__in=vehicles)

        vehicle_count = vehicles.count()
        code_count = codes.count()

        if dry_run:
            self.stdout.write(
                f"Would delete {vehicle_count} vehicles (operator=SCLK, source=SPT) "
                f"and {code_count} orphaned SPT vehicle codes"
            )
            for v in vehicles:
                self.stdout.write(f"  vehicle {v.id} {v.code!r}")
            for c in codes:
                self.stdout.write(f"  code {c.id} {c.code!r} -> vehicle {c.vehicle_id}")
            return

        # VehicleCode.vehicle and VehicleJourney.vehicle are both DB_CASCADE,
        # so deleting the Vehicle cascades to its codes and journeys
        deleted_vehicles, _ = vehicles.delete()
        deleted_codes, _ = codes.delete()

        self.stdout.write(
            f"Deleted {deleted_vehicles} vehicle-related rows "
            f"and {deleted_codes} orphaned SPT vehicle codes"
        )
