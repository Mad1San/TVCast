from concurrent.futures import ThreadPoolExecutor
import ipaddress
import json
import socket
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import urljoin, urlsplit

NS = {"d": "urn:schemas-upnp-org:device-1-0"}
VENDORS = ("panasonic", "samsung")
SCAN_PORTS = {55000: "/dmr/ddd.xml", 9197: "/dmr"}


def host_addresses(hostname):
    return [address for address in socket.gethostbyname_ex(hostname)[2]
            if not ipaddress.ip_address(address).is_loopback]


def public_address(hostname, target=None):
    addresses = host_addresses(hostname)
    if not addresses:
        raise OSError("Не вдалося визначити адресу Mac у локальній мережі")
    if target:
        subnet = ipaddress.ip_network(f"{target}/24", strict=False)
        for address in addresses:
            if ipaddress.ip_address(address) in subnet:
                return address
    return addresses[0]


def ssdp_locations():
    message = (
        'M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\n'
        'MAN: "ssdp:discover"\r\nMX: 2\r\n'
        'ST: urn:schemas-upnp-org:device:MediaRenderer:1\r\n\r\n'
    ).encode()
    locations = set()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(0.5)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        for _ in range(2):
            sock.sendto(message, ("239.255.255.250", 1900))
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            try:
                packet, _ = sock.recvfrom(65536)
            except socket.timeout:
                continue
            for line in packet.decode(errors="replace").splitlines():
                if line.lower().startswith("location:"):
                    location = line.split(":", 1)[1].strip()
                    if urlsplit(location).scheme == "http":
                        locations.add(location)
    return sorted(locations)


def read_description(location):
    with urllib.request.urlopen(location, timeout=2) as response:
        root = ET.fromstring(response.read())
    return root, root.findtext("d:URLBase", namespaces=NS) or location


def describe_renderer(location):
    root, base = read_description(location)
    for renderer in root.findall(".//d:device", NS):
        manufacturer = renderer.findtext("d:manufacturer", default="", namespaces=NS).lower()
        vendor = next((name for name in VENDORS if name in manufacturer), None)
        if not vendor:
            continue
        for service in renderer.findall("d:serviceList/d:service", NS):
            if service.findtext("d:serviceType", namespaces=NS) != "urn:schemas-upnp-org:service:AVTransport:1":
                continue
            control = urljoin(base, service.findtext("d:controlURL", namespaces=NS))
            event = None
            if vendor == "panasonic":
                event = panasonic_event_url(location)
            return {"udn": renderer.findtext("d:UDN", namespaces=NS),
                    "name": renderer.findtext("d:friendlyName", namespaces=NS), "vendor": vendor,
                    "location": location, "control_url": control, "event_url": event}
    return None


def panasonic_event_url(location):
    try:
        remote, remote_base = read_description(urljoin(location, "/nrc/ddd.xml"))
        for item in remote.findall(".//d:service", NS):
            if item.findtext("d:serviceType", namespaces=NS) == "urn:panasonic-com:service:p00NetworkControl:1":
                return urljoin(remote_base, item.findtext("d:eventSubURL", namespaces=NS))
    except (OSError, ET.ParseError):
        pass
    return None


def scan_locations(hostname):
    subnets = {ipaddress.ip_network(f"{address}/24", strict=False) for address in host_addresses(hostname)}

    def probe(address):
        for port, path in SCAN_PORTS.items():
            try:
                with socket.create_connection((str(address), port), timeout=0.4):
                    return f"http://{address}:{port}{path}"
            except OSError:
                pass
        return None

    with ThreadPoolExecutor(max_workers=32) as pool:
        return [location for location in pool.map(probe, (ip for subnet in subnets for ip in subnet.hosts())) if location]


def find_renderer(previous=None, udn=None, hostname=None):
    if previous:
        try:
            current = describe_renderer(previous["location"])
            if current and current["udn"] == udn:
                return current
        except (OSError, ET.ParseError):
            pass
    found = {}
    locations = ssdp_locations()
    if not locations and hostname:
        locations = scan_locations(hostname)
    for location in locations:
        try:
            current = describe_renderer(location)
        except (OSError, ET.ParseError):
            continue
        if current and (not udn or current["udn"] == udn):
            found.setdefault(current["udn"], current)
    return next(iter(found.values())) if len(found) == 1 else None


class Discovery:
    def __init__(self, hostname, identity_file, port):
        self.hostname = hostname
        self.identity_file = Path(identity_file)
        self.port = port
        self.lock = threading.Lock()
        self.next_check = 0
        try:
            self.device = json.loads(self.identity_file.read_text())
        except (OSError, ValueError):
            self.device = None

    def refresh(self, force=False):
        with self.lock:
            if force or time.monotonic() >= self.next_check:
                udn = self.device["udn"] if self.device else None
                current = find_renderer(self.device, udn, self.hostname)
                if current:
                    if current != self.device:
                        self.identity_file.parent.mkdir(parents=True, exist_ok=True)
                        self.identity_file.write_text(json.dumps(current))
                    self.device = current
                self.next_check = time.monotonic() + 20
            target = urlsplit(self.device["control_url"]).hostname if self.device else None
            address = public_address(self.hostname, target)
            return {"tv": self.device, "public_base_url": f"http://{address}:{self.port}"}
