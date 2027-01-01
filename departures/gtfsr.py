import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests
from django.conf import settings
from django.core.cache import cache
from google.protobuf import json_format
from google.transit import gtfs_realtime_pb2

from bustimes.formatting import format_timedelta
from bustimes.gtfs_feeds import FEEDS
from vehicles.utils import redis_client

logger = logging.getLogger(__name__)


def _get_feed(lock_key, url, headers=None):
    # a Redis lock, rather than a periodic background process, since these
    # feeds are only used for departures board predictions (no vehicle
    # positions to track), so it's not worth running one continuously - the
    # lock just stops concurrent requests all fetching it at once
    if not redis_client.set(lock_key, 1, ex=60, nx=True):
        return
    try:
        response = requests.get(
            url, headers={"User-Agent": "bustimes.org"} | (headers or {}), timeout=10
        )
        response.raise_for_status()
    except requests.RequestException:
        logger.exception(f"error fetching GTFS-R feed {url}")
        return
    feed = gtfs_realtime_pb2.FeedMessage()
    feed.ParseFromString(response.content)
    return feed


def get_trip_updates(feed_name) -> dict | None:
    feed = None
    if feed_name == "ntaie" and settings.NTA_API_KEY:
        feed = _get_feed(
            "ntaie_lock",
            "https://api.nationaltransport.ie/gtfsr/v2/TripUpdates",
            {"x-api-key": settings.NTA_API_KEY},
        )
    elif feed_name == "vbb":
        feed = _get_feed("vbb_lock", "https://production.gtfsrt.vbb.de/data")
    elif feed_name == "nantes-fr":
        feed = _get_feed("nantes_fr_lock", FEEDS["nantes-fr"].trip_updates_url)
    elif feed_name == "mta-subway":
        feed = _get_feed("mta_subway_lock", FEEDS["mta-subway"].trip_updates_url)
    elif feed_name == "delijn":
        feed = _get_feed("delijn_lock", FEEDS["delijn"].trip_updates_url)
    elif feed_name == "nmbssncb":
        feed = _get_feed("nmbssncb_lock", FEEDS["nmbssncb"].trip_updates_url)
    elif feed_name == "stibmivb":
        feed = _get_feed("stibmivb_lock", FEEDS["stibmivb"].trip_updates_url)
    elif feed_name == "polishtrains":
        feed = _get_feed("polishtrains_lock", FEEDS["polishtrains"].trip_updates_url)
    # elif feed_name == "germany":
    #     feed = _get_feed("germany_lock", FEEDS["germany"].trip_updates_url)
    elif feed_name == "starmetro":
        feed = _get_feed("starmetro_lock", FEEDS["starmetro"].trip_updates_url)

    if feed:
        feed = json_format.MessageToDict(feed)
        if "entity" in feed:
            trip_updates = {
                entity["tripUpdate"]["trip"]["tripId"]: entity["tripUpdate"]
                for entity in feed["entity"]
                # MTA subway's feed also has vehicle-only entities with no
                # tripUpdate at all alongside the trip_update ones
                if "tripUpdate" in entity and "tripId" in entity["tripUpdate"]["trip"]
            }
            cache.set(
                f"{feed_name}_trip_updates", trip_updates, 300
            )  # cache for 5 minutes
            return trip_updates
    return cache.get(f"{feed_name}_trip_updates")


FEED_NAMES = {
    "Realtime Transport Operators": "ntaie",
    "FlixBus": "flixbus",
    "MVG": "mvg",
} | {feed.source_name: name for name, feed in FEEDS.items() if feed.trip_updates_url}


def maybe_get_and_apply_trip_update(trip, stops: list):
    if not (trip.route and (feed_name := FEED_NAMES.get(trip.route.source.name))):
        return False  # source not supported

    if trip_update := get_trip_update(trip, feed_name):
        apply_trip_update(stops, trip_update, trip.route.timezone)
        return True


def get_trip_update(trip, feed_name: str) -> dict:
    if (
        (trip_id := trip.ticket_machine_code)
        and (trip_updates := get_trip_updates(feed_name))
        and trip_id in trip_updates
    ):
        return trip_updates[trip_id]


def get_expected_time(scheduled_time, stop_time_update, key, tzinfo=None):
    if key in stop_time_update:
        update = stop_time_update[key]
        if scheduled_time and "delay" in update:
            expected_time = scheduled_time + timedelta(seconds=update["delay"])
        elif "time" in update:
            return datetime.fromtimestamp(
                int(update["time"]), tz=tzinfo or ZoneInfo("Europe/Dublin")
            )
        else:
            return
        return format_timedelta(expected_time)


def apply_trip_update(stops, trip_update: dict, tzinfo=None) -> None:
    if "stopTimeUpdate" not in trip_update:
        return

    stops_by_sequence = {}
    for stop in stops:
        assert stop.sequence not in stops_by_sequence
        stops_by_sequence[stop.sequence] = stop
        stop.update = None

    for stop_time_update in trip_update["stopTimeUpdate"]:
        sequence = stop_time_update["stopSequence"]
        if stop_time := stops_by_sequence.get(sequence):
            stop_time.update = stop_time_update
            if stop_time_update.get("scheduleRelationship") == "SKIPPED":
                stop_time.call_condition = "notStopping"

    stop_time_update = None
    for stop_time in stops:
        if stop_time.update:
            stop_time_update = stop_time.update

        if stop_time_update:
            stop_time.update = stop_time_update
            if stop_time_update.get("scheduleRelationship") == "SKIPPED":
                continue
            stop_time.expected_arrival_time = get_expected_time(
                stop_time.arrival, stop_time_update, "arrival", tzinfo
            )
            stop_time.expected_departure_time = get_expected_time(
                stop_time.departure, stop_time_update, "departure", tzinfo
            )


def update_departure(departure: dict, trip_update: dict) -> None:
    if trip_update["trip"].get("scheduleRelationship") == "CANCELED":
        departure["cancelled"] = True
        return
    stop_time_update = None
    for update in trip_update.get("stopTimeUpdate", ()):
        if update["stopSequence"] > departure["stop_time"].sequence:
            break
        stop_time_update = update
    if stop_time_update:
        if stop_time_update.get("scheduleRelationship") == "SKIPPED":
            departure["cancelled"] = True
        elif update := stop_time_update.get("departure") or stop_time_update.get(
            "arrival"
        ):
            if (
                stop_time_update["stopSequence"] == departure["stop_time"].sequence
                and "time" in update
            ):
                departure["live"] = datetime.fromtimestamp(
                    int(update["time"]), tz=departure["time"].tzinfo
                )

            elif "delay" in update:
                departure["live"] = departure["time"] + timedelta(
                    seconds=update["delay"]
                )

    if (
        "vehicle" not in departure
        and "vehicle" in trip_update
        and "licensePlate" in trip_update["vehicle"]
    ):
        departure["vehicle"] = trip_update["vehicle"]["licensePlate"]


def update_stop_departures(departures: list, trip_updates: dict) -> None:
    for departure in departures:
        trip_id = departure["stop_time"].trip.ticket_machine_code
        if trip_update := trip_updates.get(trip_id):
            update_departure(departure, trip_update)
