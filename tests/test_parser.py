import unittest
from pathlib import Path

from outpost.camera.feature import control_to_json
from outpost.camera.parser import parse_list_ctrls_menus

FIXTURE = (Path(__file__).parent / "fixtures" / "wndz-8m-list-ctrls-menus.txt").read_text(encoding="utf-8")

EXPECTED = [
    # name, id, type, min, max, step, default/current, inactive
    ("brightness", 0x00980900, "int", -64, 64, 1, 0, False),
    ("contrast", 0x00980901, "int", 0, 100, 1, 40, False),
    ("saturation", 0x00980902, "int", 0, 100, 1, 64, False),
    ("hue", 0x00980903, "int", -180, 180, 1, 0, False),
    ("white_balance_automatic", 0x0098090C, "bool", 0, 1, 1, 1, False),
    ("gamma", 0x00980910, "int", 100, 500, 1, 300, False),
    ("gain", 0x00980913, "int", 0, 128, 1, 64, False),
    ("power_line_frequency", 0x00980918, "menu", 0, 2, None, 1, False),
    ("white_balance_temperature", 0x0098091A, "int", 2800, 6500, 10, 4600, True),
    ("sharpness", 0x0098091B, "int", 0, 100, 1, 90, False),
    ("backlight_compensation", 0x0098091C, "int", 0, 2, 1, 0, False),
    ("auto_exposure", 0x009A0901, "menu", 0, 3, None, 3, False),
    ("exposure_time_absolute", 0x009A0902, "int", 50, 10000, 1, 166, True),
    ("exposure_dynamic_framerate", 0x009A0903, "bool", 0, 1, 1, 0, False),
    ("focus_absolute", 0x009A090A, "int", 0, 800, 1, 68, True),
    ("focus_automatic_continuous", 0x009A090C, "bool", 0, 1, 1, 1, False),
]


class FixtureTest(unittest.TestCase):
    def setUp(self):
        self.result = parse_list_ctrls_menus(FIXTURE)
        self.by_name = {control.name: control for control in self.result.controls}

    def test_reads_all_sixteen_controls_exactly(self):
        self.assertEqual([c.name for c in self.result.controls], [row[0] for row in EXPECTED])
        self.assertEqual(self.result.diagnostics, [])
        for name, cid, ctype, minimum, maximum, step, value, inactive in EXPECTED:
            with self.subTest(name):
                control = self.by_name[name]
                self.assertEqual(control.id, cid)
                self.assertEqual(control.type, ctype)
                self.assertEqual((control.minimum, control.maximum), (minimum, maximum))
                if step is not None:
                    self.assertEqual(control.step, step)
                self.assertEqual(control.default, value)
                self.assertEqual(control.value, value)
                self.assertEqual("inactive" in control.flags, inactive)
                self.assertEqual(control.problems, [])

    def test_inactive_controls_are_blocked_and_the_rest_editable(self):
        blocked = {c.name: c.block_reason for c in self.result.controls if c.block_reason}
        self.assertEqual(
            blocked,
            {
                "white_balance_temperature": "inactive",
                "exposure_time_absolute": "inactive",
                "focus_absolute": "inactive",
            },
        )

    def test_menus_keep_only_enumerated_entries(self):
        menu = lambda name: [(e.value, e.label) for e in self.by_name[name].menu]
        self.assertEqual(menu("power_line_frequency"), [(0, "Disabled"), (1, "50 Hz"), (2, "60 Hz")])
        self.assertEqual(menu("auto_exposure"), [(1, "Manual Mode"), (3, "Aperture Priority Mode")])

    def test_sections(self):
        self.assertEqual(self.by_name["brightness"].section, "User Controls")
        self.assertEqual(self.by_name["auto_exposure"].section, "Camera Controls")

    def test_crlf_and_reindented_output_parses_the_same(self):
        variant = "\r\n".join("  " + line if line.strip() else line for line in FIXTURE.splitlines())
        result = parse_list_ctrls_menus(variant)
        self.assertEqual(
            [(c.name, c.value, c.flags) for c in result.controls],
            [(c.name, c.value, c.flags) for c in self.result.controls],
        )


class VariantTest(unittest.TestCase):
    def test_unfamiliar_types_are_reported_but_not_editable(self):
        text = "\n".join(
            [
                "User Controls",
                "   pan_speed 0x009a0920 (int64)  : min=-9223372036854775808 max=9223372036854775807 step=1 default=0 value=0",
                "   privacy 0x009a0910 (button)   : flags=write-only, execute-on-write",
                "   label 0x009a0930 (string)     : min=0 max=32 step=1 value='a b c' flags=read-only",
                "   pattern 0x009a0940 (bitmask)  : max=0x0000000f default=0x00000000 value=0x00000003",
            ]
        )
        result = parse_list_ctrls_menus(text)
        self.assertEqual([c.block_reason for c in result.controls], ["unsupported_type"] * 4)
        self.assertEqual(result.controls[1].flags, ["write-only", "execute-on-write"])
        self.assertEqual(result.controls[2].raw_value, "'a b c'")

    def test_int64_outside_the_javascript_safe_range_is_sent_as_a_string(self):
        text = "   big 0x009a0920 (int)  : min=-9223372036854775808 max=9223372036854775807 step=1 default=0 value=0"
        payload = control_to_json(parse_list_ctrls_menus(text).controls[0])
        self.assertEqual(payload["minimum"], "-9223372036854775808")
        self.assertEqual(payload["value"], 0)

    def test_hex_and_missing_fields(self):
        text = "   level 0x009a0950 (int)  : min=0x0 max=0x10 default=4 value=4"
        control = parse_list_ctrls_menus(text).controls[0]
        self.assertEqual((control.minimum, control.maximum, control.step), (0, 16, None))
        self.assertEqual(control.block_reason, "incomplete_metadata")

    def test_garbled_value_blocks_the_control(self):
        text = "   gain 0x00980913 (int)  : min=0 max=128 step=1 default=64 value=sixty"
        control = parse_list_ctrls_menus(text).controls[0]
        self.assertEqual(control.block_reason, "unparsed")

    def test_truncated_line_does_not_become_a_control(self):
        result = parse_list_ctrls_menus("User Controls\n   brightness 0x0098")
        self.assertEqual(result.controls, [])
        self.assertEqual(len(result.diagnostics), 1)

    def test_menu_entry_without_menu_is_a_diagnostic(self):
        result = parse_list_ctrls_menus("User Controls\n      0: Disabled\n")
        self.assertEqual(result.controls, [])
        self.assertIn("menu entry without a menu control", result.diagnostics[0])

    def test_menu_value_outside_its_entries_blocks_writes(self):
        text = "   mode 0x009a0901 (menu)  : min=0 max=3 default=3 value=2\n      1: Manual\n      3: Auto\n"
        self.assertEqual(parse_list_ctrls_menus(text).controls[0].block_reason, "unparsed")

    def test_disabled_and_grabbed(self):
        text = (
            "   a 0x1 (int) : min=0 max=1 step=1 default=0 value=0 flags=disabled\n"
            "   b 0x2 (int) : min=0 max=1 step=1 default=0 value=0 flags=grabbed, has-min-max\n"
        )
        self.assertEqual([c.block_reason for c in parse_list_ctrls_menus(text).controls], ["disabled", "busy"])


if __name__ == "__main__":
    unittest.main()
