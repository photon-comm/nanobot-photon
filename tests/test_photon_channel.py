"""Unit tests for the Photon channel. Run inside an environment with nanobot-ai installed and
this package linked at nanobot/channels/photon (see README, "Develop")."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from pathlib import Path
from photon_api import ApiError

from nanobot.bus.delivery import DeliveryRejectedError
from nanobot.bus.events import OutboundMessage
from nanobot.bus.queue import MessageBus
from nanobot.channels.photon.runtime import (
    PhotonChannel,
    extract_parts,
    normalize_handle,
    parse_handles,
)
from nanobot.channels.registry import discover_plugins

STARTER = json.loads((Path(__file__).parents[1] / "docker/config.json").read_text())["channels"]["photon"]
OWNER = "+15551234567"
STRANGER = "+15557654321"
AGENT = "pho_usr_agent"


class FakeProjects:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.read: list[dict[str, Any]] = []
        self.typing: list[dict[str, Any]] = []
        self.events: list[str] = []
        self.fail_with: Exception | None = None

    async def send_message(self, input: Any) -> None:
        await asyncio.sleep(0)
        if self.fail_with:
            raise self.fail_with
        dumped = input.model_dump(mode="json", by_alias=True, exclude_unset=True)
        content_type = dumped["body"]["content"]["type"]
        if content_type == "message.read":
            self.read.append(dumped)
            self.events.append("read")
        elif content_type == "typing":
            self.typing.append(dumped)
            self.events.append("typing")
        else:
            self.sent.append(dumped)
            self.events.append(content_type)

    async def mark_space_read(self, input: Any) -> None:
        await asyncio.sleep(0)
        if self.fail_with:
            raise self.fail_with
        self.read.append(input.model_dump(mode="json", by_alias=True, exclude_unset=True))
        self.events.append("read")


class FakePhoton:
    def __init__(self) -> None:
        self.projects = FakeProjects()


def make_channel(**config: Any) -> tuple[PhotonChannel, MessageBus, FakePhoton]:
    bus = MessageBus()
    channel = PhotonChannel({**STARTER, **config}, bus)
    fake = FakePhoton()
    channel._photon = fake  # type: ignore[assignment]
    from nanobot.channels.photon.runtime import _SpaceStore
    from nanobot.config.paths import get_runtime_subdir

    channel._state_dir = get_runtime_subdir("photon")
    channel._spaces = _SpaceStore(channel._state_dir / "spaces.json")
    return channel, bus, fake


def received(
    text: str, *, sender: str = OWNER, kind: str = "human", message_id: str = "pho_msg_1",
    platform: str = "imessage",
) -> dict[str, Any]:
    return {
        "id": "evt_1",
        "apiVersion": STARTER["apiVersion"],
        "type": "message.received",
        "data": {
            "object": {
                "id": message_id,
                "platform": platform,
                "status": "received",
                "content": {"type": "text", "format": "plain", "text": text},
                "space": {"id": "pho_spc_1", "kind": "direct", "participantIds": [AGENT, "pho_usr_peer"]},
                "sentBy": {"id": "pho_usr_peer", "kind": kind, "handle": sender, "platform": platform},
                "receivedBy": {"id": AGENT, "kind": "agent", "handle": "+15550000000", "platform": platform},
            }
        },
    }


TYPING = {
    "path": {"id": "pho_prj_test"},
    "headers": {"Idempotency-Key": "typing:pho_msg_1"},
    "body": {"spaceId": "pho_spc_1", "senderId": AGENT, "content": {"type": "typing", "active": True}},
}


def test_plugin_is_discovered() -> None:
    plugins = discover_plugins({"photon"})
    assert "photon" in plugins
    assert plugins["photon"].load_channel_class() is PhotonChannel


def test_parse_handles() -> None:
    assert parse_handles("") == []
    assert parse_handles("+1555, a@b.com ,") == ["+1555", "a@b.com"]
    assert parse_handles('["+1555","+1666"]') == ["+1555", "+1666"]


def test_normalize_handle() -> None:
    assert normalize_handle("+1 (555) 123-4567") == "+15551234567"
    assert normalize_handle("Me@Example.COM") == "me@example.com"


def test_extract_parts_group_and_skips() -> None:
    texts, files = extract_parts({
        "type": "group",
        "parts": [
            {"type": "text", "format": "plain", "text": "look"},
            {"type": "attachment", "attachmentId": "att_1"},
            {"type": "voice", "attachmentId": "att_2"},
        ],
    })
    assert texts == ["look"]
    assert files == [("attachment", "att_1"), ("voice", "att_2")]
    assert extract_parts({"type": "reaction", "reaction": "👍"}) == ([], [])


def test_owner_allowed_stranger_not() -> None:
    channel, _, _ = make_channel()
    assert channel.is_allowed("+1 555 123 4567")
    assert not channel.is_allowed(STRANGER)


async def test_owner_message_reaches_agent_and_is_acknowledged() -> None:
    channel, bus, fake = make_channel()
    await channel._handle_event(received("hi"))
    inbound = await asyncio.wait_for(bus.consume_inbound(), 1)
    assert inbound.channel == "photon"
    assert inbound.chat_id == "pho_spc_1"
    assert inbound.content == "hi"
    assert inbound.metadata["message_id"] == "pho_msg_1"
    assert fake.projects.read == [
        {"path": {"id": "pho_prj_test", "spaceId": "pho_spc_1"}, "headers": {"Idempotency-Key": "read:pho_msg_1"}},
    ]
    assert fake.projects.typing == [TYPING]


async def test_typing_is_sent_before_agent_can_reply() -> None:
    channel, bus, fake = make_channel()

    async def instant_reply() -> None:
        inbound = await bus.consume_inbound()
        await channel.send(
            OutboundMessage(
                channel="photon", chat_id=inbound.chat_id, content="provider quota exceeded",
                metadata=inbound.metadata,
            )
        )

    consumer = asyncio.create_task(instant_reply())
    try:
        await channel._handle_event(received("hi"))
        await asyncio.wait_for(consumer, 1)
    finally:
        if not consumer.done():
            consumer.cancel()
    assert fake.projects.events == ["read", "typing", "text"]


async def test_sms_message_gets_a_message_read_receipt() -> None:
    channel, bus, fake = make_channel()
    await channel._handle_event(received("hi", platform="sms"))
    await asyncio.wait_for(bus.consume_inbound(), 1)
    assert fake.projects.read == [{
        "path": {"id": "pho_prj_test"},
        "headers": {"Idempotency-Key": "read:pho_msg_1"},
        "body": {
            "spaceId": "pho_spc_1", "senderId": AGENT,
            "content": {"type": "message.read"}, "parentMessageId": "pho_msg_1",
        },
    }]
    assert fake.projects.typing == [TYPING]


@pytest.mark.parametrize("platform", ["imessage", "sms"])
async def test_unsupported_read_receipt_and_typing_are_skipped(platform: str) -> None:
    channel, bus, fake = make_channel()
    fake.projects.fail_with = ApiError(
        "unavailable", status=422, headers={}, body={"code": "OPERATION_UNAVAILABLE"}, raw_body="",
        operation_id="markSpaceRead", request_id="req_2",
    )
    await channel._handle_event(received("hi", platform=platform))
    inbound = await asyncio.wait_for(bus.consume_inbound(), 1)
    assert inbound.content == "hi"
    assert fake.projects.read == []
    assert fake.projects.typing == []


async def test_agent_and_self_messages_are_ignored() -> None:
    channel, bus, fake = make_channel()
    await channel._handle_event(received("echo", kind="agent"))
    assert bus.inbound_size == 0
    assert fake.projects.read == []


async def test_stranger_gets_pairing_code_and_no_receipt() -> None:
    channel, bus, fake = make_channel()
    await channel._handle_event(received("let me in", sender=STRANGER, message_id="pho_msg_2"))
    assert bus.inbound_size == 0
    assert fake.projects.read == []
    assert fake.projects.typing == []
    assert len(fake.projects.sent) == 1
    assert fake.projects.sent[0]["body"]["senderId"] == AGENT


async def test_reply_uses_space_agent_and_stable_key() -> None:
    channel, _, fake = make_channel()
    await channel._handle_event(received("hi"))
    reply = OutboundMessage(
        channel="photon", chat_id="pho_spc_1", content="hello there",
        metadata={"message_id": "pho_msg_1", "photon": {"space_id": "pho_spc_1", "agent_id": AGENT}},
    )
    await channel.send(reply)
    await channel.send(reply)  # a retry of the same envelope
    first, second = fake.projects.sent
    assert first["headers"]["Idempotency-Key"] == second["headers"]["Idempotency-Key"]
    assert first["headers"]["Idempotency-Key"].startswith("reply:pho_msg_1:")
    assert first["body"] == {
        "spaceId": "pho_spc_1", "senderId": AGENT,
        "content": {"type": "text", "format": "plain", "text": "hello there"},
    }


async def test_proactive_message_finds_agent_from_store() -> None:
    channel, _, fake = make_channel()
    await channel._handle_event(received("hi"))
    await channel.send(OutboundMessage(channel="photon", chat_id="pho_spc_1", content="reminder"))
    assert fake.projects.sent[-1]["body"]["senderId"] == AGENT


async def test_unknown_space_and_4xx_are_rejected_not_retried() -> None:
    channel, _, fake = make_channel()
    with pytest.raises(DeliveryRejectedError):
        await channel.send(OutboundMessage(channel="photon", chat_id="pho_spc_unknown", content="x"))
    await channel._handle_event(received("hi"))
    fake.projects.fail_with = ApiError(
        "nope", status=422, headers={}, body={}, raw_body="", operation_id="sendMessage", request_id="req_1",
    )
    with pytest.raises(DeliveryRejectedError) as raised:
        await channel.send(OutboundMessage(channel="photon", chat_id="pho_spc_1", content="x"))
    assert not channel.should_retry_send_error(raised.value)


def test_allowed_senders_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PHOTON_ALLOWED_USERS", "")
    monkeypatch.setenv("ALLOWED_SENDERS", "me@example.com, +15559990000")
    channel, _, _ = make_channel()
    assert channel.is_allowed("ME@example.com")
    assert channel.is_allowed("+15559990000")
    assert not channel.is_allowed(OWNER)


def test_pairing_cli_approves_a_code(capsys: pytest.CaptureFixture[str], home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from nanobot.channels.photon.pairing_cli import main
    from nanobot.pairing import store

    monkeypatch.setenv("HOME", str(home))
    (home / ".nanobot").mkdir()
    from nanobot.config.loader import set_config_path

    set_config_path(home / ".nanobot" / "config.json")
    code = store.generate_code("photon", STRANGER)
    assert main(["approve", code.lower()]) == 0
    assert store.is_approved("photon", STRANGER)
    assert "Approved" in capsys.readouterr().out
