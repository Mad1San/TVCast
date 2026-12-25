import tempfile
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import Mock, patch

import app
from tvcast import network


def renderer(udn, address):
    return {"udn": udn, "location": f"http://{address}/ddd.xml",
            "control_url": f"http://{address}/control", "event_url": f"http://{address}/events"}


class DiscoveryTests(unittest.TestCase):
    def test_control_and_event_urls_come_from_device_descriptions(self):
        root = ET.fromstring('''<root xmlns="urn:schemas-upnp-org:device-1-0"><device>
            <manufacturer>Panasonic</manufacturer><friendlyName>Living room</friendlyName><UDN>uuid:tv</UDN>
            <serviceList><service><serviceType>urn:schemas-upnp-org:service:AVTransport:1</serviceType>
            <controlURL>/actual/control</controlURL></service></serviceList></device></root>''')
        remote = ET.fromstring('''<root xmlns="urn:schemas-upnp-org:device-1-0"><device>
            <serviceList><service><serviceType>urn:panasonic-com:service:p00NetworkControl:1</serviceType>
            <eventSubURL>/actual/events</eventSubURL></service></serviceList></device></root>''')
        with patch.object(network, "read_description", side_effect=[
            (root, "http://192.0.2.20:55001/ddd.xml"), (remote, "http://192.0.2.20:55001/nrc/ddd.xml"),
        ]):
            found = network.describe_renderer("http://192.0.2.20:55001/ddd.xml")
        self.assertEqual(found["control_url"], "http://192.0.2.20:55001/actual/control")
        self.assertEqual(found["event_url"], "http://192.0.2.20:55001/actual/events")
        self.assertEqual(found["udn"], "uuid:tv")

    def test_samsung_renderer_is_supported_without_power_events(self):
        root = ET.fromstring('''<root xmlns="urn:schemas-upnp-org:device-1-0"><device>
            <manufacturer>Samsung Electronics</manufacturer><friendlyName>[TV] Samsung 5 Series (32)</friendlyName>
            <UDN>uuid:samsung</UDN><serviceList><service>
            <serviceType>urn:schemas-upnp-org:service:AVTransport:1</serviceType>
            <controlURL>/upnp/control/AVTransport1</controlURL></service></serviceList></device></root>''')
        with patch.object(network, "read_description", return_value=(root, "http://192.0.2.30:9197/dmr")) as read:
            found = network.describe_renderer("http://192.0.2.30:9197/dmr")
        read.assert_called_once()
        self.assertEqual(found["control_url"], "http://192.0.2.30:9197/upnp/control/AVTransport1")
        self.assertEqual((found["vendor"], found["event_url"]), ("samsung", None))
        self.assertEqual(found["name"], "[TV] Samsung 5 Series (32)")

    def test_unknown_manufacturer_is_ignored(self):
        root = ET.fromstring('''<root xmlns="urn:schemas-upnp-org:device-1-0"><device>
            <manufacturer>Acme</manufacturer><serviceList><service>
            <serviceType>urn:schemas-upnp-org:service:AVTransport:1</serviceType>
            <controlURL>/c</controlURL></service></serviceList></device></root>''')
        with patch.object(network, "read_description", return_value=(root, "http://192.0.2.31/d")):
            self.assertIsNone(network.describe_renderer("http://192.0.2.31/d"))

    def test_subnet_scan_probes_samsung_port(self):
        def connect(address, timeout):
            if address != ("192.0.2.30", 9197):
                raise OSError
            return Mock(__enter__=Mock(), __exit__=Mock(return_value=False))
        with patch.object(network, "host_addresses", return_value=["192.0.2.15"]), \
                patch.object(network.socket, "create_connection", side_effect=connect):
            self.assertEqual(network.scan_locations("mac.local"), ["http://192.0.2.30:9197/dmr"])

    def test_same_tv_seen_twice_is_selected(self):
        tv = renderer("uuid:ours", "192.0.2.10")
        with patch.object(network, "describe_renderer", side_effect=[tv, dict(tv)]), \
                patch.object(network, "ssdp_locations", return_value=["http://a/", "http://b/"]):
            self.assertEqual(network.find_renderer(), tv)

    def test_dhcp_change_keeps_device_identity(self):
        old = renderer("uuid:ours", "192.0.2.10")
        other = renderer("uuid:other", "192.0.2.11")
        moved = renderer("uuid:ours", "192.0.2.12")
        with patch.object(network, "describe_renderer", side_effect=[TimeoutError(), other, moved]), \
                patch.object(network, "ssdp_locations", return_value=[other["location"], moved["location"]]):
            self.assertEqual(network.find_renderer(old, "uuid:ours"), moved)

    def test_reused_ip_does_not_select_another_tv(self):
        old = renderer("uuid:ours", "192.0.2.10")
        other = renderer("uuid:other", "192.0.2.10")
        moved = renderer("uuid:ours", "192.0.2.12")
        with patch.object(network, "describe_renderer", side_effect=[other, moved]), \
                patch.object(network, "ssdp_locations", return_value=[moved["location"]]):
            self.assertEqual(network.find_renderer(old, "uuid:ours"), moved)

    def test_offline_tv_returns_no_replacement(self):
        with patch.object(network, "ssdp_locations", return_value=[]):
            self.assertIsNone(network.find_renderer(udn="uuid:ours"))

    def test_multiple_tvs_are_not_selected_arbitrarily(self):
        first = renderer("uuid:first", "192.0.2.10")
        second = renderer("uuid:second", "192.0.2.11")
        with patch.object(network, "describe_renderer", side_effect=[first, second]), \
                patch.object(network, "ssdp_locations", return_value=[first["location"], second["location"]]):
            self.assertIsNone(network.find_renderer())

    def test_address_change_invalidates_old_power_subscription(self):
        found = renderer("uuid:ours", "192.0.2.12")
        saved_power = app.tv_power.copy()
        self.addCleanup(app.tv_power.update, saved_power)
        app.tv_power.update(state="on", sid="uuid:old", expires=9999999999)
        with patch.multiple(app, TV_CONTROL_URL="http://old/control", TV_EVENT_URL="http://old/events",
                            PUBLIC_BASE_URL="http://old:7730"), \
                patch.object(app.discovery, "refresh", return_value={"tv": found, "public_base_url": "http://192.0.2.15:7730"}):
            app.refresh_network()
            self.assertEqual(app.TV_CONTROL_URL, found["control_url"])
            self.assertEqual(app.PUBLIC_BASE_URL, "http://192.0.2.15:7730")
            self.assertIsNone(app.tv_power["sid"])
            self.assertEqual(app.tv_power["state"], "unknown")

    def test_mac_address_resolution_ignores_loopback(self):
        with patch.object(network.socket, "gethostbyname_ex", return_value=("mac.local", [], ["127.0.0.1", "192.0.2.15"])):
            self.assertEqual(network.public_address("mac.local", "192.0.2.20"), "192.0.2.15")

    def test_mac_ip_changes_without_waiting_for_tv_rediscovery(self):
        found = renderer("uuid:ours", "192.0.2.20")
        with tempfile.TemporaryDirectory() as tmp:
            discovery = network.Discovery("mac.local", tmp + "/tv.json", 7730)
            with patch.object(network, "find_renderer", return_value=found) as search, \
                    patch.object(network.socket, "gethostbyname_ex", side_effect=[
                        ("mac.local", [], ["192.0.2.15"]), ("mac.local", [], ["192.0.2.16"]),
                    ]):
                self.assertEqual(discovery.refresh()["public_base_url"], "http://192.0.2.15:7730")
                self.assertEqual(discovery.refresh()["public_base_url"], "http://192.0.2.16:7730")
                search.assert_called_once()


if __name__ == "__main__":
    unittest.main()
