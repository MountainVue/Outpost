"""Moonraker's Unix socket, spoken as an agent.

Moonraker frames each JSON-RPC message on its Unix socket with a trailing ETX
byte (0x03) and does not authenticate socket connections, so an agent on the
same host needs neither a websocket library nor an API key.

A front-end reaches an agent method through ``server.extensions.request``.
Moonraker forwards it here as an ordinary JSON-RPC request and waits for the
reply without a timeout of its own, so every handler must finish or fail in
bounded time; the camera feature's per-command deadlines are what guarantee it.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
from typing import Any, Awaitable, Callable, Optional, Tuple

from . import AGENT_NAME, PROJECT_URL, __version__
from .errors import InvalidParams, MethodNotFound, OutpostError

log = logging.getLogger(__name__)

ETX = b"\x03"
MAX_MESSAGE_BYTES = 4 * 1024 * 1024
REQUEST_TIMEOUT = 10.0

Handler = Callable[[dict], Awaitable[Any]]
Streams = Tuple[asyncio.StreamReader, asyncio.StreamWriter]
Connector = Callable[[], Awaitable[Streams]]


class Dispatcher:
    def __init__(self) -> None:
        self._methods: dict[str, Handler] = {}

    def register(self, name: str, handler: Handler) -> None:
        if name in self._methods:
            raise ValueError(f"Method {name!r} registered twice")
        self._methods[name] = handler

    @property
    def methods(self) -> list[str]:
        return sorted(self._methods)

    async def call(self, method: str, params: Any) -> Any:
        handler = self._methods.get(method)
        if handler is None:
            raise MethodNotFound(method)
        if params is None:
            params = {}
        if not isinstance(params, dict):
            raise InvalidParams("Arguments must be an object")
        return await handler(params)


def unix_connector(path: str) -> Connector:
    async def connect() -> Streams:
        return await asyncio.open_unix_connection(path, limit=MAX_MESSAGE_BYTES)

    return connect


class MoonrakerLink:
    """One agent connection, reconnected for as long as Outpost runs."""

    def __init__(
        self,
        connector: Connector,
        dispatcher: Dispatcher,
        *,
        min_backoff: float = 1.0,
        max_backoff: float = 30.0,
    ) -> None:
        self._connector = connector
        self._dispatcher = dispatcher
        self._min_backoff = min_backoff
        self._max_backoff = max_backoff
        self._writer: Optional[asyncio.StreamWriter] = None
        self._write_lock = asyncio.Lock()
        self._ids = itertools.count(1)
        self._pending: dict[int, asyncio.Future] = {}
        self._tasks: set[asyncio.Task] = set()
        self.connected = asyncio.Event()

    async def run(self) -> None:
        backoff = self._min_backoff
        while True:
            try:
                reader, writer = await self._connector()
            except OSError as exc:
                log.info("Moonraker socket unavailable (%s); retrying in %.0fs", exc, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, self._max_backoff)
                continue
            backoff = self._min_backoff
            try:
                await self._session(reader, writer)
            except (OSError, asyncio.LimitOverrunError, asyncio.TimeoutError, MoonrakerError) as exc:
                log.warning("Moonraker connection lost: %s", exc)
            finally:
                await self._teardown(writer)
            await asyncio.sleep(self._min_backoff)

    async def send_event(self, event: str, data: Any = None) -> None:
        """Broadcast to front-ends as ``notify_agent_event``; dropped while disconnected."""
        if not self.connected.is_set():
            return
        params: dict[str, Any] = {"event": event}
        if data is not None:
            params["data"] = data
        try:
            await self._send({"jsonrpc": "2.0", "method": "connection.send_event", "params": params})
        except OSError as exc:
            log.debug("Event %s not sent: %s", event, exc)

    async def _session(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writer = writer
        reading = asyncio.ensure_future(self._read_loop(reader))
        try:
            identify = asyncio.ensure_future(
                self._request(
                    "server.connection.identify",
                    {
                        "client_name": AGENT_NAME,
                        "version": __version__,
                        "type": "agent",
                        "url": PROJECT_URL,
                    },
                )
            )
            done, _ = await asyncio.wait({reading, identify}, return_when=asyncio.FIRST_COMPLETED)
            if identify not in done:
                identify.cancel()
                await reading
                return
            identify.result()
            log.info("Registered with Moonraker as agent %r", AGENT_NAME)
            self.connected.set()
            await reading
        finally:
            reading.cancel()

    async def _read_loop(self, reader: asyncio.StreamReader) -> None:
        while True:
            try:
                frame = await reader.readuntil(ETX)
            except asyncio.IncompleteReadError:
                return
            try:
                message = json.loads(frame[:-1].decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                log.warning("Discarded an undecodable frame from Moonraker")
                continue
            for item in message if isinstance(message, list) else [message]:
                if isinstance(item, dict):
                    self._handle(item)

    def _handle(self, message: dict) -> None:
        if "method" in message:
            if "id" in message:
                task = asyncio.ensure_future(self._answer(message))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
            return
        future = self._pending.pop(message.get("id"), None)  # type: ignore[arg-type]
        if future is None or future.done():
            return
        if "error" in message:
            future.set_exception(MoonrakerError(message["error"]))
        else:
            future.set_result(message.get("result"))

    async def _answer(self, request: dict) -> None:
        reply: dict[str, Any] = {"jsonrpc": "2.0", "id": request["id"]}
        try:
            result = await self._dispatcher.call(str(request["method"]), request.get("params"))
            # Moonraker reads a null result as a failed call, so a method with
            # nothing to report still has to answer something.
            reply["result"] = "ok" if result is None else result
        except OutpostError as exc:
            reply["error"] = exc.to_jsonrpc()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Method %s failed", request.get("method"))
            reply["error"] = OutpostError("internal", "Internal error").to_jsonrpc()
        try:
            await self._send(reply)
        except OSError as exc:
            log.debug("Reply to %s not sent: %s", request.get("method"), exc)

    async def _request(self, method: str, params: dict) -> Any:
        request_id = next(self._ids)
        future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            await self._send({"jsonrpc": "2.0", "method": method, "params": params, "id": request_id})
            return await asyncio.wait_for(future, REQUEST_TIMEOUT)
        finally:
            self._pending.pop(request_id, None)

    async def _send(self, message: dict) -> None:
        writer = self._writer
        if writer is None:
            raise ConnectionResetError("Not connected to Moonraker")
        payload = json.dumps(message, separators=(",", ":")).encode("utf-8") + ETX
        async with self._write_lock:
            writer.write(payload)
            await writer.drain()

    async def _teardown(self, writer: asyncio.StreamWriter) -> None:
        self.connected.clear()
        self._writer = None
        for future in self._pending.values():
            if not future.done():
                future.set_exception(ConnectionResetError("Moonraker connection closed"))
        self._pending.clear()
        for task in list(self._tasks):
            task.cancel()
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass


class MoonrakerError(Exception):
    def __init__(self, error: Any) -> None:
        super().__init__(error.get("message") if isinstance(error, dict) else str(error))
        self.error = error
