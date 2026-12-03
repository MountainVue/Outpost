"""Which video nodes are cameras, and how a camera is recognised again later.

A camera's ``/dev/videoN`` index is assigned at enumeration and moves on
replug or reboot, so it is never an identity. The identity is the udev
by-id link when one link maps to exactly one physical camera, otherwise the
by-path link (stable only while the camera stays on the same USB port). Many
cheap cameras ship a placeholder serial, which gives two units of one model
the same by-id name: udev then keeps one link and silently moves it between
them, so a by-id identity is only trusted when no other connected camera
shares its vendor, product and serial.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Iterable, Optional

VIDEO_NODE = re.compile(r"^/dev/video\d+$")

# Pi-internal pipeline stages expose capture nodes but are not cameras a user
# points at a printer; their controls belong to libcamera or the codec.
INTERNAL_DRIVERS = frozenset(
    {"bcm2835-isp", "bcm2835-codec", "rpi-hevc-dec", "rpivid", "pispbe", "rp1-cfe", "unicam"}
)


@dataclass
class NodeFacts:
    """What the host reports about one video node, before identity is decided."""

    node: str
    driver: str = ""
    card: str = ""
    bus_info: str = ""
    capture: bool = False
    by_id: list[str] = field(default_factory=list)
    by_path: list[str] = field(default_factory=list)
    usb_vendor: Optional[str] = None
    usb_product: Optional[str] = None
    usb_serial: Optional[str] = None


@dataclass
class Camera:
    id: str
    identity: str
    node: str
    name: str
    driver: str
    bus_info: str
    by_id: Optional[str]
    by_path: Optional[str]
    usb_vendor: Optional[str]
    usb_product: Optional[str]
    usb_serial: Optional[str]
    shared_serial: bool

    def to_json(self) -> dict:
        return {
            "id": self.id,
            "identity": self.identity,
            "node": self.node,
            "name": self.name,
            "driver": self.driver,
            "bus_info": self.bus_info,
            "by_id": self.by_id,
            "by_path": self.by_path,
            "usb": {
                "vendor": self.usb_vendor,
                "product": self.usb_product,
                "serial": self.usb_serial,
            }
            if self.usb_vendor
            else None,
            "shared_serial": self.shared_serial,
        }


def is_camera(facts: NodeFacts) -> bool:
    return facts.capture and facts.driver not in INTERNAL_DRIVERS and bool(VIDEO_NODE.match(facts.node))


def build_cameras(nodes: Iterable[NodeFacts]) -> list[Camera]:
    chosen = [facts for facts in nodes if is_camera(facts)]

    usb_keys: dict[tuple, int] = {}
    for facts in chosen:
        if facts.usb_vendor:
            key = (facts.usb_vendor, facts.usb_product, facts.usb_serial or "")
            usb_keys[key] = usb_keys.get(key, 0) + 1

    cameras: list[Camera] = []
    for facts in sorted(chosen, key=lambda item: _node_number(item.node)):
        shared = bool(
            facts.usb_vendor
            and usb_keys[(facts.usb_vendor, facts.usb_product, facts.usb_serial or "")] > 1
        )
        by_id = facts.by_id[0] if facts.by_id else None
        by_path = facts.by_path[0] if facts.by_path else None
        if by_id and not shared:
            identity, camera_id = "by-id", f"by-id:{by_id}"
        elif by_path:
            identity, camera_id = "by-path", f"by-path:{by_path}"
        else:
            identity, camera_id = "node", f"node:{os.path.basename(facts.node)}"
        cameras.append(
            Camera(
                id=camera_id,
                identity=identity,
                node=facts.node,
                name=facts.card or os.path.basename(facts.node),
                driver=facts.driver,
                bus_info=facts.bus_info,
                by_id=by_id,
                by_path=by_path,
                usb_vendor=facts.usb_vendor,
                usb_product=facts.usb_product,
                usb_serial=facts.usb_serial,
                shared_serial=shared,
            )
        )
    return cameras


def _node_number(node: str) -> int:
    digits = re.sub(r"\D", "", os.path.basename(node))
    return int(digits) if digits else 1 << 30


INFO_FIELD = re.compile(r"^\s*(?P<key>Driver name|Card type|Bus info)\s*:\s*(?P<value>.*?)\s*$")


def parse_info(output: str) -> tuple[str, str, str, bool]:
    """Driver, card, bus and capture capability from ``v4l2-ctl --info``.

    Only the node's own "Device Caps" decide capture; the "Capabilities" block
    above it describes the whole physical device, which also lists capture
    on a UVC camera's metadata node.
    """
    driver = card = bus = ""
    capture = False
    in_device_caps = False
    for line in output.splitlines():
        line = line.rstrip("\r")
        match = INFO_FIELD.match(line)
        if match:
            key, value = match.group("key"), match.group("value")
            if key == "Driver name":
                driver = value
            elif key == "Card type":
                card = value
            else:
                bus = value
            continue
        stripped = line.strip()
        if stripped.startswith("Device Caps"):
            in_device_caps = True
            continue
        if in_device_caps:
            if not line.startswith("\t\t") and not line.startswith("        "):
                in_device_caps = False
            elif stripped == "Video Capture" or stripped == "Video Capture Multiplanar":
                capture = True
    return driver, card, bus, capture


class SysfsProbe:
    """Reads udev links and USB attributes from the live host."""

    def __init__(self, dev_root: str = "/dev", sys_root: str = "/sys") -> None:
        self.dev_root = dev_root
        self.sys_root = sys_root

    def video_nodes(self) -> list[str]:
        try:
            names = os.listdir(self.dev_root)
        except OSError:
            return []
        return sorted(
            (os.path.join(self.dev_root, name) for name in names if re.fullmatch(r"video\d+", name)),
            key=_node_number,
        )

    def links(self, kind: str) -> dict[str, list[str]]:
        directory = os.path.join(self.dev_root, "v4l", kind)
        result: dict[str, list[str]] = {}
        try:
            names = sorted(os.listdir(directory))
        except OSError:
            return result
        for name in names:
            target = os.path.realpath(os.path.join(directory, name))
            result.setdefault(target, []).append(name)
        return result

    def usb_attributes(self, node: str) -> tuple[Optional[str], Optional[str], Optional[str]]:
        device = os.path.join(self.sys_root, "class", "video4linux", os.path.basename(node), "device")
        path = os.path.realpath(device)
        for _ in range(6):
            vendor = _read(os.path.join(path, "idVendor"))
            if vendor:
                return vendor, _read(os.path.join(path, "idProduct")), _read(os.path.join(path, "serial"))
            parent = os.path.dirname(path)
            if parent == path:
                break
            path = parent
        return None, None, None

    def fingerprint(self) -> tuple:
        """Cheap hotplug detector. Link targets are included because two cameras
        swapped between scans keep every name and change only where they point."""
        parts: list[tuple] = [tuple(self.video_nodes())]
        for kind in ("by-id", "by-path"):
            directory = os.path.join(self.dev_root, "v4l", kind)
            try:
                names = sorted(os.listdir(directory))
            except OSError:
                parts.append(())
                continue
            entries = []
            for name in names:
                try:
                    entries.append((name, os.readlink(os.path.join(directory, name))))
                except OSError:
                    entries.append((name, ""))
            parts.append(tuple(entries))
        return tuple(parts)


def _read(path: str) -> Optional[str]:
    try:
        with open(path, encoding="utf-8") as handle:
            value = handle.read().strip()
    except OSError:
        return None
    return value or None
