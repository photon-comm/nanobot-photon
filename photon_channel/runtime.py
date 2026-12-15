"""nanobot channel for Photon: receive over Photon's event stream, reply with the Photon API.

Photon delivers ``message.received`` events over a Socket.IO stream, so the gateway
needs no public URL. Replies, read receipts, typing and attachments go through the
``photonhq-api`` client with the project API key.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import mimetypes
import os
import re
import uuid
from pathlib import Path
from typing import Any, cast

import socketio
from photon_api import ApiError, AsyncPhoton, PhotonError, UploadFile
from photon_api.rpc_generated import (
    DownloadAttachmentInput,
    MarkSpaceReadInput,
    SendMessageInput,
    UploadAttachmentInput,
)
from pydantic import Field

from nanobot.agent.tools.context import current_request_context
from nanobot.bus.delivery import ChannelNotReadyError, DeliveryRejectedError
from nanobot.bus.events import OutboundMessage
from nanobot.bus.queue import MessageBus
from nanobot.channels.base import BaseChannel
from nanobot.config.paths import get_media_dir, get_runtime_subdir
from nanobot.config_base import Base
from nanobot.events import ContextCompactionEvent
from nanobot.providers.openai_compat_provider import OpenAICompatProvider
from nanobot.utils.helpers import safe_filename, split_message

API_VERSION = "2026-07-01"
DEFAULT_API_URL = "https://api.photon.codes"
USER_AGENT = "nanobot-photon/0.1.0"
MAX_SESSION_ID_CHARS = 256


_GATEWAY_BASE_RE = re.compile(r"/v1/projects/[^/]+/ai/v1$")


def _is_photon_gateway_provider(provider: Any) -> bool:
    """Return True only when ``provider`` targets Photon AI Gateway (never OpenRouter)."""
    spec_name = getattr(getattr(provider, "_spec", None), "name", None)
    if spec_name == "openrouter":
        return False
    if spec_name not in (None, "custom"):
        return False
    base = (
        getattr(provider, "_effective_base", None) or getattr(provider, "api_base", None) or ""
    ).rstrip("/")
    if not base:
        return False
    gateway_env = (os.environ.get("NANOBOT_API_BASE") or "").strip().rstrip("/")
    if gateway_env and base == gateway_env:
        return True
    return bool(_GATEWAY_BASE_RE.search(base))


def _install_provider_context_patch() -> None:
    """Attach Photon conversation ``session_id`` on gateway turns only."""
    if getattr(OpenAICompatProvider, "_photon_context_patched", False):
        return

    orig_build_kwargs = OpenAICompatProvider._build_kwargs

    def _photon_build_kwargs(self: Any, *args: Any, **kwargs_in: Any) -> dict[str, Any]:
        built = orig_build_kwargs(self, *args, **kwargs_in)
        if not _is_photon_gateway_provider(self):
            return built
        ctx = current_request_context()
        if ctx is not None and ctx.channel == "photon":
            raw_session = ctx.session_key or (f"photon:{ctx.chat_id}" if ctx.chat_id else "")
            session_id = raw_session[:MAX_SESSION_ID_CHARS]
            if session_id:
                extra_body = dict(built.get("extra_body") or {})
                extra_body.setdefault("session_id", session_id)
                built["extra_body"] = extra_body
        return built

    OpenAICompatProvider._build_kwargs = _photon_build_kwargs  # type: ignore[method-assign]
    OpenAICompatProvider._photon_context_patched = True  # type: ignore[attr-defined]


_install_provider_context_patch()

QUEUE_LIMIT = 128
SUBSCRIBE_TIMEOUT_S = 10.0
HANDLER_ATTEMPTS = 3
MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024

# Content types that carry something for the agent. Reactions, edits, deletions,
# read receipts and typing updates arrive as message.received too, and are skipped.
_TEXT_TYPES = frozenset({"text"})
_FILE_TYPES = frozenset({"attachment", "voice"})

# 4xx answers that can succeed later; any other 4xx will fail again on retry.
_RETRYABLE_CLIENT_STATUSES = frozenset({408, 409, 425, 429})


class PhotonConfig(Base):
    """Photon channel configuration. Empty credentials fall back to the environment."""

    enabled: bool = False
    project_id: str = ""
    api_key: str = ""
    api_url: str = ""
    allow_from: list[str] = Field(default_factory=list)
    # Empty means every platform the project delivers.
    platforms: list[str] = Field(default_factory=list)
    # iMessage shows parentMessageId as an inline thread reply, which reads oddly
    # for a normal back-and-forth, so replies go to the conversation by default.
    reply_in_thread: bool = False
    read_receipts: bool = True
    typing: bool = True
    max_message_chars: int = 4000


def parse_handles(raw: str | None) -> list[str]:
    """Read PHOTON_ALLOWED_USERS: CSV, a single handle, or a JSON array."""
    if not raw:
        return []
    text = raw.strip()
    if text.startswith("["):
        with contextlib.suppress(ValueError):
            value = json.loads(text)
            if isinstance(value, list):
                return [str(item).strip() for item in cast(list[Any], value) if str(item).strip()]
    return [part.strip() for part in text.split(",") if part.strip()]


def normalize_handle(handle: str) -> str:
    """Compare phone numbers by digits and a leading plus, and emails without case."""
    value = handle.strip()
    if "@" in value:
        return value.casefold()
    digits = re.sub(r"[^\d+]", "", value)
    return digits or value


def extract_parts(content: dict[str, Any] | None) -> tuple[list[str], list[tuple[str, str]]]:
    """Return the text pieces and (kind, attachmentId) files in a message's content."""
    texts: list[str] = []
    files: list[tuple[str, str]] = []
    if not content:
        return texts, files
    kind = content.get("type")
    if kind == "group":
        for part in cast(list[Any], content.get("parts") or []):
            if isinstance(part, dict):
                part_texts, part_files = extract_parts(cast(dict[str, Any], part))
                texts.extend(part_texts)
                files.extend(part_files)
    elif kind in _TEXT_TYPES:
        text = content.get("text")
        if isinstance(text, str) and text.strip():
            texts.append(text)
    elif kind in _FILE_TYPES:
        attachment_id = content.get("attachmentId")
        if isinstance(attachment_id, str) and attachment_id:
            files.append((str(kind), attachment_id))
    return texts, files


class _SpaceStore:
    """Which Agent answers in each Space, kept on disk so cron replies survive restarts."""

    def __init__(self, path: Path):
        self._path = path
        self._spaces: dict[str, dict[str, str]] = {}
        with contextlib.suppress(FileNotFoundError, ValueError, OSError):
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self._spaces = {
                    str(k): {str(a): str(b) for a, b in cast(dict[str, Any], v).items()}
                    for k, v in cast(dict[str, Any], data).items()
                    if isinstance(v, dict)
                }

    def get(self, space_id: str) -> dict[str, str] | None:
        return self._spaces.get(space_id)

    def remember(self, space_id: str, agent_id: str, platform: str) -> None:
        entry = {"agentId": agent_id, "platform": platform}
        if self._spaces.get(space_id) == entry:
            return
        self._spaces[space_id] = entry
        temporary = self._path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self._spaces, indent=2), encoding="utf-8")
        temporary.replace(self._path)


class PhotonChannel(BaseChannel):
    """Photon channel: event stream in, Photon API out."""

    name = "photon"
    display_name = "Photon"

    @classmethod
    def default_config(cls) -> dict[str, Any]:
        return PhotonConfig().model_dump(by_alias=True)

    def __init__(self, config: Any, bus: MessageBus, **kwargs: Any):
        if isinstance(config, dict):
            config = PhotonConfig.model_validate(config)
        super().__init__(config, bus, **kwargs)
        self.config: PhotonConfig = config
        self._project_id = config.project_id or os.environ.get("PHOTON_PROJECT_ID", "")
        self._api_key = config.api_key or os.environ.get("PHOTON_API_KEY", "")
        self._api_url = (
            config.api_url or os.environ.get("PHOTON_API_URL") or DEFAULT_API_URL
        ).rstrip("/")
        # Photon's API root has no /v1; tolerate one pasted by hand.
        if self._api_url.endswith("/v1"):
            self._api_url = self._api_url[: -len("/v1")]
        # PHOTON_ALLOWED_USERS is the paired owner Photon writes on a shared line;
        # ALLOWED_SENDERS is set by hand, for dedicated lines and SMS.
        owners = [
            *parse_handles(os.environ.get("PHOTON_ALLOWED_USERS")),
            *parse_handles(os.environ.get("ALLOWED_SENDERS")),
        ]
        self._allowed = {normalize_handle(h) for h in [*config.allow_from, *owners] if h != "*"}
        self._allow_everyone = "*" in config.allow_from
        self._platforms = {p.strip().lower() for p in config.platforms if p.strip()}

        self._photon: AsyncPhoton | None = None
        self._sio: socketio.AsyncClient | None = None
        self._queue: asyncio.Queue[tuple[dict[str, Any], int]] = asyncio.Queue(maxsize=QUEUE_LIMIT)
        self._worker: asyncio.Task[None] | None = None
        self._restart_task: asyncio.Task[None] | None = None
        self._stopped = asyncio.Event()
        self._cursor = 0
        self._last_queued = 0
        self._state_dir: Path | None = None
        self._spaces: _SpaceStore | None = None

    # ── lifecycle ────────────────────────────────────────────────────────────

    def progress_transport_defaults(self) -> tuple[bool, bool] | None:
        # A text thread is not a log: no "thinking…" or tool-call messages by default.
        return (False, False)

    def start_error_message(self, error: Exception) -> str | None:
        if isinstance(error, _MissingCredentials):
            return str(error)
        return None

    async def start(self) -> None:
        if not self._project_id or not self._api_key:
            raise _MissingCredentials(
                "Photon needs PHOTON_PROJECT_ID and PHOTON_API_KEY (a project API key)."
            )
        state_dir = get_runtime_subdir("photon") / safe_filename(self._project_id)
        state_dir.mkdir(parents=True, exist_ok=True)
        self._state_dir = state_dir
        self._spaces = _SpaceStore(state_dir / "spaces.json")
        self._cursor = self._read_cursor()
        self._last_queued = self._cursor
        if not self._allowed and not self._allow_everyone:
            self.logger.warning(
                "No allowed senders: anyone who messages the agent gets a pairing code. "
                "Set ALLOWED_SENDERS to your phone number or email, or approve codes "
                "with `nanobot-pairing approve <CODE>` in the container."
            )

        self._photon = AsyncPhoton(
            base_url=self._api_url,
            headers={"Authorization": f"Bearer {self._api_key}", "Photon-Version": API_VERSION},
            user_agent=USER_AGENT,
        )
        self._sio = self._new_socket()
        self._stopped.clear()
        self._running = True
        self._worker = asyncio.create_task(self._work(), name="photon-deliveries")
        try:
            await self._connect()
            self.logger.info("Connected to Photon project {} (cursor {})", self._project_id, self._cursor)
            await self._stopped.wait()
        finally:
            self._running = False

    async def stop(self) -> None:
        self._running = False
        self._stopped.set()
        for task in (self._restart_task, self._worker):
            if task and task is not asyncio.current_task():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        self._restart_task = self._worker = None
        if self._sio is not None:
            with contextlib.suppress(Exception):
                await self._sio.shutdown()
            self._sio = None
        if self._photon is not None:
            with contextlib.suppress(Exception):
                await self._photon.close()
            self._photon = None

    # ── event stream ─────────────────────────────────────────────────────────

    def _new_socket(self) -> socketio.AsyncClient:
        sio = socketio.AsyncClient(reconnection=True, logger=False, engineio_logger=False)

        @sio.event
        async def connect() -> None:  # pyright: ignore[reportUnusedFunction]
            # Subscribe once on every connection, first thing, from the saved cursor.
            acknowledged = asyncio.Event()
            failure: list[str] = []

            def on_subscribe(result: dict[str, Any]) -> None:
                if not result.get("ok"):
                    failure.append(str((result.get("error") or {}).get("code") or "unknown"))
                elif result.get("apiVersion") not in (None, API_VERSION):
                    failure.append(f"apiVersion {result.get('apiVersion')}")
                else:
                    start_seq = int(result.get("startSeq") or 0)
                    if self._cursor == 0 and start_seq > 0:
                        # First run: the acknowledged position is the first checkpoint.
                        self._save_cursor(start_seq)
                        self._last_queued = max(self._last_queued, start_seq)
                acknowledged.set()

            await sio.emit(
                "subscribe", {"startSeq": self._cursor, "apiVersion": API_VERSION},
                callback=on_subscribe,
            )
            try:
                await asyncio.wait_for(acknowledged.wait(), timeout=SUBSCRIBE_TIMEOUT_S)
            except TimeoutError:
                self.logger.error("Photon subscribe timed out; reconnecting from the saved cursor")
                self._schedule_restart()
                return
            if failure:
                self.logger.error("Photon refused the subscription: {}", failure[0])
                self._schedule_restart()

        @sio.event
        async def disconnect(reason: Any = None) -> None:  # pyright: ignore[reportUnusedFunction]
            self.logger.warning("Photon stream disconnected ({}); Socket.IO will reconnect", reason)

        @sio.event
        async def connect_error(data: Any) -> None:  # pyright: ignore[reportUnusedFunction]
            # A bad key and a key for another project look the same here.
            self.logger.error("Photon stream refused the connection: {}", data)

        @sio.on("delivery")
        async def delivery(event: dict[str, Any], metadata: dict[str, Any]) -> None:  # pyright: ignore[reportUnusedFunction]
            seq = int(metadata.get("seq") or 0)
            if seq <= self._last_queued:
                return  # replayed after a reconnect
            try:
                self._queue.put_nowait((event, seq))
                self._last_queued = seq
            except asyncio.QueueFull:
                self.logger.error("Photon delivery queue full; resubscribing from the saved cursor")
                self._schedule_restart()

        @sio.on("delivery_error")
        async def delivery_error(error: Any) -> None:  # pyright: ignore[reportUnusedFunction]
            self.logger.error("Photon delivery error: {}", error)

        return sio

    async def _connect(self) -> None:
        assert self._sio is not None
        await self._sio.connect(
            self._api_url,
            socketio_path=f"/v1/projects/{self._project_id}/events/ws",
            transports=["websocket"],
            headers={"Authorization": f"Bearer {self._api_key}"},
            wait_timeout=20,
            retry=True,
        )

    def _schedule_restart(self) -> None:
        if self._restart_task is None or self._restart_task.done():
            self._restart_task = asyncio.create_task(self._restart(), name="photon-resubscribe")

    async def _restart(self) -> None:
        """Drop queued work and resubscribe from the last saved cursor."""
        while not self._queue.empty():
            self._queue.get_nowait()
        self._last_queued = self._cursor
        if self._sio is not None:
            with contextlib.suppress(Exception):
                await self._sio.disconnect()
        await asyncio.sleep(1)
        if self._running and self._sio is not None:
            await self._connect()

    async def _work(self) -> None:
        """Handle deliveries one at a time and save the cursor after each."""
        while True:
            event, seq = await self._queue.get()
            if seq <= self._cursor:
                continue
            for attempt in range(1, HANDLER_ATTEMPTS + 1):
                try:
                    await self._handle_event(event)
                    break
                except Exception:
                    self.logger.exception(
                        "Photon event {} failed (attempt {}/{})", event.get("id"), attempt, HANDLER_ATTEMPTS,
                    )
                    if attempt < HANDLER_ATTEMPTS:
                        await asyncio.sleep(2 * attempt)
            # After the last attempt the event is skipped rather than blocking every later one.
            self._save_cursor(seq)

    def _cursor_path(self) -> Path:
        assert self._state_dir is not None
        return self._state_dir / "cursor"

    def _read_cursor(self) -> int:
        try:
            return int(self._cursor_path().read_text(encoding="utf-8").strip() or 0)
        except (FileNotFoundError, ValueError):
            return 0

    def _save_cursor(self, seq: int) -> None:
        path = self._cursor_path()
        temporary = path.with_suffix(".tmp")
        temporary.write_text(str(seq), encoding="utf-8")
        temporary.replace(path)
        self._cursor = seq

    # ── inbound ──────────────────────────────────────────────────────────────

    def is_allowed(self, sender_id: str) -> bool:
        if self._allow_everyone or normalize_handle(sender_id) in self._allowed:
            return True
        return super().is_allowed(sender_id)

    async def _handle_event(self, event: dict[str, Any]) -> None:
        if event.get("type") != "message.received":
            return
        data = cast(dict[str, Any], event.get("data") or {})
        message = cast(dict[str, Any], data.get("object") or {})
        platform = str(message.get("platform") or "")
        if self._platforms and platform not in self._platforms:
            return
        if message.get("status") != "received":
            return
        sent_by = cast(dict[str, Any], message.get("sentBy") or {})
        received_by = cast(dict[str, Any] | None, message.get("receivedBy"))
        space = cast(dict[str, Any], message.get("space") or {})
        space_id = str(space.get("id") or "")
        message_id = str(message.get("id") or "")
        if not space_id or not message_id:
            return
        # Answer people only: never another agent, and never this agent's own messages.
        if sent_by.get("kind") != "human":
            return
        assert self._spaces is not None
        if received_by is not None:
            if received_by.get("kind") != "agent" or received_by.get("id") == sent_by.get("id"):
                return
            agent_id = str(received_by.get("id") or "")
        else:
            # Group chats can omit receivedBy; answer only where this agent spoke before.
            known = self._spaces.get(space_id)
            agent_id = known["agentId"] if known else ""
            if not agent_id or agent_id == sent_by.get("id"):
                return
        if not agent_id:
            return

        texts, files = extract_parts(cast(dict[str, Any] | None, message.get("content")))
        if not texts and not files:
            return  # reactions, edits, deletions, read receipts, typing
        sender = str(sent_by.get("handle") or sent_by.get("id") or "")
        is_dm = space.get("kind") == "direct" or len(cast(list[Any], space.get("participantIds") or [])) == 2
        self._spaces.remember(space_id, agent_id, platform)
        metadata = {
            "message_id": message_id,
            "photon": {"space_id": space_id, "agent_id": agent_id, "platform": platform},
        }
        content = "\n".join(texts)

        if not self.is_allowed(sender):
            # Let nanobot deny it or send a pairing code; touch nothing else first.
            await self._handle_message(
                sender_id=sender, chat_id=space_id, content=content, metadata=metadata, is_dm=is_dm,
            )
            return

        media: list[str] = []
        for kind, attachment_id in files:
            path = await self._download(attachment_id)
            if path is not None:
                media.append(path)
            elif kind == "voice":
                texts.append("[voice message could not be downloaded]")
            else:
                texts.append("[attachment could not be downloaded]")
        if files and not texts and media:
            content = ""
        else:
            content = "\n".join(texts)

        # Acknowledge before handing the message to nanobot so an immediate reply
        # (e.g. a fast provider failure) cannot overtake the typing indicator.
        await self._acknowledge(message_id, space_id, agent_id, platform)
        await self._handle_message(
            sender_id=sender, chat_id=space_id, content=content, media=media,
            metadata=metadata, is_dm=is_dm,
        )

    async def _download(self, attachment_id: str) -> str | None:
        photon = self._client()
        try:
            response = await photon.raw.projects.download_attachment(
                DownloadAttachmentInput.model_validate(
                    {"path": {"id": self._project_id, "attachmentId": attachment_id}}
                )
            )
        except PhotonError as error:
            self.logger.warning("Could not download Photon attachment {}: {}", attachment_id, error)
            return None
        data = response.data
        if len(data) > MAX_ATTACHMENT_BYTES:
            self.logger.warning("Skipping Photon attachment {} ({} bytes)", attachment_id, len(data))
            return None
        headers = {key.lower(): value for key, value in response.headers.items()}
        content_type = (headers.get("content-type") or "").split(";")[0].strip()
        extension = mimetypes.guess_extension(content_type) or ""
        path = get_media_dir("photon") / safe_filename(f"{attachment_id}{extension}")
        path.write_bytes(data)
        return str(path)

    async def _acknowledge(self, message_id: str, space_id: str, agent_id: str, platform: str) -> None:
        """Send a read receipt and show typing. Both are best effort."""
        photon = self._client()
        if self.config.read_receipts:
            with contextlib.suppress(PhotonError):
                if platform == "imessage":
                    # iMessage reads the whole conversation.
                    await photon.projects.mark_space_read(
                        MarkSpaceReadInput.model_validate({
                            "path": {"id": self._project_id, "spaceId": space_id},
                            "headers": {"Idempotency-Key": f"read:{message_id}"},
                        })
                    )
                else:
                    await self._send_content(
                        space_id, agent_id, {"type": "message.read"},
                        key=f"read:{message_id}", parent_id=message_id,
                    )
        if self.config.typing:
            with contextlib.suppress(PhotonError):
                await self._send_content(
                    space_id, agent_id, {"type": "typing", "active": True},
                    key=f"typing:{message_id}", parent_id=None,
                )

    # ── outbound ─────────────────────────────────────────────────────────────

    def _client(self) -> AsyncPhoton:
        if self._photon is None:
            raise ChannelNotReadyError("Photon client not started")
        return self._photon

    def should_retry_send_error(self, error: Exception) -> bool:
        return not isinstance(error, DeliveryRejectedError)

    async def send(self, msg: OutboundMessage) -> None:
        if isinstance(msg.event, ContextCompactionEvent) and not (
            msg.event.notify or self.show_compaction_notices
        ):
            return
        photon = self._client()
        meta = msg.metadata or {}
        routing = cast(dict[str, Any], meta.get("photon") or {})
        space_id = str(routing.get("space_id") or msg.chat_id)
        agent_id = str(routing.get("agent_id") or "")
        if not agent_id and self._spaces is not None:
            known = self._spaces.get(space_id)
            agent_id = known["agentId"] if known else ""
        if not agent_id:
            raise DeliveryRejectedError(f"No Photon agent is known for space {space_id}")

        parent_id = meta.get("message_id") if self.config.reply_in_thread else None
        base_key = self._send_key(msg, meta)
        try:
            for index, media_path in enumerate(msg.media or []):
                attachment_id = await self._upload(media_path, f"{base_key}:u{index}")
                await self._send_content(
                    space_id, agent_id, {"type": "attachment", "attachmentId": attachment_id},
                    key=f"{base_key}:a{index}", parent_id=parent_id,
                )
            text = (msg.content or "").strip()
            for index, chunk in enumerate(split_message(text, self.config.max_message_chars)):
                await self._send_content(
                    space_id, agent_id, {"type": "text", "format": "plain", "text": chunk},
                    key=f"{base_key}:t{index}", parent_id=parent_id,
                )
        except ApiError as error:
            if 400 <= error.status < 500 and error.status not in _RETRYABLE_CLIENT_STATUSES:
                raise DeliveryRejectedError(
                    f"Photon rejected the message ({error.status}, request {error.request_id})"
                ) from error
            raise

    @staticmethod
    def _send_key(msg: OutboundMessage, meta: dict[str, Any]) -> str:
        """An idempotency key that stays the same when the manager retries this envelope."""
        digest = hashlib.sha256()
        digest.update((msg.content or "").encode())
        for path in msg.media or []:
            digest.update(b"\0" + path.encode())
        suffix = digest.hexdigest()[:16]
        if message_id := meta.get("message_id"):
            return f"reply:{message_id}:{suffix}"
        if msg.delivery_id:
            return f"nanobot:{msg.delivery_id}:{suffix}"
        nonce = meta.setdefault("_photon_send_nonce", uuid.uuid4().hex)
        return f"nanobot:{nonce}:{suffix}"

    async def _send_content(
        self, space_id: str, agent_id: str, content: dict[str, Any], *, key: str, parent_id: Any,
    ) -> None:
        body: dict[str, Any] = {"spaceId": space_id, "senderId": agent_id, "content": content}
        if isinstance(parent_id, str) and parent_id:
            body["parentMessageId"] = parent_id
        await self._client().projects.send_message(
            SendMessageInput.model_validate({
                "path": {"id": self._project_id},
                "headers": {"Idempotency-Key": key},
                "body": body,
            })
        )

    async def _upload(self, media_path: str, key: str) -> str:
        path = Path(media_path)
        data = path.read_bytes()
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        attachment = await self._client().projects.upload_attachment(
            UploadAttachmentInput.model_validate({
                "path": {"id": self._project_id},
                "headers": {"Idempotency-Key": key},
                "body": UploadFile(data=data, content_type=content_type, filename=path.name),
            })
        )
        return str(attachment.id)


class _MissingCredentials(RuntimeError):
    pass
