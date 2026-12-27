from django.core.management.base import BaseCommand
from django.db import transaction
from tqdm import tqdm
from busstops.models import DataSource, StopPoint, Service
from bustimes.models import Route, Trip
from vehicles.models import VehicleJourney

DEFAULT_CHUNK_SIZE = 2000


class Command(BaseCommand):
    help = 'Delete a data source and all associated data, in chunks'

    def add_arguments(self, parser):
        parser.add_argument('source_name', type=str, nargs='?', help='Name of the DataSource to delete')
        parser.add_argument('--id', type=int, help='ID of the DataSource to delete')
        parser.add_argument(
            '--chunk-size', type=int, default=DEFAULT_CHUNK_SIZE,
            help=f'Number of rows to delete per transaction (default: {DEFAULT_CHUNK_SIZE})'
        )

    def handle(self, *args, **options):
        source_name = options['source_name']
        source_id = options['id']
        chunk_size = options['chunk_size']

        if source_id:
            try:
                sources = [DataSource.objects.get(id=source_id)]
            except DataSource.DoesNotExist:
                self.stdout.write(self.style.ERROR(f'DataSource with ID {source_id} not found'))
                return
        elif source_name:
            sources = list(DataSource.objects.filter(name=source_name))
            if not sources:
                self.stdout.write(self.style.ERROR(f'DataSource "{source_name}" not found'))
                return
        else:
            self.stdout.write(self.style.ERROR('Must provide either source_name or --id'))
            return

        for source in sources:
            self._delete_source(source, source_name, chunk_size)

    def _delete_in_chunks(self, queryset, chunk_size, desc):
        total = queryset.count()
        done = 0
        with tqdm(total=total, desc=desc) as bar:
            while True:
                ids = list(queryset.order_by('pk').values_list('pk', flat=True)[:chunk_size])
                if not ids:
                    break
                with transaction.atomic():
                    queryset.model.objects.filter(pk__in=ids).delete()
                done += len(ids)
                bar.update(len(ids))
        return done

    def _update_in_chunks(self, queryset, chunk_size, desc, **update_fields):
        total = queryset.count()
        done = 0
        with tqdm(total=total, desc=desc) as bar:
            while True:
                ids = list(queryset.values_list('pk', flat=True)[:chunk_size])
                if not ids:
                    break
                with transaction.atomic():
                    queryset.model.objects.filter(pk__in=ids).update(**update_fields)
                done += len(ids)
                bar.update(len(ids))
        return done

    def _delete_source(self, source, source_name, chunk_size):
        self.stdout.write(f'Deleting data for source "{source.name}" (ID: {source.id})')

        # nullify destination references to stops from this source before
        # deleting those stops - done up front, in chunks, since it isn't
        # affected by the deletion order below
        self._update_in_chunks(
            Trip.objects.filter(destination__source=source), chunk_size,
            'nullifying Trip destinations', destination=None
        )

        # deleting a Route cascades (at the database level) to its Trips,
        # and deleting a Trip cascades to its StopTimes - so deleting Routes
        # in chunks is enough to clear all of those, without the cost of
        # Python ever touching the Trip/StopTime rows directly
        routes_count = self._delete_in_chunks(
            Route.objects.filter(source=source), chunk_size, 'Routes (+ Trips/StopTimes)'
        )

        # VehicleJourney.service is models.DO_NOTHING (Django won't cascade
        # it), but the DB still enforces the FK, so nullify it up front or
        # deleting Services below fails with a ForeignKeyViolation
        self._update_in_chunks(
            VehicleJourney.objects.filter(service__source=source), chunk_size,
            'nullifying VehicleJourney services', service=None
        )

        # Services may be shared with other sources, so only delete those
        # with this source. Routes for this source were just deleted above,
        # so a Service that still has a surviving Route must belong to some
        # *other* source too (e.g. a buggy multi_operator import once
        # mismatched an Operator and overwrote an existing Service's
        # `source`, while leaving the real owning source's Route pointing
        # at it) - skip deleting those, to avoid cascading the delete into
        # another source's live Route/Trip/StopTime data. Service.source is
        # SET_NULL, so deleting this DataSource at the end still clears
        # their stale `source` reference safely.
        shared_count = Service.objects.filter(
            source=source, route__isnull=False
        ).count()
        if shared_count:
            self.stdout.write(self.style.WARNING(
                f'Skipping {shared_count} Service(s) still referenced by another '
                f"source's Route - likely corrupted by a past Operator mismatch"
            ))
        services_count = self._delete_in_chunks(
            Service.objects.filter(source=source, route__isnull=True),
            chunk_size, 'Services'
        )

        # StopPoints may be shared too, so only delete those with this source
        stops_count = self._delete_in_chunks(
            StopPoint.objects.filter(source=source), chunk_size, 'StopPoints'
        )

        source.delete()
        self.stdout.write(self.style.SUCCESS(
            f'Successfully deleted DataSource "{source.name}" and all associated data '
            f'({routes_count} Routes, {services_count} Services, {stops_count} StopPoints)'
        ))
