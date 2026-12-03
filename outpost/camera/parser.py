"""Parse ``v4l2-ctl --list-ctrls-menus`` into control descriptors.

The parser reads attributes by name rather than by column, because v4l2-ctl
pads names to a width that varies with the longest control and has reordered
and added attributes between releases. Anything it cannot read is kept as a
diagnostic and makes the affected control non-editable: a write built on
guessed metadata could push a value the driver never advertised.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

CONTROL_LINE = re.compile(
    r"^\s*(?P<name>[A-Za-z0-9_]+)\s+(?P<id>0x[0-9A-Fa-f]+)\s+\((?P<type>[^)]+)\)\s*:\s*(?P<rest>.*?)\s*$"
)
MENU_LINE = re.compile(r"^\s+(?P<value>-?\d+):\s*(?P<label>.*?)\s*$")
SECTION_LINE = re.compile(r"^\s*(?P<title>\S.*\bControls)\s*$")
ATTRIBUTE = re.compile(r"(?:(?<=\s)|^)(?P<key>[a-z_]+)=")

EDITABLE_TYPES = frozenset({"int", "bool", "menu", "intmenu"})
MENU_TYPES = frozenset({"menu", "intmenu"})


@dataclass
class MenuEntry:
    value: int
    label: str


@dataclass
class Control:
    id: int
    name: str
    type: str
    section: Optional[str]
    minimum: Optional[int] = None
    maximum: Optional[int] = None
    step: Optional[int] = None
    default: Optional[int] = None
    value: Optional[int] = None
    raw_value: Optional[str] = None
    flags: list[str] = field(default_factory=list)
    menu: list[MenuEntry] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    @property
    def block_reason(self) -> Optional[str]:
        """Why a write must be refused, or None when the control is editable."""
        if self.problems:
            return "unparsed"
        if self.type not in EDITABLE_TYPES:
            return "unsupported_type"
        if "disabled" in self.flags:
            return "disabled"
        if "read-only" in self.flags:
            return "read_only"
        if "grabbed" in self.flags:
            return "busy"
        if "inactive" in self.flags:
            return "inactive"
        if self.type == "int" and (
            self.minimum is None or self.maximum is None or not self.step or self.step < 0
        ):
            return "incomplete_metadata"
        if self.type in MENU_TYPES and not self.menu:
            return "incomplete_metadata"
        return None


@dataclass
class ParseResult:
    controls: list[Control]
    diagnostics: list[str]


def parse_number(text: str) -> int:
    text = text.strip()
    negative = text.startswith("-")
    digits = text[1:] if negative else text
    if digits.lower().startswith("0x"):
        number = int(digits, 16)
    else:
        number = int(digits, 10)
    return -number if negative else number


def _attributes(rest: str) -> dict[str, str]:
    matches = list(ATTRIBUTE.finditer(rest))
    attributes: dict[str, str] = {}
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(rest)
        attributes[match.group("key")] = rest[match.end() : end].strip()
    return attributes


def _first_token(text: str) -> str:
    return text.split(None, 1)[0] if text else ""


def _parse_control(match: re.Match, section: Optional[str]) -> Control:
    control = Control(
        id=int(match.group("id"), 16),
        name=match.group("name"),
        type=match.group("type").strip(),
        section=section,
    )
    attributes = _attributes(match.group("rest"))
    if "flags" in attributes:
        control.flags = [flag.strip() for flag in attributes.pop("flags").split(",") if flag.strip()]
    if "value" in attributes:
        control.raw_value = attributes["value"]
    if control.type not in EDITABLE_TYPES:
        # Strings, buttons, compound and 64-bit controls are reported for
        # diagnostics only; their values are not needed to refuse a write.
        return control
    for key, target in (
        ("min", "minimum"),
        ("max", "maximum"),
        ("step", "step"),
        ("default", "default"),
        ("value", "value"),
    ):
        if key not in attributes:
            continue
        token = _first_token(attributes[key])
        try:
            setattr(control, target, parse_number(token))
        except ValueError:
            control.problems.append(f"{key}={attributes[key]!r} is not a number")
    if control.type == "bool":
        control.minimum, control.maximum, control.step = 0, 1, 1
    if control.value is None:
        control.problems.append("no current value")
    return control


def parse_list_ctrls_menus(output: str) -> ParseResult:
    controls: list[Control] = []
    diagnostics: list[str] = []
    section: Optional[str] = None
    last: Optional[Control] = None

    for number, line in enumerate(output.splitlines(), start=1):
        line = line.rstrip("\r")
        if not line.strip():
            continue
        control_match = CONTROL_LINE.match(line)
        if control_match:
            last = _parse_control(control_match, section)
            controls.append(last)
            continue
        menu_match = MENU_LINE.match(line)
        if menu_match:
            if last is not None and last.type in MENU_TYPES:
                last.menu.append(
                    MenuEntry(int(menu_match.group("value")), menu_match.group("label"))
                )
            else:
                diagnostics.append(f"line {number}: menu entry without a menu control")
            continue
        section_match = SECTION_LINE.match(line)
        if section_match:
            section = section_match.group("title")
            last = None
            continue
        diagnostics.append(f"line {number}: unrecognised: {line.strip()[:120]}")
        if last is not None and "0x" in line:
            last.problems.append(f"unparsed continuation on line {number}")

    for control in controls:
        if control.type in MENU_TYPES and control.value is not None and control.menu:
            if all(entry.value != control.value for entry in control.menu):
                control.problems.append("current value is not an enumerated menu entry")
    return ParseResult(controls, diagnostics)

