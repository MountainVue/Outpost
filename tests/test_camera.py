import asyncio
import unittest

from outpost.camera.devices import NodeFacts, build_cameras, parse_info
from outpost.camera.feature import CameraFeature
from outpost.camera.runner import classify_failure
from outpost.errors import InvalidParams, OutpostError

from .fakes import FakeCamera, frankenforge, info_text

CAMERA_ID = "by-id:usb-WNDZ-8M_Lightburn_Camera_200901010001-video-index0"


class DevicesTest(unittest.TestCase):
    def test_info_reads_the_nodes_own_caps_not_the_devices(self):
        self.assertEqual(
            parse_info(info_text("uvcvideo", "Cam", "usb-1", True)), ("uvcvideo", "Cam", "usb-1", True)
        )
        self.assertFalse(parse_info(info_text("uvcvideo", "Cam", "usb-1", False))[3])

    def test_identical_serials_fall_back_to_the_port(self):
        twins = [
            NodeFacts(f"/dev/video{n}", "uvcvideo", "Cam", f"usb-{n}", True, ["usb-same"] if n == 2 else [],
                      [f"port-{n}"], "1bcf", "e001", "200901010001")
            for n in (0, 2)
        ]
        cameras = build_cameras(twins)
        self.assertEqual([c.id for c in cameras], ["by-path:port-0", "by-path:port-2"])
        self.assertTrue(all(c.shared_serial for c in cameras))

    def test_no_links_is_a_node_identity(self):
        cameras = build_cameras([NodeFacts("/dev/video3", "uvcvideo", "Cam", "usb-x", True)])
        self.assertEqual((cameras[0].id, cameras[0].identity), ("node:video3", "node"))


class FailureTest(unittest.TestCase):
    def test_classification(self):
        cases = {
            "Cannot open device /dev/video0, exiting.\nPermission denied": "permission_denied",
            "Cannot open device /dev/video9, exiting.\nNo such file or directory": "device_missing",
            "VIDIOC_S_EXT_CTRLS: failed: Permission denied": "driver_rejected",
            "VIDIOC_S_EXT_CTRLS: failed: Numerical result out of range": "driver_rejected",
            "VIDIOC_S_EXT_CTRLS: failed: Device or resource busy": "busy",
            "something new": "tool_failed",
        }
        for text, reason in cases.items():
            with self.subTest(text):
                self.assertEqual(classify_failure(text, "/dev/video0").reason, reason)


class FeatureTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.runner, self.probe, self.camera = frankenforge()
        self.events = []

        async def emit(event, data):
            self.events.append((event, data))

        self.feature = CameraFeature(self.runner, self.probe, emit)

    def control(self, payload, name):
        return next(c for c in payload["controls"] if c["name"] == name)

    async def set(self, name, value, device=CAMERA_ID):
        return await self.feature.set_control({"device": device, "control": name, "value": value})

    async def assertRefused(self, reason, name, value, device=CAMERA_ID):
        with self.assertRaises(OutpostError) as caught:
            await self.set(name, value, device)
        self.assertEqual(caught.exception.reason, reason)
        self.assertEqual(self.camera.writes, [])

    async def test_lists_only_the_usb_camera_by_its_unique_by_id(self):
        devices = (await self.feature.list_devices({}))["devices"]
        self.assertEqual([d["id"] for d in devices], [CAMERA_ID])
        self.assertEqual(devices[0]["node"], "/dev/video0")
        self.assertFalse(devices[0]["shared_serial"])

    async def test_controls_payload(self):
        payload = await self.feature.get_controls({"device": CAMERA_ID})
        self.assertEqual(len(payload["controls"]), 16)
        exposure = self.control(payload, "exposure_time_absolute")
        self.assertEqual((exposure["editable"], exposure["blocked"]), (False, "inactive"))
        self.assertEqual(
            self.control(payload, "auto_exposure")["menu"],
            [{"value": 1, "label": "Manual Mode"}, {"value": 3, "label": "Aperture Priority Mode"}],
        )

    async def test_write_reads_back_and_broadcasts(self):
        result = await self.set("brightness", -12)
        self.assertEqual((result["requested"], result["observed"], result["clamped"]), (-12, -12, False))
        self.assertEqual(self.events[-1][0], "camera.controls_changed")
        self.assertEqual(self.control(self.events[-1][1], "brightness")["value"], -12)

    async def test_driver_clamping_is_reported(self):
        self.camera.clamp["gain"] = 100
        result = await self.set("gain", 120)
        self.assertEqual((result["observed"], result["clamped"]), (100, True))

    async def test_manual_controls_open_only_after_their_mode_changes(self):
        await self.assertRefused("inactive", "exposure_time_absolute", 100)
        result = await self.set("auto_exposure", 1)
        self.assertTrue(self.control(result, "exposure_time_absolute")["editable"])
        result = await self.set("exposure_time_absolute", 100)
        self.assertEqual(result["observed"], 100)

        await self.set("white_balance_automatic", 0)
        self.assertEqual((await self.set("white_balance_temperature", 5000))["observed"], 5000)
        await self.set("focus_automatic_continuous", 0)
        self.assertEqual((await self.set("focus_absolute", 68))["observed"], 68)

    async def test_sparse_menu_values_are_refused(self):
        for value in (0, 2):
            await self.assertRefused("invalid_value", "auto_exposure", value)

    async def test_range_step_and_type(self):
        await self.assertRefused("invalid_value", "brightness", 65)
        await self.set("white_balance_automatic", 0)
        self.camera.writes.clear()
        await self.assertRefused("invalid_value", "white_balance_temperature", 5005)
        await self.assertRefused("invalid_value", "white_balance_automatic", 2)
        with self.assertRaises(InvalidParams):
            await self.set("brightness", "5")
        with self.assertRaises(InvalidParams):
            await self.set("brightness", True)
        with self.assertRaises(InvalidParams):
            await self.set("brightness", 1.5)

    async def test_unknown_control_and_device(self):
        await self.assertRefused("unknown_control", "zoom_absolute", 1)
        await self.assertRefused("device_missing", "brightness", 1, device="by-id:other")
        await self.assertRefused("device_missing", "brightness", 1, device="/dev/video0")

    async def test_a_different_camera_on_the_same_node_is_never_written(self):
        await self.feature.list_devices({})
        replacement = FakeCamera()
        self.runner.nodes["/dev/video0"] = (*self.runner.nodes["/dev/video0"][:4], replacement)
        self.probe.by_id = {"/dev/video0": ["usb-Other_Camera_1-video-index0"]}
        await self.assertRefused("device_missing", "brightness", 1)
        self.assertEqual(replacement.writes, [])

    async def test_hotplug_scan_broadcasts_device_changes(self):
        self.feature._scan_interval = 0.01
        await self.feature.start()
        try:
            self.probe.nodes = ["/dev/video14", "/dev/video15"]
            self.probe.by_id = {}
            for _ in range(100):
                if self.events:
                    break
                await asyncio.sleep(0.01)
        finally:
            await self.feature.stop()
        self.assertEqual(self.events[0], ("camera.devices_changed", self.events[0][1]))
        self.assertEqual(self.events[0][1]["devices"], [])


if __name__ == "__main__":
    unittest.main()
