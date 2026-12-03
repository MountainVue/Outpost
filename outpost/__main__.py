from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import time
import uuid

from . import AGENT_NAME, PROTOCOL_VERSION, __version__
from .camera import CameraFeature
from .camera.devices import SysfsProbe
from .camera.runner import V4l2Runner
from .moonraker import Dispatcher, MoonrakerLink, unix_connector

DEFAULT_SOCKET = "~/printer_data/comms/moonraker.sock"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="outpost", description=__doc__)
    parser.add_argument(
        "--socket",
        default=os.environ.get("OUTPOST_MOONRAKER_SOCKET", DEFAULT_SOCKET),
        help="Moonraker's Unix socket (default: %(default)s)",
    )
    parser.add_argument("--v4l2-ctl", default="v4l2-ctl", help="v4l2-ctl executable")
    parser.add_argument("--verbose", action="store_true")
    return parser.parse_args(argv)


async def serve(args: argparse.Namespace) -> None:
    dispatcher = Dispatcher()
    link = MoonrakerLink(unix_connector(os.path.expanduser(args.socket)), dispatcher)
    camera = CameraFeature(V4l2Runner(args.v4l2_ctl), SysfsProbe(), link.send_event)
    features = [camera]
    instance = uuid.uuid4().hex
    started_at = time.time()

    async def info(params: dict) -> dict:
        return {
            "name": AGENT_NAME,
            "version": __version__,
            "protocol": PROTOCOL_VERSION,
            "instance": instance,
            "started_at": started_at,
            "features": [feature.name for feature in features],
            "methods": dispatcher.methods,
        }

    dispatcher.register("outpost.info", info)
    for feature in features:
        feature.register(dispatcher)
        await feature.start()

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(signum, stop.set)
        except (NotImplementedError, RuntimeError):
            pass

    running = asyncio.ensure_future(link.run())
    await stop.wait()
    running.cancel()
    for feature in features:
        await feature.stop()


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )
    asyncio.run(serve(args))


if __name__ == "__main__":
    main()
