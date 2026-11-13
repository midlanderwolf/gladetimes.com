import datetime

from django.test import TestCase
from django.utils import timezone

from busstops.models import DataSource, Service, StopPoint, StopUsage
from bustimes.models import Calendar, Route, StopTime, Trip
from departures.sources import TimetableDepartures
from disruptions.models import AffectedJourney, Situation


class ScheduledDeparturesTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        source = DataSource.objects.create(name="Henderson's Relish")

        StopPoint.objects.bulk_create(
            [
                StopPoint(atco_code="230ABCDE", active=True),
            ]
        )

        service = Service.objects.create(service_code="7", line_name="7")

        route = Route.objects.create(service=service, source=source, code="7")

        calendar = Calendar.objects.create(
            mon=True,
            tue=True,
            wed=True,
            thu=True,
            fri=True,
            sat=True,
            sun=True,
            start_date="2022-05-04",
        )

        cls.trip = Trip.objects.create(
            route=route,
            start="24:10:00",
            end="24:10:00",
            calendar=calendar,
        )
        StopTime.objects.bulk_create(
            [
                StopTime(
                    trip=cls.trip, sequence=i, stop_id="230ABCDE", departure="24:10:00"
                )
                for i in range(12)
            ]
        )

        StopUsage.objects.create(service=service, stop_id="230ABCDE", order=0)

    def test_departures(self):
        with self.assertNumQueries(10):
            response = self.client.get(
                "/stops/230ABCDE/departures?date=2022-05-04&time=01:00"
            )
        self.assertContains(response, "00:10", 12)

    def test_alert_cancelled_whole_journey(self):
        """A GTFS-R alert's AffectedJourney (no per-stop Call rows, unlike a
        manually-created disruption) should still mark every stop_time of
        that trip as cancelled on the departures board."""
        situation = Situation.objects.create(
            source=self.trip.route.source,
            summary="Cancellation 00:10",
        )
        AffectedJourney.objects.create(
            situation=situation,
            trip=self.trip,
            date=datetime.date(2022, 5, 4),
            condition="modified service",  # feed's effect code doesn't say "cancel"
        )

        stop = StopPoint.objects.get(atco_code="230ABCDE")
        departures = TimetableDepartures(
            stop,
            [self.trip.route.service],
            timezone.make_aware(datetime.datetime(2022, 5, 4, 1, 0)),
            Route.objects.filter(pk=self.trip.route_id),
        ).get_departures()

        matching = [d for d in departures if d["stop_time"].trip_id == self.trip.id]
        self.assertTrue(matching)
        for departure in matching:
            self.assertTrue(departure["cancelled"])
            self.assertEqual(departure["disruption_reason"], "Cancellation 00:10")
