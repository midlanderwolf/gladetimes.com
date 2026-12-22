from datetime import timedelta
from unittest.mock import Mock, patch

from django.test import TestCase
from google.transit import gtfs_realtime_pb2

from busstops.models import DataSource, Operator, Region, Service
from bustimes.models import Route, Trip

from ...models import Vehicle, VehicleJourney
from ..commands import import_gtfsr_mvg
from .test_bod_avl import CapturingChannelLayer, patch_redis_client


def make_entity(entity_id, vehicle_id, trip_id, lat, lon):
    entity = gtfs_realtime_pb2.FeedEntity(id=entity_id)
    entity.vehicle.trip.trip_id = trip_id
    entity.vehicle.trip.start_date = "20261221"
    entity.vehicle.trip.start_time = "10:56:00"
    entity.vehicle.trip.route_id = "de:mvg:18|18|T:"
    entity.vehicle.trip.direction_id = 1
    entity.vehicle.position.latitude = lat
    entity.vehicle.position.longitude = lon
    entity.vehicle.position.bearing = 268.21
    entity.vehicle.timestamp = 1797848591
    entity.vehicle.stop_id = "de:09162:67:1:1"
    entity.vehicle.vehicle.id = vehicle_id
    return entity


class MVGTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        Region.objects.create(id="DE", name="Germany")
        Operator.objects.create(noc="2e", name="Stadtwerke München", region_id="DE")
        source = DataSource.objects.create(name="MVG")
        cls.service = Service.objects.create(line_name="18", current=True)
        cls.service.operator.add("2e")
        route = Route.objects.create(
            line_name="18", code="18", service=cls.service, source=source
        )
        cls.trip = Trip.objects.create(
            route=route,
            operator_id="2e",
            start=timedelta(hours=10, minutes=56),
            end=timedelta(hours=11, minutes=30),
            ticket_machine_code="247783562",
        )

    def make_command(self, feed, trip_updates=None):
        command = import_gtfsr_mvg.Command()
        command.do_source()

        trip_updates_feed = gtfs_realtime_pb2.FeedMessage()
        trip_updates_feed.header.gtfs_realtime_version = "2.0"
        if trip_updates:
            trip_updates_feed.entity.extend(trip_updates)

        def fake_get(url, timeout=None):
            if url == command.trip_updates_url:
                content = trip_updates_feed.SerializeToString()
            else:
                content = feed.SerializeToString()
            return Mock(status_code=200, content=content, headers={})

        patch.object(command.session, "get", side_effect=fake_get).start()
        self.addCleanup(patch.stopall)

        return command

    def test_vehicle_id_churn_does_not_create_duplicate_journeys_or_vehicles(self):
        feed = gtfs_realtime_pb2.FeedMessage()
        feed.header.gtfs_realtime_version = "2.0"
        feed.header.timestamp = 1797848591
        feed.entity.append(
            make_entity("mvg_v_2238593", "mvg-2238593", "247783562", 48.139, 11.55)
        )
        command = self.make_command(feed)

        channel_layer = CapturingChannelLayer()
        with (
            patch_redis_client() as redis_client,
            patch(
                "vehicles.management.commands.import_gtfsr_mvg.get_channel_layer",
                return_value=channel_layer,
            ),
        ):
            command.update()

            self.assertEqual(Vehicle.objects.count(), 0)
            journeys = list(VehicleJourney.objects.all())
            self.assertEqual(len(journeys), 1)
            journey = journeys[0]
            self.assertIsNone(journey.vehicle_id)
            self.assertEqual(journey.trip_id, self.trip.id)
            self.assertEqual(journey.service_id, self.service.id)

            redis_key = f"vehicle{-journey.id}"
            self.assertIsNotNone(redis_client.get(redis_key))

            # same trip, but the feed now reports a *different* vehicle.vehicle.id -
            # this is the bug being guarded against: it must update the same
            # journey, not create a second Vehicle/VehicleJourney
            feed.entity[0].vehicle.vehicle.id = "mvg-9999999"
            feed.entity[0].vehicle.position.latitude = 48.14
            feed.entity[0].vehicle.timestamp = 1797848650
            command.update()

            self.assertEqual(Vehicle.objects.count(), 0)
            self.assertEqual(VehicleJourney.objects.count(), 1)

        self.assertEqual(len(channel_layer.sent), 2)

    def test_a_genuinely_different_trip_creates_a_second_journey(self):
        Trip.objects.create(
            route=self.trip.route,
            operator_id="2e",
            start=timedelta(hours=11, minutes=6),
            end=timedelta(hours=11, minutes=40),
            ticket_machine_code="247781011",
        )

        feed = gtfs_realtime_pb2.FeedMessage()
        feed.header.gtfs_realtime_version = "2.0"
        feed.header.timestamp = 1797848591
        feed.entity.append(
            make_entity("mvg_v_1", "mvg-1", "247783562", 48.139, 11.55)
        )
        feed.entity.append(
            make_entity("mvg_v_2", "mvg-2", "247781011", 48.142, 11.60)
        )
        command = self.make_command(feed)

        with (
            patch_redis_client(),
            patch(
                "vehicles.management.commands.import_gtfsr_mvg.get_channel_layer",
                return_value=None,
            ),
        ):
            command.update()

        self.assertEqual(Vehicle.objects.count(), 0)
        self.assertEqual(VehicleJourney.objects.count(), 2)
        self.assertEqual(
            set(VehicleJourney.objects.values_list("code", flat=True)),
            {"247783562", "247781011"},
        )
