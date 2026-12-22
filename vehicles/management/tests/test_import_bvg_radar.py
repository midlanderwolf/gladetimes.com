from datetime import date, timedelta
from unittest.mock import Mock, patch

import time_machine
from django.test import TestCase

from busstops.models import DataSource, Operator, Region, Service, StopPoint
from bustimes.models import Calendar, Route, Trip

from ...models import Vehicle, VehicleJourney
from ..commands import import_bvg_radar
from .test_bod_avl import CapturingChannelLayer, patch_redis_client


def make_movement(trip_id, line_name, lat, lon, operator_id="berliner-verkehrsbetriebe"):
    return {
        "tripId": trip_id,
        "direction": "Somewhere",
        "line": {"name": line_name, "operator": {"id": operator_id}},
        "location": {"latitude": lat, "longitude": lon},
        "nextStopovers": [],
    }


class FindTripTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        Region.objects.create(id="DE", name="Germany")
        Operator.objects.create(noc="6w", name="Berliner Verkehrsbetriebe", region_id="DE")
        source = DataSource.objects.create(name="VBB")
        cls.service = Service.objects.create(line_name="200", current=True)
        cls.service.operator.add("6w")
        route = Route.objects.create(
            line_name="200", code="200", service=cls.service, source=source
        )
        StopPoint.objects.create(
            atco_code="vbb-de:11000:900003201:2:53",
            common_name="Somewhere",
            active=True,
        )
        calendar = Calendar.objects.create(
            mon=True,
            tue=True,
            wed=True,
            thu=True,
            fri=True,
            sat=True,
            sun=True,
            start_date="2020-01-01",
        )
        cls.trip_a = Trip.objects.create(
            route=route,
            operator_id="6w",
            calendar=calendar,
            start=timedelta(hours=10),
            end=timedelta(hours=10, minutes=30),
        )
        cls.trip_b = Trip.objects.create(
            route=route,
            operator_id="6w",
            calendar=calendar,
            start=timedelta(hours=10, minutes=30),
            end=timedelta(hours=11),
        )
        from bustimes.models import StopTime

        StopTime.objects.create(
            trip=cls.trip_a,
            stop_id="vbb-de:11000:900003201:2:53",
            sequence=1,
            departure=timedelta(hours=10, minutes=5),
        )
        StopTime.objects.create(
            trip=cls.trip_b,
            stop_id="vbb-de:11000:900003201:2:53",
            sequence=1,
            departure=timedelta(hours=10, minutes=35),
        )

    def test_finds_closest_scheduled_trip(self):
        command = import_bvg_radar.Command()
        command.do_source()

        import zoneinfo
        from datetime import datetime

        when = date(2026, 12, 21)
        planned = datetime(2026, 12, 21, 10, 36, tzinfo=zoneinfo.ZoneInfo("Europe/Berlin"))
        trip = command.find_trip("200", when, [("de:11000:900003201", planned)])
        self.assertEqual(trip, self.trip_b)

        planned_earlier = datetime(
            2026, 12, 21, 10, 6, tzinfo=zoneinfo.ZoneInfo("Europe/Berlin")
        )
        trip = command.find_trip("200", when, [("de:11000:900003201", planned_earlier)])
        self.assertEqual(trip, self.trip_a)

    def test_no_match_returns_none(self):
        command = import_bvg_radar.Command()
        command.do_source()
        self.assertIsNone(command.find_trip("999", date(2026, 12, 21), []))


class RadarTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        Region.objects.create(id="DE", name="Germany")
        Operator.objects.create(noc="6w", name="Berliner Verkehrsbetriebe", region_id="DE")
        DataSource.objects.create(name="VBB")

    def make_command(self, movements):
        command = import_bvg_radar.Command()
        command.do_source()
        response = Mock(
            status_code=200,
            json=lambda: {"realtimeDataUpdatedAt": 1797848591, "movements": movements},
        )
        response.raise_for_status = lambda: None
        patch.object(command.session, "get", return_value=response).start()
        self.addCleanup(patch.stopall)
        return command

    @time_machine.travel("2026-12-21 10:00:00+01:00", tick=False)
    def test_only_bvg_movements_are_tracked(self):
        movements = [
            make_movement("1|1|0|86|21122026", "327", 52.5, 13.4),
            make_movement(
                "1|2|0|86|21122026",
                "RE8",
                52.5,
                13.4,
                operator_id="db-regio-ag",
            ),
        ]
        command = self.make_command(movements)

        channel_layer = CapturingChannelLayer()
        with (
            patch_redis_client(),
            patch(
                "vehicles.management.commands.import_bvg_radar.get_channel_layer",
                return_value=channel_layer,
            ),
        ):
            command.update()

        self.assertEqual(Vehicle.objects.count(), 0)
        journeys = list(VehicleJourney.objects.all())
        self.assertEqual(len(journeys), 1)
        self.assertEqual(journeys[0].code, "1|1|0|86|21122026")
        self.assertIsNone(journeys[0].vehicle_id)

    @time_machine.travel("2026-12-21 10:00:00+01:00", tick=False)
    def test_same_trip_id_reuses_the_same_journey(self):
        movements = [make_movement("1|1|0|86|21122026", "327", 52.5, 13.4)]
        command = self.make_command(movements)

        with (
            patch_redis_client(),
            patch(
                "vehicles.management.commands.import_bvg_radar.get_channel_layer",
                return_value=None,
            ),
        ):
            command.update()
            self.assertEqual(VehicleJourney.objects.count(), 1)

            # same journey, vehicle has moved on - must not create a second one
            movements[0]["location"] = {"latitude": 52.51, "longitude": 13.41}
            command.update()

            self.assertEqual(Vehicle.objects.count(), 0)
            self.assertEqual(VehicleJourney.objects.count(), 1)
