import logging
from datetime import datetime

from django.db import transaction
from django.utils import timezone

from busstops.models import DataSource
from bustimes.gtfs_feeds import FEEDS
from bustimes.models import Trip
from departures.gtfsr import get_trip_updates

from .models import AffectedJourney, Call, Situation, delete_old_situations

logger = logging.getLogger(__name__)


def get_date(trip, trip_update):
    if start_date := trip_update["trip"].get("startDate"):
        return datetime.strptime(start_date, "%Y%m%d").date()
    return timezone.localdate()


def handle_cancellation(trip, trip_update, source, current_situations):
    date = get_date(trip, trip_update)
    situation_number = f"{trip.ticket_machine_code}:{date}"

    situation = current_situations.get(situation_number)
    if not situation:
        situation = Situation(source=source, situation_number=situation_number)

    situation.summary = f"{trip} cancelled"[:255]
    situation.current = True
    situation.modified_at = timezone.now()
    situation.save()

    journey, created = AffectedJourney.objects.update_or_create(
        situation=situation,
        defaults={"trip": trip, "date": date, "condition": "notStopping"},
    )
    if not created:
        journey.call_set.all().delete()

    stop_times = trip.stoptime_set.all()
    Call.objects.bulk_create(
        Call(journey=journey, stop_time=stop_time, condition="notStopping", order=i)
        for i, stop_time in enumerate(stop_times)
    )

    return situation.id


def import_cancellations(feed_name: str):
    feed = FEEDS[feed_name]

    trip_updates = get_trip_updates(feed_name)
    if not trip_updates:
        return

    cancelled = {
        trip_id: trip_update
        for trip_id, trip_update in trip_updates.items()
        if trip_update.get("trip", {}).get("scheduleRelationship") == "CANCELED"
    }

    # a separate DataSource from the one the route/trip data itself belongs
    # to (feed.source_name), so delete_old_situations below only ever
    # touches cancellations we created, not e.g. gtfsr_alerts' situations
    source = DataSource.objects.get_or_create(name=f"{feed.source_name} cancellations")[
        0
    ]

    current_situations = {
        situation.situation_number: situation
        for situation in source.situation_set.filter(current=True)
    }

    trips = Trip.objects.filter(
        route__source__name=feed.source_name,
        ticket_machine_code__in=cancelled.keys(),
    ).prefetch_related("stoptime_set")

    situations = []
    with transaction.atomic():
        for trip in trips:
            situations.append(
                handle_cancellation(
                    trip,
                    cancelled[trip.ticket_machine_code],
                    source,
                    current_situations,
                )
            )

        delete_old_situations(source, situations, empty_feed_ok=True)


def gtfsr_cancellations():
    for feed_name, feed in FEEDS.items():
        if feed.trip_updates_url:
            try:
                import_cancellations(feed_name)
            except Exception:
                logger.exception(f"{feed_name} cancellations")
