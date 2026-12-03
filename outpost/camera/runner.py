"""Runs ``v4l2-ctl`` with an argument vector, a deadline, and bounded output.

No shell is involved at any point, so a control name or device path can never
be interpreted as syntax. Callers still pass only values Outpost enumerated
itself; this module re-checks the shape of both as a second line.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import Sequence

from ..errors import OutpostError
from .devices import VIDEO_NODE

CONTROL_NAME = re.compile(r"^[A-Za-z0-9_]{1,64}$")
MAX_OUTPUT = 256 * 1024
DEFAULT_TIMEOUT = 5.0


@dataclass
class Completed:
    returncode: int
    stdout: str
    stderr: str


class V4l2Runner:
    def __init__(self, executable: str = "v4l2-ctl", concurrency: int = 4, timeout: float = DEFAULT_TIMEOUT) -> None:
        self.executable = executable
        self.timeout = timeout
        self._slots = asyncio.Semaphore(concurrency)

    async def run(self, node: str, args: Sequence[str]) -> Completed:
        if not VIDEO_NODE.match(node):
            raise OutpostError("invalid_device", "Refusing a device path Outpost did not enumerate")
        argv = [self.executable, "-d", node, *args]
        async with self._slots:
            try:
                process = await asyncio.create_subprocess_exec(
                    *argv,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env={"LC_ALL": "C", "PATH": "/usr/local/bin:/usr/bin:/bin"},
                )
            except FileNotFoundError:
                raise OutpostError("tool_missing", "v4l2-ctl is not installed (package v4l-utils)") from None
            except PermissionError:
                raise OutpostError("permission_denied", "v4l2-ctl could not be started") from None
            try:
                stdout, stderr = await asyncio.wait_for(process.communicate(), self.timeout)
            except asyncio.TimeoutError:
                _kill(process)
                await process.wait()
                raise OutpostError("timeout", "The camera did not answer in time", node=node) from None
            except asyncio.CancelledError:
                _kill(process)
                raise
        if len(stdout) > MAX_OUTPUT or len(stderr) > MAX_OUTPUT:
            raise OutpostError("malformed_output", "v4l2-ctl produced more output than any camera should")
        return Completed(
            process.returncode or 0,
            stdout.decode("utf-8", "replace"),
            stderr.decode("utf-8", "replace"),
        )

    async def list_controls(self, node: str) -> str:
        return self._checked(await self.run(node, ["--list-ctrls-menus"]), node)

    async def info(self, node: str) -> str:
        return self._checked(await self.run(node, ["--info"]), node)

    async def set_control(self, node: str, name: str, value: int) -> None:
        if not CONTROL_NAME.match(name) or isinstance(value, bool) or not isinstance(value, int):
            raise OutpostError("invalid_params", "Refusing a malformed control write")
        self._checked(await self.run(node, [f"--set-ctrl={name}={value}"]), node)

    def _checked(self, completed: Completed, node: str) -> str:
        if completed.returncode == 0 and not _write_failed(completed.stderr):
            return completed.stdout
        raise classify_failure(completed.stderr or completed.stdout, node)


def _write_failed(stderr: str) -> bool:
    # v4l2-ctl exits 0 after some VIDIOC_S_EXT_CTRLS failures and only reports
    # them on stderr.
    return "VIDIOC_S_EXT_CTRLS" in stderr or "VIDIOC_S_CTRL" in stderr


def classify_failure(text: str, node: str) -> OutpostError:
    lowered = text.lower()
    detail = text.strip().splitlines()[-1][:200] if text.strip() else ""
    if "cannot open device" in lowered:
        if "permission denied" in lowered:
            return OutpostError(
                "permission_denied", "Outpost's user cannot open the camera; add it to the video group", node=node
            )
        return OutpostError("device_missing", "The camera is not connected", node=node)
    if "no such device" in lowered:
        return OutpostError("device_missing", "The camera is not connected", node=node)
    if "resource busy" in lowered:
        return OutpostError("busy", "The camera is busy", node=node)
    # Once the device is open, EACCES means the control refused the write (UVC
    # answers it for a control made inactive by an auto mode), not that the
    # account lacks access.
    if any(marker in lowered for marker in ("permission denied", "invalid argument", "out of range", "input/output error")):
        return OutpostError("driver_rejected", "The driver rejected the value", node=node, detail=detail)
    return OutpostError("tool_failed", "v4l2-ctl failed", node=node, detail=detail)


def _kill(process: asyncio.subprocess.Process) -> None:
    if process.returncode is None:
        try:
            process.kill()
        except ProcessLookupError:
            pass
