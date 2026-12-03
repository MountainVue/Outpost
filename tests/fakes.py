"""A simulated WNDZ-8M behind a fake runner and probe.

It reproduces the one behaviour a real camera proved in the fixture: each
manual control is inactive while its auto mode is on.
"""

from __future__ import annotations

import re
from pathlib import Path

from outpost.camera.parser import CONTROL_LINE, parse_list_ctrls_menus
from outpost.errors import OutpostError

FIXTURE = (Path(__file__).parent / "fixtures" / "wndz-8m-list-ctrls-menus.txt").read_text(encoding="utf-8")

INFO = """Driver Info:
\tDriver name      : {driver}
\tCard type        : {card}
\tBus info         : {bus}
\tDriver version   : 6.18.60
\tCapabilities     : 0x84a00001
\t\tVideo Capture
\t\tMetadata Capture
\t\tStreaming
\t\tExtended Pix Format
\t\tDevice Capabilities
\tDevice Caps      : {caps_word}
{caps}
"""

DEPENDENTS = {
    "white_balance_temperature": lambda v: v["white_balance_automatic"] == 1,
    "exposure_time_absolute": lambda v: v["auto_exposure"] != 1,
    "focus_absolute": lambda v: v["focus_automatic_continuous"] == 1,
}


def info_text(driver: str, card: str, bus: str, capture: bool) -> str:
    caps = "\t\tVideo Capture\n\t\tStreaming" if capture else "\t\tMetadata Capture\n\t\tStreaming"
    return INFO.format(driver=driver, card=card, bus=bus, caps_word="0x04200001", caps=caps)


class FakeCamera:
    def __init__(self) -> None:
        self.values = {c.name: c.value for c in parse_list_ctrls_menus(FIXTURE).controls}
        self.clamp: dict[str, int] = {}
        self.writes: list[tuple[str, int]] = []

    def render(self) -> str:
        lines = []
        for line in FIXTURE.splitlines():
            match = CONTROL_LINE.match(line)
            if match:
                name = match.group("name")
                line = re.sub(r"value=-?\d+", f"value={self.values[name]}", line)
                line = line.replace("flags=inactive, ", "flags=")
                if name in DEPENDENTS and DEPENDENTS[name](self.values):
                    line = line.replace("flags=has-min-max", "flags=inactive, has-min-max")
            lines.append(line)
        return "\n".join(lines)

    def write(self, name: str, value: int) -> None:
        if name in DEPENDENTS and DEPENDENTS[name](self.values):
            raise OutpostError("driver_rejected", "inactive")
        self.writes.append((name, value))
        self.values[name] = min(value, self.clamp.get(name, value))


class FakeRunner:
    def __init__(self, nodes: dict) -> None:
        # node -> (driver, card, bus, capture, FakeCamera | None)
        self.nodes = nodes
        self.calls: list[tuple] = []

    def _node(self, node: str):
        if node not in self.nodes:
            raise OutpostError("device_missing", "gone", node=node)
        return self.nodes[node]

    async def info(self, node: str) -> str:
        driver, card, bus, capture, _ = self._node(node)
        return info_text(driver, card, bus, capture)

    async def list_controls(self, node: str) -> str:
        self.calls.append(("list", node))
        camera = self._node(node)[4]
        return camera.render() if camera else ""

    async def set_control(self, node: str, name: str, value: int) -> None:
        self.calls.append(("set", node, name, value))
        self._node(node)[4].write(name, value)


class FakeProbe:
    def __init__(self) -> None:
        self.nodes: list[str] = []
        self.by_id: dict[str, list[str]] = {}
        self.by_path: dict[str, list[str]] = {}
        self.usb: dict[str, tuple] = {}

    def video_nodes(self) -> list[str]:
        return list(self.nodes)

    def links(self, kind: str) -> dict[str, list[str]]:
        return dict(self.by_id if kind == "by-id" else self.by_path)

    def usb_attributes(self, node: str) -> tuple:
        return self.usb.get(node, (None, None, None))

    def fingerprint(self) -> tuple:
        return (
            tuple(self.nodes),
            tuple(sorted((k, tuple(v)) for k, v in self.by_id.items())),
            tuple(sorted((k, tuple(v)) for k, v in self.by_path.items())),
        )


def frankenforge() -> tuple[FakeRunner, FakeProbe, FakeCamera]:
    """The node layout Moonraker reported for FrankenForge on 2026-12-03."""
    camera = FakeCamera()
    runner = FakeRunner(
        {
            "/dev/video0": ("uvcvideo", "Lightburn Camera: Lightburn Cam", "usb-0000:01:00.0-1.1", True, camera),
            "/dev/video1": ("uvcvideo", "Lightburn Camera: Lightburn Cam", "usb-0000:01:00.0-1.1", False, None),
            "/dev/video14": ("bcm2835-isp", "bcm2835-isp", "platform:bcm2835-isp", True, None),
            "/dev/video15": ("bcm2835-isp", "bcm2835-isp", "platform:bcm2835-isp", True, None),
        }
    )
    probe = FakeProbe()
    probe.nodes = ["/dev/video0", "/dev/video1", "/dev/video14", "/dev/video15"]
    probe.by_id = {"/dev/video0": ["usb-WNDZ-8M_Lightburn_Camera_200901010001-video-index0"]}
    probe.by_path = {
        "/dev/video0": ["platform-fd500000.pcie-pci-0000:01:00.0-usbv2-0:1.1:1.0-video-index0"],
        "/dev/video1": ["platform-fd500000.pcie-pci-0000:01:00.0-usbv2-0:1.1:1.0-video-index1"],
        "/dev/video14": ["platform-fe00b840.mailbox-video-index1"],
    }
    probe.usb = {
        "/dev/video0": ("1bcf", "e001", "200901010001"),
        "/dev/video1": ("1bcf", "e001", "200901010001"),
    }
    return runner, probe, camera
