"""The ``camera.*`` methods: discover cameras, read their controls, write one.

Every write is validated against controls read fresh under the camera's lock,
never against what a front-end last saw, and is followed by a full re-read:
switching an auto mode changes which other controls are inactive, and drivers
may clamp a value without failing. The re-read is broadcast so every open
interface sees the change, not just the one that made it.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import time
from typing import Any, Awaitable, Callable, Optional

from ..errors import InvalidParams, OutpostError
from ..moonraker import Dispatcher
from .devices import Camera, NodeFacts, SysfsProbe, build_cameras, parse_info
from .parser import MENU_TYPES, Control, ParseResult, parse_list_ctrls_menus
from .runner import V4l2Runner

log = logging.getLogger(__name__)

Emit = Callable[[str, Any], Awaitable[None]]
JS_SAFE = 2**53 - 1


def json_int(value: Optional[int]) -> Any:
    if value is None or -JS_SAFE <= value <= JS_SAFE:
        return value
    return str(value)


def control_to_json(control: Control) -> dict:
    return {
        "id": control.id,
        "name": control.name,
        "type": control.type,
        "section": control.section,
        "minimum": json_int(control.minimum),
        "maximum": json_int(control.maximum),
        "step": json_int(control.step),
        "default": json_int(control.default),
        "value": json_int(control.value) if control.value is not None else control.raw_value,
        "menu": [{"value": entry.value, "label": entry.label} for entry in control.menu]
        if control.type in MENU_TYPES
        else None,
        "flags": control.flags,
        "editable": control.block_reason is None,
        "blocked": control.block_reason,
        "problems": control.problems,
    }


def validate_value(control: Control, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidParams("value must be an integer in the device's own units", control=control.name)
    if control.type == "bool":
        if value not in (0, 1):
            raise OutpostError("invalid_value", "A boolean control takes 0 or 1", control=control.name)
    elif control.type in MENU_TYPES:
        if all(entry.value != value for entry in control.menu):
            raise OutpostError(
                "invalid_value", "Not one of the menu values the driver enumerates", control=control.name
            )
    else:
        if control.minimum is None or control.maximum is None or not control.step:
            raise OutpostError("incomplete_metadata", "The driver did not report a range", control=control.name)
        if not control.minimum <= value <= control.maximum:
            raise OutpostError("invalid_value", "Outside the driver's range", control=control.name)
        if (value - control.minimum) % control.step:
            raise OutpostError("invalid_value", "Not on the driver's step", control=control.name)
    return value


class CameraFeature:
    name = "camera"

    def __init__(
        self,
        runner: V4l2Runner,
        probe: SysfsProbe,
        emit: Emit,
        *,
        scan_interval: float = 3.0,
    ) -> None:
        self._runner = runner
        self._probe = probe
        self._emit = emit
        self._scan_interval = scan_interval
        self._locks: dict[str, asyncio.Lock] = {}
        self._revisions = itertools.count(1)
        self._cache: Optional[tuple[tuple, list[Camera]]] = None
        self._discover_lock = asyncio.Lock()
        self._scanner: Optional[asyncio.Task] = None

    def register(self, dispatcher: Dispatcher) -> None:
        dispatcher.register("camera.list_devices", self.list_devices)
        dispatcher.register("camera.get_controls", self.get_controls)
        dispatcher.register("camera.set_control", self.set_control)

    async def start(self) -> None:
        self._scanner = asyncio.ensure_future(self._scan_loop(self._probe.fingerprint()))

    async def stop(self) -> None:
        if self._scanner:
            self._scanner.cancel()

    async def list_devices(self, params: dict) -> dict:
        cameras = await self.discover()
        return {"devices": [camera.to_json() for camera in cameras], "observed_at": time.time()}

    async def get_controls(self, params: dict) -> dict:
        device_id = _string_param(params, "device")
        await self._resolve(device_id)
        async with self._lock(device_id):
            camera = await self._resolve(device_id)
            return self._controls_payload(camera, await self._read(camera))

    async def set_control(self, params: dict) -> dict:
        device_id = _string_param(params, "device")
        name = _string_param(params, "control")
        if "value" not in params:
            raise InvalidParams("value is required")
        # Resolving before taking the lock keeps the lock table to cameras that
        # exist, rather than one entry per string a client ever sent.
        await self._resolve(device_id)
        async with self._lock(device_id):
            camera = await self._resolve(device_id)
            before = await self._read(camera)
            control = _find(before, name)
            reason = control.block_reason
            if reason is not None:
                raise OutpostError(reason, f"{name} cannot be written now", control=name)
            requested = validate_value(control, params["value"])
            # Resolve again immediately before the write so a camera that was
            # swapped for another on the same node is never written.
            camera = await self._resolve(device_id)
            await self._runner.set_control(camera.node, control.name, requested)
            after = await self._read(camera)
            payload = self._controls_payload(camera, after)
        observed = _find(after, name).value
        await self._emit("camera.controls_changed", payload)
        return {
            **payload,
            "control": name,
            "requested": json_int(requested),
            "observed": json_int(observed),
            "clamped": observed != requested,
        }

    async def discover(self) -> list[Camera]:
        async with self._discover_lock:
            fingerprint = self._probe.fingerprint()
            if self._cache and self._cache[0] == fingerprint:
                return self._cache[1]
            by_id = self._probe.links("by-id")
            by_path = self._probe.links("by-path")
            facts: list[NodeFacts] = []
            for node in self._probe.video_nodes():
                try:
                    driver, card, bus, capture = parse_info(await self._runner.info(node))
                except OutpostError as exc:
                    log.info("Skipping %s: %s", node, exc.message)
                    continue
                vendor, product, serial = self._probe.usb_attributes(node)
                facts.append(
                    NodeFacts(
                        node=node,
                        driver=driver,
                        card=card,
                        bus_info=bus,
                        capture=capture,
                        by_id=by_id.get(node, []),
                        by_path=by_path.get(node, []),
                        usb_vendor=vendor,
                        usb_product=product,
                        usb_serial=serial,
                    )
                )
            cameras = build_cameras(facts)
            self._cache = (fingerprint, cameras)
            return cameras

    async def _scan_loop(self, known: tuple) -> None:
        while True:
            await asyncio.sleep(self._scan_interval)
            try:
                current = self._probe.fingerprint()
                if current == known:
                    continue
                known = current
                cameras = await self.discover()
                await self._emit(
                    "camera.devices_changed",
                    {"devices": [camera.to_json() for camera in cameras], "observed_at": time.time()},
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Camera hotplug scan failed")

    async def _resolve(self, device_id: str) -> Camera:
        for camera in await self.discover():
            if camera.id == device_id:
                return camera
        raise OutpostError("device_missing", "No connected camera has that identity", device=device_id)

    async def _read(self, camera: Camera) -> ParseResult:
        result = parse_list_ctrls_menus(await self._runner.list_controls(camera.node))
        for line in result.diagnostics:
            log.debug("%s: %s", camera.id, line)
        return result

    def _controls_payload(self, camera: Camera, result: ParseResult) -> dict:
        return {
            "device": camera.id,
            "revision": next(self._revisions),
            "observed_at": time.time(),
            "controls": [control_to_json(control) for control in result.controls],
            "diagnostics": result.diagnostics[:20],
        }

    def _lock(self, device_id: str) -> asyncio.Lock:
        lock = self._locks.get(device_id)
        if lock is None:
            lock = self._locks[device_id] = asyncio.Lock()
        return lock


def _find(result: ParseResult, name: str) -> Control:
    for control in result.controls:
        if control.name == name:
            return control
    raise OutpostError("unknown_control", "The camera does not report that control", control=name)


def _string_param(params: dict, key: str) -> str:
    value = params.get(key)
    if not isinstance(value, str) or not value or len(value) > 512:
        raise InvalidParams(f"{key} must be a non-empty string")
    return value
