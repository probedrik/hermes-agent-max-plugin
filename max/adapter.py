"""
Max Messenger platform adapter for Hermes Gateway.

Uses long-polling (GET /updates) for receiving messages and
REST API (POST /messages) for sending.

API docs: https://dev.max.ru/docs-api
Base URL: https://platform-api.max.ru
"""

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import aiohttp

from gateway.platforms.base import (
    BasePlatformAdapter,
    MessageEvent,
    MessageType,
    SendResult,
)
from gateway.config import Platform, PlatformConfig

logger = logging.getLogger(__name__)

MAX_API = "https://platform-api.max.ru"
MAX_ATTACHMENT_TYPES = {
    "image", "file", "voice", "video", "audio",
    "contact", "inline_keyboard", "clipboard", "location",
    "sticker",  # добавлен стикер
}
MAX_TEXT_LIMIT = 4000


# ── helpers ──────────────────────────────────────────────────────

def _truncate(text: str, limit: int = MAX_TEXT_LIMIT) -> str:
    """Обрезать текст под лимит MAX, сохраняя целые слова."""
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


def _parse_attachments(body: dict) -> Tuple[str, List[Dict[str, Any]]]:
    """
    Разобрать вложения из body.
    Возвращает (clean_text, attachments_list).

    Поддерживаемые типы: image, file, voice, video, sticker,
    forward, reply, location, contact.
    """
    raw = body.get("attachments") or []
    attachments = []
    text = (body.get("text") or "").strip()

    for att in raw:
        if not isinstance(att, dict):
            continue
        atype = att.get("type", "")
        payload = att.get("payload") or att

        if atype in MAX_ATTACHMENT_TYPES:
            # JSON-safe payload
            clean_payload: Dict[str, Any] = {}
            for k, v in payload.items():
                if isinstance(v, (str, int, float, bool, type(None))):
                    clean_payload[k] = v
                elif isinstance(v, (dict, list)):
                    clean_payload[k] = v
            attachments.append({"type": atype, "payload": clean_payload})

        elif atype == "forward":
            # Пересланное сообщение
            orig_msg = payload.get("message", payload)
            orig_chat = orig_msg.get("chat_id", "")
            orig_msg_id = orig_msg.get("message_id", orig_msg.get("mid", ""))
            attachments.append({
                "type": "forward",
                "payload": {"chat_id": orig_chat, "message_id": str(orig_msg_id)},
            })

        elif atype in ("reply", "reply_to", "quoted_message"):
            reply_msg = payload.get("message", payload)
            reply_id = reply_msg.get("message_id", reply_msg.get("mid", ""))
            attachments.append({
                "type": "reply",
                "payload": {"message_id": str(reply_id)},
            })

        elif atype == "location":
            lat = payload.get("latitude")
            lon = payload.get("longitude")
            if lat is not None and lon is not None:
                text = f"{text}\n📍 {lat}, {lon}".strip()

        elif atype == "contact":
            name = payload.get("first_name", "")
            phone = payload.get("phone_number", "")
            text = f"{text}\n👤 {name}: {phone}".strip()

    return text, attachments


# ── adapter ──────────────────────────────────────────────────────

class MaxAdapter(BasePlatformAdapter):
    """Long-polling adapter for Max Messenger."""

    def __init__(self, config: PlatformConfig):
        super().__init__(config, Platform("max"))
        extra = config.extra or {}
        # 1. env var → 2. config token → 3. extra.token
        self.token = (
            os.getenv("MAX_BOT_TOKEN")
            or getattr(config, "token", None)
            or extra.get("token", "")
        )
        self.bot_user_id: str = extra.get("bot_user_id", "")
        self._session: Optional[aiohttp.ClientSession] = None
        self._poll_task: Optional[asyncio.Task] = None
        self._last_event_id: int = extra.get("last_event_id", 0)
        self._running = False
        self._known_message_ids: set = set()
        self._reconnect_delay: int = 1
        self._max_reconnect_delay: int = 30

    # ── connection ──────────────────────────────────────────────

    async def connect(self) -> bool:
        if not self.token:
            logger.error("Max: MAX_BOT_TOKEN not set")
            return False

        self._session = aiohttp.ClientSession(
            headers={
                "Authorization": self.token,
                "Content-Type": "application/json",
            },
            timeout=aiohttp.ClientTimeout(total=120),
        )

        # Verify token
        try:
            async with self._session.get(
                f"{MAX_API}/updates",
                params={"limit": 1, "timeout": 5},
            ) as resp:
                if resp.status != 200:
                    logger.error(f"Max: /updates returned {resp.status}")
                    await self._session.close()
                    self._session = None
                    return False
                data = await resp.json()
                marker = data.get("marker", "?")
                logger.info(f"Max: connected OK (marker={marker})")
        except Exception as e:
            logger.error(f"Max: token check failed: {e}")
            await self._session.close()
            self._session = None
            return False

        self._running = True
        self._reconnect_delay = 1
        self._poll_task = asyncio.create_task(self._poll_loop())
        self._mark_connected()
        return True

    async def disconnect(self) -> None:
        self._running = False
        if self._poll_task:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass
            self._poll_task = None
        if self._session:
            await self._session.close()
            self._session = None
        self._mark_disconnected()

    # ── polling ─────────────────────────────────────────────────

    async def _poll_loop(self):
        """Long-poll GET /updates с экспоненциальным backoff."""
        marker: int = 0
        self._reconnect_delay = 1
        logger.info("Max: poll loop started")

        while self._running and self._session:
            try:
                params: Dict[str, Any] = {"limit": 100, "timeout": 30}
                if marker > 0:
                    params["marker"] = marker

                async with self._session.get(
                    f"{MAX_API}/updates",
                    params=params,
                    timeout=aiohttp.ClientTimeout(total=40),
                ) as resp:
                    if resp.status == 401:
                        logger.error("Max: unauthorized (401) — check token")
                        break
                    if resp.status != 200:
                        logger.warning(f"Max poll: HTTP {resp.status}")
                        await asyncio.sleep(self._reconnect_delay)
                        self._reconnect_delay = min(
                            self._reconnect_delay * 2, self._max_reconnect_delay
                        )
                        continue

                    body = await resp.json()
                    self._reconnect_delay = 1

                    updates = body.get("updates", [])
                    if not isinstance(updates, list):
                        logger.warning(f"Max poll: unexpected format {type(updates)}")
                        continue

                    new_marker = body.get("marker")
                    if new_marker is not None:
                        marker = new_marker

                    for u in updates:
                        if not isinstance(u, dict):
                            continue
                        try:
                            await self._handle_update(u)
                        except Exception as e:
                            logger.error(f"Max: _handle_update error: {e}", exc_info=True)

            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Max poll error: {e}", exc_info=True)
                await asyncio.sleep(self._reconnect_delay)
                self._reconnect_delay = min(
                    self._reconnect_delay * 2, self._max_reconnect_delay
                )

        logger.info("Max: poll loop stopped")

    # ── update handler ──────────────────────────────────────────

    async def _handle_update(self, u: dict):
        """Parse a Max update and forward as MessageEvent."""
        update_type = u.get("update_type", "")

        # Bot started
        if update_type == "bot_started":
            chat_id = u.get("chat_id")
            user_name = (u.get("user", {}) or {}).get("first_name", "")
            logger.info(f"Max: bot_started by {user_name} in chat {chat_id}")
            return

        # Bot removed
        if update_type in ("bot_removed", "bot_stopped"):
            chat_id = u.get("chat_id")
            logger.info(f"Max: {update_type} in chat {chat_id}")
            return

        # Chat title changed
        if update_type == "chat_title_changed":
            logger.info(f"Max: chat_title_changed in {u.get('chat_id')}")
            return

        # Member joined / left
        if update_type in ("chat_member_joined", "chat_member_left"):
            chat_id = u.get("chat_id")
            user = (u.get("user") or {}).get("first_name", "")
            logger.info(f"Max: {update_type} {user} in {chat_id}")
            return

        # Callback (inline button press)
        if update_type == "message_callback":
            await self._handle_callback(u)
            return

        # Regular message
        if update_type in ("message_created", ""):
            await self._handle_message(u)
            return

        # Unknown — log at debug level
        logger.debug(f"Max: unhandled update_type={update_type}")

    async def _handle_callback(self, u: dict):
        """Обработка нажатия inline-кнопки."""
        callback = u.get("callback", {}) or {}
        payload = str(callback.get("payload", ""))
        msg = u.get("message", {}) or {}
        chat_id = str(msg.get("chat_id") or u.get("chat_id", ""))
        author = msg.get("author", msg.get("from", {}))
        author_id = str(author.get("user_id", ""))

        source = self.build_source(chat_id=chat_id, user_id=author_id)
        event = MessageEvent(
            message_id=str(u.get("update_id", u.get("event_id", ""))),
            text=f"/callback {payload}",
            source=source,
            message_type=MessageType.TEXT,
        )
        await self.handle_message(event)

    async def _handle_message(self, u: dict):
        """Обработка входящего текстового/медиа сообщения."""
        msg = u.get("message", {}) or {}
        if not isinstance(msg, dict):
            return

        recipient = msg.get("recipient", {}) or {}
        body = msg.get("body", {}) or {}
        sender_info = msg.get("sender", msg.get("author", msg.get("from", {}))) or {}

        chat_id = str(recipient.get("chat_id", ""))
        chat_type = recipient.get("chat_type", "")  # dialog | group | channel

        # Парсим вложения
        text, attachments = _parse_attachments(body)
        attachment_types = [a["type"] for a in attachments]

        # Пропускаем пустые
        if not text and not attachment_types:
            return

        message_id = str(body.get("mid") or msg.get("message_id") or u.get("update_id", ""))

        # Dedup
        if message_id in self._known_message_ids:
            return
        self._known_message_ids.add(message_id)
        if len(self._known_message_ids) > 10000:
            self._known_message_ids.clear()

        author_id = str(sender_info.get("user_id", ""))
        author_name = sender_info.get("first_name") or sender_info.get("name") or f"user_{author_id}"

        # Пропускаем свои сообщения
        if self.bot_user_id and author_id == self.bot_user_id:
            return

        if not chat_id:
            return

        source = self.build_source(
            chat_id=chat_id,
            user_id=author_id,
            user_name=author_name,
        )

        # Определяем тип сообщения
        if "voice" in attachment_types:
            msg_type = MessageType.VOICE
        elif "video" in attachment_types:
            msg_type = MessageType.VIDEO
        elif "image" in attachment_types or "sticker" in attachment_types:
            msg_type = MessageType.IMAGE
        elif "file" in attachment_types:
            msg_type = MessageType.DOCUMENT
        elif attachments:
            msg_type = MessageType.ATTACHMENT
        else:
            msg_type = MessageType.TEXT

        # Реплай
        reply_to = None
        for a in attachments:
            if a["type"] == "reply":
                reply_to = a["payload"].get("message_id")
                break

        event = MessageEvent(
            message_id=message_id,
            text=text,
            source=source,
            message_type=msg_type,
            reply_to=reply_to,
        )

        logger.info(
            f"Max: msg from {author_name} in {chat_id} "
            f"(type={msg_type.value}, chat_type={chat_type}, "
            f"attachments={attachment_types})"
        )

        await self.handle_message(event)

    # ── message sending ─────────────────────────────────────────

    async def _api_post(
        self,
        path: str,
        params: Optional[dict] = None,
        json_body: Optional[dict] = None,
    ) -> dict:
        """POST to Max API with error handling."""
        if not self._session:
            return {}
        try:
            async with self._session.post(
                f"{MAX_API}{path}", params=params, json=json_body
            ) as resp:
                if resp.status == 200:
                    text = await resp.text()
                    if text.strip():
                        return json.loads(text)
                else:
                    body_text = await resp.text()
                    logger.warning(f"Max API POST {path} → {resp.status}: {body_text[:300]}")
        except Exception as e:
            logger.error(f"Max API POST {path} error: {e}", exc_info=True)
        return {}

    async def send(
        self,
        chat_id,
        content,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        """Отправить текстовое сообщение (до 4000 символов)."""
        if not self._session:
            return SendResult(success=False, error="No HTTP session (disconnected)")
        if not content:
            return SendResult(success=False, error="Empty content")

        text = _truncate(str(content))
        body: Dict[str, Any] = {"text": text}

        if reply_to:
            body["reply_to"] = reply_to

        # Inline keyboard из metadata
        keyboard = (metadata or {}).get("inline_keyboard")
        if keyboard:
            body["inline_keyboard"] = keyboard  # type: ignore[assignment]

        result = await self._api_post(
            "/messages", params={"chat_id": chat_id}, json_body=body
        )
        if result:
            msg_id = str(
                result.get("message_id")
                or result.get("message", {}).get("body", {}).get("mid", "")
            )
            return SendResult(success=True, message_id=msg_id)
        return SendResult(success=False, error="API returned empty response")

    async def send_typing(self, chat_id) -> None:
        """Max не поддерживает typing indicator."""
        pass

    # ── media upload ────────────────────────────────────────────

    async def _upload_file(self, file_path: str, file_type: str = "file") -> Optional[str]:
        """Upload a file to Max and return the file_id."""
        if not self._session:
            return None

        path = Path(file_path)
        if not path.exists():
            logger.warning(f"Max upload: file not found: {file_path}")
            return None

        content_type_map = {
            "image": "image/png",
            "voice": "audio/ogg",
            "video": "video/mp4",
            "file": "application/octet-stream",
        }
        content_type = content_type_map.get(file_type, "application/octet-stream")

        try:
            data = aiohttp.FormData()
            data.add_field(
                "file", path.open("rb"), filename=path.name, content_type=content_type
            )
            headers = {"Authorization": self.token}
            async with self._session.post(
                f"{MAX_API}/upload", data=data, headers=headers
            ) as resp:
                if resp.status == 200:
                    result = await resp.json()
                    file_id = result.get("file_id")
                    if file_id:
                        logger.info(f"Max: uploaded {path.name} → file_id={file_id}")
                        return file_id
                else:
                    body = await resp.text()
                    logger.warning(f"Max upload → {resp.status}: {body[:200]}")
        except Exception as e:
            logger.error(f"Max upload error: {e}", exc_info=True)
        return None

    async def _send_with_attachment(
        self,
        chat_id,
        file_id: str,
        att_type: str,
        caption: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        """Отправить сообщение с вложением."""
        body: Dict[str, Any] = {
            "text": _truncate(caption or ""),
            "attachments": [{"type": att_type, "payload": {"file_id": file_id}}],
        }
        if metadata and metadata.get("inline_keyboard"):
            body["inline_keyboard"] = metadata["inline_keyboard"]
        if metadata and metadata.get("reply_to"):
            body["reply_to"] = metadata["reply_to"]

        result = await self._api_post(
            "/messages", params={"chat_id": chat_id}, json_body=body
        )
        if result:
            return SendResult(
                success=True,
                message_id=str(result.get("message_id", "")),
            )
        return SendResult(success=False)

    async def send_image(
        self, chat_id, image_url: str = "", caption: Optional[str] = None
    ) -> SendResult:
        """Отправить изображение по URL."""
        if not image_url:
            return SendResult(success=False)
        body: Dict[str, Any] = {
            "text": _truncate(caption or ""),
            "attachments": [{"type": "image", "payload": {"url": image_url}}],
        }
        result = await self._api_post(
            "/messages", params={"chat_id": chat_id}, json_body=body
        )
        if result:
            return SendResult(
                success=True,
                message_id=str(result.get("message_id", "")),
            )
        return SendResult(success=False)

    async def send_image_file(
        self, chat_id, path: str, caption: Optional[str] = None
    ) -> SendResult:
        """Send image from local file path."""
        file_id = await self._upload_file(path, "image")
        if not file_id:
            return SendResult(success=False)
        return await self._send_with_attachment(chat_id, file_id, "image", caption)

    async def send_document(
        self, chat_id, path: str, caption: Optional[str] = None
    ) -> SendResult:
        """Send a file document."""
        file_id = await self._upload_file(path, "file")
        if not file_id:
            return SendResult(success=False)
        return await self._send_with_attachment(chat_id, file_id, "file", caption)

    async def send_voice(self, chat_id, path: str) -> SendResult:
        """Send a voice message (.ogg)."""
        file_id = await self._upload_file(path, "voice")
        if not file_id:
            return SendResult(success=False)
        return await self._send_with_attachment(chat_id, file_id, "voice")

    async def send_video(
        self, chat_id, path: str, caption: Optional[str] = None
    ) -> SendResult:
        """Send a video (.mp4)."""
        file_id = await self._upload_file(path, "video")
        if not file_id:
            return SendResult(success=False)
        return await self._send_with_attachment(chat_id, file_id, "video", caption)

    # ── inline keyboard helper ──────────────────────────────────

    async def send_with_keyboard(
        self,
        chat_id,
        text: str,
        buttons: List[List[Dict[str, str]]],
        reply_to: Optional[str] = None,
    ) -> SendResult:
        """
        Отправить сообщение с inline-клавиатурой.

        buttons — список рядов, каждый ряд — список кнопок:
            [
                [{"text": "Да", "callback_data": "yes"}, {"text": "Нет", "callback_data": "no"}],
                [{"text": "Отмена", "callback_data": "cancel"}],
            ]
        """
        keyboard = []
        for row in buttons:
            keyboard_row = []
            for btn in row:
                keyboard_row.append({
                    "type": "callback",
                    "text": btn.get("text", ""),
                    "payload": btn.get("callback_data", btn.get("payload", "")),
                })
            keyboard.append(keyboard_row)

        metadata = {"inline_keyboard": keyboard}
        if reply_to:
            metadata["reply_to"] = reply_to
        return await self.send(chat_id, text, metadata=metadata)

    # ── chat info ───────────────────────────────────────────────

    async def get_chat_info(self, chat_id) -> dict:
        if not self._session:
            return {"name": str(chat_id), "type": "dm"}
        try:
            async with self._session.get(f"{MAX_API}/chats/{chat_id}") as resp:
                if resp.status == 200:
                    data = await resp.json()
                    chat = data.get("chat", data)
                    ctype = chat.get("type", "")
                    is_group = chat.get("is_group", ctype in ("group", "supergroup", "channel"))
                    return {
                        "name": (
                            chat.get("title")
                            or chat.get("name")
                            or f"chat_{chat_id}"
                        ),
                        "type": "group" if is_group else "dm",
                        "chat_id": chat_id,
                    }
        except Exception as e:
            logger.warning(f"Max: get_chat_info error: {e}")
        return {"name": f"chat_{chat_id}", "type": "dm"}


# ── plugin entry points ──────────────────────────────────────────

MAX_REQUIRED_ENV = ["MAX_BOT_TOKEN"]


def check_requirements() -> bool:
    try:
        import aiohttp  # noqa: F401  # pyright: ignore
        return True
    except ImportError:
        return False


def validate_config(config: PlatformConfig) -> bool:
    extra = getattr(config, "extra", {}) or {}
    token = (
        os.getenv("MAX_BOT_TOKEN")
        or getattr(config, "token", None)
        or extra.get("token", "")
    )
    return bool(token)


def register(ctx):
    """Register Max Messenger platform adapter."""
    ctx.register_platform(
        name="max",
        label="Max Messenger",
        adapter_factory=lambda cfg: MaxAdapter(cfg),
        check_fn=check_requirements,
        validate_config=validate_config,
        required_env=MAX_REQUIRED_ENV,
        install_hint="pip install aiohttp",
        allowed_users_env="MAX_ALLOWED_USERS",
        allow_all_env="MAX_ALLOW_ALL_USERS",
        max_message_limit=MAX_TEXT_LIMIT,
        emoji="💎",
        platform_hint=(
            "You are on Max Messenger (max.ru) — российский мессенджер. "
            "Поддерживает markdown: **bold**, *italic*, ~~strikethrough~~, `code`, "
            "[links](url), ## headers. Таблиц нет — используй списки. "
            "Можно отправлять изображения, файлы, голосовые сообщения, стикеры, "
            "inline-кнопки. "
            "Лимит сообщения: 4000 символов. Общайся на русском."
        ),
    )
