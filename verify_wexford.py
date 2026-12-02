import json
from vehicles.management.commands.import_wexfordbus import Command
from vehicles.models import VehicleJourney

cmd = Command()
cmd.do_source()
print("source:", cmd.source, "| operator:", cmd.operator)

items = cmd.get_items()
print(f"\n{len(items)} live item(s) from the tracker")

(
    changed_items,
    changed_journey_items,
    changed_item_identities,
    changed_journey_identities,
    total_items,
) = cmd.get_changed_items(items)

print(f"changed_items={len(changed_items)} changed_journey_items={len(changed_journey_items)} total={total_items}")

cmd.handle_items(changed_items, changed_item_identities)
cmd.handle_items(changed_journey_items, changed_journey_identities)

print(f"\n{len(cmd.journeys)} journey(s) cached in-process")
for key, journey in cmd.journeys.items():
    print(key, "-> id=", journey.id, "service=", journey.service, "trip=", journey.trip_id, "route_name=", journey.route_name)

print("\n--- VehicleJourney rows actually in the DB for this source ---")
for j in VehicleJourney.objects.filter(source=cmd.source).select_related("service"):
    print(j.id, j.code, j.datetime, j.route_name, "| service:", j.service, "| trip_id:", j.trip_id, "| vehicle:", j.vehicle_id)
