"""One-off fix-up for a GTFS feed that used to group routes into Services
by (operator, route_short_name) and has since switched to route_group_regex
(grouping by route_id instead) - see GTFSFeed.route_group_regex.

Switching route_group_regex only changes how *future* imports group routes.
Existing Services that were already merged (multiple distinct route_ids
sharing one Service because they had the same route_short_name) stay merged
until something repoints their Routes. This command does that repointing:
for each existing Service with more than one distinct Route.code, it leaves
one group of same-code Routes on the original Service, and creates a new
Service (cloned from the original, same operator(s)) for every other
distinct code, repointing those Routes to it.

Fields like description/geometry/colour on the new Services are just
cloned from the original for now - the next normal GTFS import for this
source (now that route_group_regex is in effect) will correct them to be
specific to each route, since Trips point at Routes rather than Services,
nothing about trips/stop times/vehicle tracking is touched here.
"""

from collections import defaultdict

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from busstops.models import DataSource, Service
from bustimes.models import Route


class Command(BaseCommand):
    help = (
        "Split Services that were wrongly merged by route_short_name, "
        "into one Service per route_id"
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "source_name",
            type=str,
            help="Name of the DataSource to fix up (e.g. 'GTFS.de')",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report what would change, without saving anything",
        )

    def handle(self, *args, **options):
        source_name = options["source_name"]
        dry_run = options["dry_run"]

        try:
            source = DataSource.objects.get(name=source_name)
        except DataSource.DoesNotExist:
            raise CommandError(f'DataSource "{source_name}" not found')

        routes = Route.objects.filter(
            source=source, service__isnull=False
        ).select_related("service")

        routes_by_service = defaultdict(list)
        for route in routes:
            routes_by_service[route.service_id].append(route)

        services_split = 0
        services_created = 0

        with transaction.atomic():
            for service_routes in routes_by_service.values():
                routes_by_code = defaultdict(list)
                for route in service_routes:
                    routes_by_code[route.code].append(route)

                if len(routes_by_code) <= 1:
                    continue  # this Service was never merged - nothing to do

                service = service_routes[0].service
                operators = list(service.operator.all())
                services_split += 1

                # leave the first code's route(s) on the original Service;
                # give every other code its own new Service
                codes = sorted(routes_by_code)
                for code in codes[1:]:
                    self.stdout.write(
                        f"splitting {service} ({service.pk}): "
                        f"route {code!r} -> new Service"
                    )
                    if dry_run:
                        continue

                    new_service = Service.objects.create(
                        service_code=service.service_code,
                        line_name=service.line_name,
                        line_brand=service.line_brand,
                        description=service.description,
                        mode=service.mode,
                        region=service.region,
                        current=service.current,
                        timetable_wrong=service.timetable_wrong,
                        geometry=service.geometry,
                        source=service.source,
                        tracking=service.tracking,
                        create_route_links=service.create_route_links,
                        public_use=service.public_use,
                        colour=service.colour,
                        trip_chaining=service.trip_chaining,
                    )
                    new_service.operator.set(operators)
                    services_created += 1

                    Route.objects.filter(
                        id__in=[route.id for route in routes_by_code[code]]
                    ).update(service=new_service)

        if dry_run:
            self.stdout.write(self.style.WARNING(
                f"dry run: would split {services_split} Service(s) into "
                f"{services_split + services_created} Service(s)"
            ))
        else:
            self.stdout.write(self.style.SUCCESS(
                f"split {services_split} Service(s), creating "
                f"{services_created} new Service(s). "
                f"Re-run the normal import for {source_name!r} to refresh each "
                f"Service's description/geometry/colour individually."
            ))
