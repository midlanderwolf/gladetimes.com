import logging

from django.contrib.postgres.aggregates import ArrayAgg
from huey import crontab
from huey.contrib.djhuey import db_periodic_task

from busstops.models import Service, StopPoint
from bustimes.models import StopTime

from .live import get_departures

logger = logging.getLogger(__name__)

# operators with no AVL feed of their own whose vehicles only get a journey
# (and so only get a map position) when a real visitor happens to load one
# of their stops' departure boards. Proactively hitting SIRI-SM at a handful
# of origin stops - one per service/direction, rather than every stop they
# serve - seeds journeys for most of the current fleet instead of relying on
# page views to stumble onto them.
SIRI_SM_SEED_OPERATORS = ("MCGL", "FGLA", "WCMO", "NJMT", "PCVN", "MBLB")


@db_periodic_task(crontab(minute="*/5"))
def seed_siri_sm_journeys():
    # every trip's own first stop (by sequence) - sequence numbering isn't
    # consistent across services (some start at 0, some at 1), so this
    # takes each trip's actual minimum via DISTINCT ON, rather than
    # sampling one trip per service/route (which misses branches and
    # short-workings that start from a different stop)
    stop_ids = set(
        StopTime.objects.filter(
            trip__route__service__operator__noc__in=SIRI_SM_SEED_OPERATORS,
            trip__route__service__current=True,
        )
        .order_by("trip_id", "sequence")
        .distinct("trip_id")
        .values_list("stop_id", flat=True)
    )

    stops = StopPoint.objects.in_bulk(stop_ids)

    for stop in stops.values():
        services = list(
            Service.objects.filter(stops=stop, current=True)
            .annotate(operators=ArrayAgg("operator__name", distinct=True))
            .distinct()
        )
        if not services:
            continue
        try:
            get_departures(stop, services, None)
        except Exception:
            logger.exception("error seeding SIRI-SM journeys at %s", stop.atco_code)
