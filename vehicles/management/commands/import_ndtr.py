from datetime import datetime

from lxml import etree

from .import_bod_avl import Command as BODAVLCommand
from .import_bod_avl import _SIRI_NS, _elem_to_dict


class Command(BODAVLCommand):
    """Imports a Ticketer ETM simulator's SIRI-VM feed."""

    source_name = vehicle_code_scheme = "NDTR"
    url = "https://ticketer.markeley2006-bf5.workers.dev/api/siri-vm"

    def get_items(self):
        response = self.session.get(self.source.url, timeout=20)
        response.raise_for_status()

        root = etree.fromstring(response.content)
        ns = _SIRI_NS
        service_delivery = root.find(f"{{{ns}}}ServiceDelivery")
        if service_delivery is None:
            return

        response_timestamp = service_delivery.findtext(f"{{{ns}}}ResponseTimestamp")
        if response_timestamp:
            self.source.datetime = datetime.fromisoformat(response_timestamp)

        delivery = service_delivery.find(f"{{{ns}}}VehicleMonitoringDelivery")
        items = [
            _elem_to_dict(a) for a in delivery.findall(f"{{{ns}}}VehicleActivity")
        ]

        for item in items:
            # force everything onto this one pseudo-operator, regardless of
            # what OperatorRef (if any) the simulator reports, so it never
            # gets matched against a real operator's NOC
            item["MonitoredVehicleJourney"]["OperatorRef"] = "NDTR"

        return items
