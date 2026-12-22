"""The channel against a local Socket.IO server that speaks Photon's subscribe/delivery protocol."""

from __future__ import annotations

import asyncio
import socket
from typing import Any

import socketio
from aiohttp import web

from nanobot.bus.queue import MessageBus
from nanobot.channels.photon.runtime import PhotonChannel
from tests.test_photon_channel import STARTER, FakePhoton, received

PROJECT = "pho_prj_test"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class FakePhotonStream:
    def __init__(self) -> None:
        self.server = socketio.AsyncServer(async_mode="aiohttp")
        self.app = web.Application()
        self.server.attach(self.app, socketio_path=f"/v1/projects/{PROJECT}/events/ws")
        self.subscriptions: list[dict[str, Any]] = []
        self.auth_headers: list[str] = []
        self.subscribed = asyncio.Event()

        @self.server.event
        async def connect(sid: str, environ: dict[str, Any]) -> bool:
            self.auth_headers.append(environ.get("HTTP_AUTHORIZATION", ""))
            return environ.get("HTTP_AUTHORIZATION") == "Bearer test-key"

        @self.server.on("subscribe")
        async def subscribe(sid: str, data: dict[str, Any]) -> dict[str, Any]:
            self.subscriptions.append(data)
            self.subscribed.set()
            return {"ok": True, "apiVersion": data["apiVersion"], "startSeq": data["startSeq"] or 100}

    async def start(self, port: int) -> web.AppRunner:
        runner = web.AppRunner(self.app)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", port).start()
        return runner


async def run_channel(port: int) -> tuple[PhotonChannel, MessageBus, asyncio.Task[None]]:
    bus = MessageBus()
    channel = PhotonChannel({**STARTER, "apiUrl": f"http://127.0.0.1:{port}"}, bus)
    task = asyncio.create_task(channel.start())
    for _ in range(100):
        if channel._photon is not None:
            break
        await asyncio.sleep(0.02)
    channel._photon = FakePhoton()  # type: ignore[assignment]
    return channel, bus, task


async def test_subscribe_deliver_and_resume_from_saved_cursor() -> None:
    port = free_port()
    stream = FakePhotonStream()
    runner = await stream.start(port)
    try:
        channel, bus, task = await run_channel(port)
        await asyncio.wait_for(stream.subscribed.wait(), 5)
        assert stream.auth_headers[-1] == "Bearer test-key"
        assert stream.subscriptions[-1] == {"startSeq": 0, "apiVersion": "2026-07-01"}

        await stream.server.emit("delivery", (received("hello"), {"seq": 101}))
        inbound = await asyncio.wait_for(bus.consume_inbound(), 5)
        assert inbound.content == "hello"
        for _ in range(50):
            if channel._cursor == 101:
                break
            await asyncio.sleep(0.02)
        assert channel._cursor == 101

        # A replay of an older seq is dropped.
        await stream.server.emit("delivery", (received("old", message_id="pho_msg_0"), {"seq": 100}))
        await asyncio.sleep(0.2)
        assert bus.inbound_size == 0

        await channel.stop()
        await asyncio.wait_for(task, 5)

        stream.subscribed.clear()
        channel2, _, task2 = await run_channel(port)
        await asyncio.wait_for(stream.subscribed.wait(), 5)
        assert stream.subscriptions[-1]["startSeq"] == 101
        await channel2.stop()
        await asyncio.wait_for(task2, 5)
    finally:
        await runner.cleanup()
