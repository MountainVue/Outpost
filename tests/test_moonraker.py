import asyncio
import json
import socket
import unittest

from outpost.errors import OutpostError
from outpost.moonraker import ETX, Dispatcher, MoonrakerLink


class FakeMoonraker:
    """The server end of a socket pair, speaking Moonraker's ETX framing."""

    def __init__(self, reader, writer):
        self.reader = reader
        self.writer = writer

    async def receive(self):
        frame = await asyncio.wait_for(self.reader.readuntil(ETX), 2)
        return json.loads(frame[:-1])

    async def send(self, message):
        self.writer.write(json.dumps(message).encode() + ETX)
        await self.writer.drain()


class LinkTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.dispatcher = Dispatcher()
        servers: asyncio.Queue = asyncio.Queue()

        async def connect():
            ours, theirs = socket.socketpair()
            server_reader, server_writer = await asyncio.open_connection(sock=theirs)
            await servers.put(FakeMoonraker(server_reader, server_writer))
            self.opened.append(server_writer)
            return await asyncio.open_connection(sock=ours)

        self.servers = servers
        self.opened = []
        self.link = MoonrakerLink(connect, self.dispatcher, min_backoff=0.01)
        self.task = asyncio.ensure_future(self.link.run())
        self.server = await self.accept()

    async def asyncTearDown(self):
        self.task.cancel()
        try:
            await self.task
        except asyncio.CancelledError:
            pass
        for writer in self.opened:
            writer.close()

    async def accept(self):
        server = await asyncio.wait_for(self.servers.get(), 2)
        identify = await server.receive()
        self.assertEqual(identify["method"], "server.connection.identify")
        self.assertEqual(identify["params"]["type"], "agent")
        self.assertEqual(identify["params"]["client_name"], "outpost")
        await server.send({"jsonrpc": "2.0", "id": identify["id"], "result": {"connection_id": 1}})
        await asyncio.wait_for(self.link.connected.wait(), 2)
        return server

    async def test_relayed_request_gets_its_result(self):
        async def echo(params):
            return {"got": params}

        self.dispatcher.register("test.echo", echo)
        await self.server.send({"jsonrpc": "2.0", "method": "test.echo", "params": {"a": 1}, "id": 140234})
        self.assertEqual(
            await self.server.receive(), {"jsonrpc": "2.0", "id": 140234, "result": {"got": {"a": 1}}}
        )

    async def test_omitted_params_and_null_results(self):
        async def nothing(params):
            self.assertEqual(params, {})

        self.dispatcher.register("test.nothing", nothing)
        await self.server.send({"jsonrpc": "2.0", "method": "test.nothing", "id": 7})
        self.assertEqual((await self.server.receive())["result"], "ok")

    async def test_typed_errors_and_unknown_methods(self):
        async def refuse(params):
            raise OutpostError("inactive", "no", control="focus_absolute")

        self.dispatcher.register("test.refuse", refuse)
        await self.server.send({"jsonrpc": "2.0", "method": "test.refuse", "id": 1})
        error = (await self.server.receive())["error"]
        self.assertEqual(error["data"], {"reason": "inactive", "details": {"control": "focus_absolute"}})

        await self.server.send({"jsonrpc": "2.0", "method": "test.missing", "id": 2})
        self.assertEqual((await self.server.receive())["error"]["data"]["reason"], "method_not_found")

        await self.server.send({"jsonrpc": "2.0", "method": "test.refuse", "params": [1], "id": 3})
        self.assertEqual((await self.server.receive())["error"]["data"]["reason"], "invalid_params")

    async def test_unexpected_exceptions_do_not_leak(self):
        async def crash(params):
            raise RuntimeError("secret path /home/x")

        self.dispatcher.register("test.crash", crash)
        with self.assertLogs("outpost.moonraker", "ERROR"):
            await self.server.send({"jsonrpc": "2.0", "method": "test.crash", "id": 1})
            error = (await self.server.receive())["error"]
        self.assertEqual(error["data"]["reason"], "internal")
        self.assertNotIn("secret", json.dumps(error))

    async def test_events(self):
        await self.link.send_event("camera.devices_changed", {"devices": []})
        self.assertEqual(
            await self.server.receive(),
            {
                "jsonrpc": "2.0",
                "method": "connection.send_event",
                "params": {"event": "camera.devices_changed", "data": {"devices": []}},
            },
        )

    async def test_reconnects_after_moonraker_restarts(self):
        self.server.writer.close()
        self.server = await self.accept()
        await self.server.send({"jsonrpc": "2.0", "method": "outpost.nope", "id": 9})
        self.assertEqual((await self.server.receive())["id"], 9)


if __name__ == "__main__":
    unittest.main()
