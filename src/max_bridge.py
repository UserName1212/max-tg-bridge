import asyncio
import html
import logging
from pathlib import Path

import aiohttp
from aiogram import Bot
from aiogram.types import BufferedInputFile, ReactionTypeEmoji
from pymax import (
    Client,
    File,
    Message as MaxMessage,
    MessageDeleteEvent,
    PasswordProvider,
    Photo,
    ReactionUpdateEvent,
    SmsCodeProvider,
    Video,
    VideoNote,
    Voice,
)
from pymax.types.domain.attachments import (
    AudioAttachment,
    FileAttachment,
    PhotoAttachment,
    StickerAttachment,
    VideoAttachment,
)
from pymax.types.domain.enums import ChatType

from .db import Database

logger = logging.getLogger(__name__)


class TelegramSmsCodeProvider(SmsCodeProvider):
    """Requests SMS verification code from the owner via Telegram."""

    def __init__(self, bridge: "MaxBridge") -> None:
        self._bridge = bridge

    async def get_code(self, phone: str) -> str:
        return await self._bridge.ask_owner_input(
            f"📲 Введите SMS-код, отправленный на номер <code>{html.escape(phone)}</code>:",
            kind="sms",
        )


class TelegramPasswordProvider(PasswordProvider):
    """Requests 2FA password from the owner via Telegram."""

    def __init__(self, bridge: "MaxBridge") -> None:
        self._bridge = bridge

    async def get_password(self, hint: str | None = None) -> str:
        hint_text = f"\nПодсказка: <i>{html.escape(hint)}</i>" if hint else ""
        return await self._bridge.ask_owner_input(
            f"🔐 Введите пароль двухфакторной аутентификации MAX:{hint_text}",
            kind="password",
        )


class MaxBridge:
    """Manages the MAX userbot client and bridges messages between MAX and Telegram."""

    def __init__(self, bot: Bot, db: Database, data_dir: Path, bot_manager) -> None:
        self.bot = bot
        self.db = db
        self.data_dir = data_dir
        self.bot_manager = bot_manager
        self.bot_manager.bridge = self
        self.client: Client | None = None
        self._client_task: asyncio.Task | None = None
        self._pending_input: asyncio.Future[str] | None = None
        self._pending_kind: str | None = None
        self._http: aiohttp.ClientSession | None = None
        self._connected: bool = False
        self._topic_locks: dict[int, asyncio.Lock] = {}

    @property
    def is_connected(self) -> bool:
        return self._connected and self.client is not None

    @property
    def awaiting_input_kind(self) -> str | None:
        if self._pending_input and not self._pending_input.done():
            return self._pending_kind
        return None

    def provide_input(self, value: str) -> bool:
        if self._pending_input and not self._pending_input.done():
            self._pending_input.set_result(value.strip())
            return True
        return False

    async def ask_owner_input(self, prompt: str, kind: str) -> str:
        owner_id = await self.db.get_int_setting("owner_id")
        if not owner_id:
            raise RuntimeError("Telegram owner_id is not set; send /start to the bot first")

        loop = asyncio.get_running_loop()
        self._pending_input = loop.create_future()
        self._pending_kind = kind
        await self.bot.send_message(owner_id, prompt, parse_mode="HTML")
        try:
            return await asyncio.wait_for(self._pending_input, timeout=300)
        finally:
            self._pending_input = None
            self._pending_kind = None

    async def _get_http(self) -> aiohttp.ClientSession:
        if self._http is None or self._http.closed:
            self._http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60))
        return self._http

    async def download_bytes(self, url: str) -> bytes | None:
        try:
            session = await self._get_http()
            try:
                async with session.get(url) as resp:
                    if resp.status == 200:
                        return await resp.read()
                    logger.warning("Failed to download %s: HTTP %s", url, resp.status)
                    return None
            except aiohttp.ClientConnectorCertificateError:
                async with session.get(url, ssl=False) as resp:
                    if resp.status == 200:
                        return await resp.read()
                    logger.warning("Failed to download %s (ssl=False): HTTP %s", url, resp.status)
        except Exception as exc:
            logger.warning("Download error for %s: %s", url, exc)
        return None

    async def start_client(self, phone: str) -> None:
        await self.stop()

        await self.db.set_setting("max_phone", phone)
        client = Client(
            phone=phone,
            session_name="session.db",
            work_dir=str(self.data_dir),
            sms_code_provider=TelegramSmsCodeProvider(self),
            password_provider=TelegramPasswordProvider(self),
        )

        @client.on_start()
        async def _on_start(*_args) -> None:
            self._connected = True
            me_name = self._format_user_name(client.me.contact) if client.me else phone
            logger.info("MAX client connected as %s", me_name)
            # Pre-populate known_chats from initial sync
            for ch in client.chats or []:
                title = await self._resolve_chat_obj_title(ch)
                await self.db.upsert_known_chat(ch.id, title)

            owner_id = await self.db.get_int_setting("owner_id")
            if owner_id:
                await self.bot.send_message(
                    owner_id,
                    f"✅ Подключено к MAX как <b>{html.escape(me_name)}</b>.",
                    parse_mode="HTML",
                )

        @client.on_disconnect()
        async def _on_disconnect(*args, **kwargs) -> None:
            self._connected = False
            logger.warning("MAX client disconnected: %s", args)

        @client.on_message()
        async def _on_message(msg: MaxMessage, *_args) -> None:
            await self._handle_max_message(msg)

        @client.on_message_edit()
        async def _on_message_edit(msg: MaxMessage, *_args) -> None:
            await self._handle_max_edit(msg)

        @client.on_message_delete()
        async def _on_message_delete(ev: MessageDeleteEvent, *_args) -> None:
            await self._handle_max_delete(ev)

        @client.on_reaction_update()
        async def _on_reaction_update(ev: ReactionUpdateEvent, *_args) -> None:
            await self._handle_max_reaction(ev)

        self.client = client
        self._client_task = asyncio.create_task(self._run_client(client))

    async def _run_client(self, client: Client) -> None:
        try:
            await client.start()
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            self._connected = False
            logger.exception("MAX client crashed: %s", exc)
            owner_id = await self.db.get_int_setting("owner_id")
            if owner_id:
                await self.bot.send_message(
                    owner_id,
                    f"❌ Ошибка MAX-клиента: <code>{html.escape(str(exc))}</code>",
                    parse_mode="HTML",
                )

    async def stop(self) -> None:
        self._connected = False
        if self._pending_input and not self._pending_input.done():
            self._pending_input.cancel()
        if self.client is not None:
            try:
                await self.client.stop()
            except Exception:
                pass
            self.client = None
        if self._client_task is not None:
            self._client_task.cancel()
            try:
                await self._client_task
            except asyncio.CancelledError:
                pass
            self._client_task = None

    async def close(self) -> None:
        await self.stop()
        if self._http is not None and not self._http.closed:
            await self._http.close()

    def _format_user_name(self, user) -> str:
        if user is None:
            return "Неизвестный"
        if getattr(user, "names", None):
            n = user.names[0]
            full = " ".join(part for part in [n.first_name, n.last_name] if part)
            if full:
                return full
            if n.name:
                return n.name
        if getattr(user, "phone", None):
            return str(user.phone)
        return f"User {user.id}"

    async def get_user_name(self, user_id: int) -> str:
        if not self.client:
            return f"User {user_id}"
        user = self.client.get_cached_user(user_id)
        if user is None:
            try:
                user = await self.client.get_user(user_id)
            except Exception:
                user = None
        return self._format_user_name(user) if user else f"User {user_id}"

    async def _resolve_chat_obj_title(self, chat) -> str:
        if chat.title:
            return chat.title
        if chat.type == ChatType.DIALOG and chat.participants and self.client and self.client.me:
            my_id = self.client.me.contact.id
            for uid in chat.participants:
                if uid != my_id:
                    return await self.get_user_name(uid)
        return f"Chat {chat.id}"

    async def get_chat_title(self, chat_id: int) -> str:
        if not self.client:
            return f"Chat {chat_id}"
        try:
            chat = await self.client.get_chat(chat_id)
        except Exception:
            chat = None
        if chat is not None:
            return await self._resolve_chat_obj_title(chat)
        return f"Chat {chat_id}"

    async def list_chats(self, limit: int = 20) -> list[tuple[int, str]]:
        seen: dict[int, str] = {}
        if self.client:
            for ch in self.client.chats or []:
                title = await self._resolve_chat_obj_title(ch)
                seen[ch.id] = title
                await self.db.upsert_known_chat(ch.id, title)
            try:
                fetched = await self.client.fetch_chats()
                for ch in fetched or []:
                    title = await self._resolve_chat_obj_title(ch)
                    seen[ch.id] = title
                    await self.db.upsert_known_chat(ch.id, title)
            except Exception as exc:
                logger.debug("fetch_chats warning: %s", exc)

        # Merge with locally cached known chats
        for cid, title in await self.db.list_known_chats(limit=limit):
            seen.setdefault(cid, title)

        return list(seen.items())[:limit]

    async def _ensure_topic(self, forum_chat_id: int, max_chat_id: int, title: str) -> int:
        lock = self._topic_locks.setdefault(max_chat_id, asyncio.Lock())
        async with lock:
            topic_id = await self.db.get_topic_id(max_chat_id)
            if topic_id is not None:
                return topic_id
            safe_title = title[:128] or f"Chat {max_chat_id}"
            topic = await self.bot.create_forum_topic(chat_id=forum_chat_id, name=safe_title)
            await self.db.save_topic(max_chat_id, topic.message_thread_id, safe_title)
            return topic.message_thread_id

    async def start_dialog_by_phone(self, phone: str) -> tuple[int, str, int | None]:
        """Find a MAX user by phone and prepare the dialog (and forum topic if bound)."""
        if not self.is_connected or not self.client or not self.client.me:
            raise RuntimeError("MAX-клиент не подключён.")
        user = await self.client.search_by_phone(phone)
        my_id = self.client.me.contact.id
        chat_id = self.client.get_chat_id(my_id, user.id)
        name = self._format_user_name(user)
        await self.db.upsert_known_chat(chat_id, name)

        forum_chat_id = await self.db.get_int_setting("forum_chat_id")
        topic_id: int | None = None
        if forum_chat_id:
            topic_id = await self._ensure_topic(forum_chat_id, chat_id, name)
        else:
            await self.db.set_setting("active_max_chat_id", str(chat_id))
        return chat_id, name, topic_id

    async def fetch_chat_history(self, max_chat_id: int, limit: int = 10) -> list[str]:
        if not self.is_connected or not self.client:
            return []
        msgs = await self.client.fetch_history(chat_id=max_chat_id, backward=limit)
        my_id = self.client.me.contact.id if self.client.me else None
        lines: list[str] = []
        for m in sorted(msgs or [], key=lambda x: x.time or 0):
            who = "Вы" if m.sender == my_id else await self.get_user_name(m.sender)
            body = m.text or ("[вложение]" if m.attaches else "[пусто]")
            lines.append(f"<b>{html.escape(who)}:</b> {html.escape(body)}")
        return lines

    async def _handle_max_message(self, msg: MaxMessage) -> None:
        if not self.client:
            return
        my_id = self.client.me.contact.id if self.client.me else None
        if msg.sender == my_id:
            return

        owner_id = await self.db.get_int_setting("owner_id")
        if not owner_id:
            return

        chat_title = await self.get_chat_title(msg.chat_id)
        sender_name = await self.get_user_name(msg.sender)
        await self.db.upsert_known_chat(msg.chat_id, chat_title, last_incoming_msg_id=msg.id)

        runner = self.bot_manager.get_runner(msg.chat_id)
        if runner is not None:
            targets = [(runner.bot, runner.bot.id, runner.owner_tg_id, None)]
            header = "" if chat_title == sender_name else f"<b>{html.escape(sender_name)}</b>"
        else:
            forum_chat_id = await self.db.get_int_setting("forum_chat_id")
            if forum_chat_id:
                thread_id = await self._ensure_topic(forum_chat_id, msg.chat_id, chat_title)
                targets = [(self.bot, 0, forum_chat_id, thread_id)]
                header = f"<b>{html.escape(sender_name)}</b>"
            else:
                recipient_ids = [owner_id] + [
                    u["user_id"] for u in await self.db.list_allowed_users() if u["user_id"] != owner_id
                ]
                targets = [(self.bot, 0, uid, None) for uid in recipient_ids]
                if chat_title == sender_name:
                    header = f"👤 <b>{html.escape(sender_name)}</b>"
                else:
                    header = f"👥 <b>{html.escape(chat_title)}</b> · <b>{html.escape(sender_name)}</b>"

        text_body = html.escape(msg.text) if msg.text else ""
        attaches = msg.attaches or []

        # Pre-download attachments once so multi-recipient delivery is fast
        prepared_atts: list[tuple[str, bytes, str, bool]] = []
        for att in attaches:
            try:
                if isinstance(att, PhotoAttachment) and att.base_url:
                    raw = await self.download_bytes(att.base_url)
                    if raw:
                        prepared_atts.append(("photo", raw, "photo.jpg", False))
                elif isinstance(att, VideoAttachment):
                    vreq = await self.client.get_video_by_id(msg.chat_id, msg.id, att.video_id)
                    if vreq and vreq.url:
                        raw = await self.download_bytes(vreq.url)
                        if raw:
                            is_note = ("videoMsg" in vreq.url) or (
                                str(getattr(att, "video_type", "")).upper() in ("VIDEO_MESSAGE", "NOTE", "ROUND")
                            )
                            prepared_atts.append(("video", raw, "note.mp4" if is_note else "video.mp4", is_note))
                elif isinstance(att, AudioAttachment) and att.url:
                    raw = await self.download_bytes(att.url)
                    if raw:
                        prepared_atts.append(("voice", raw, "voice.ogg", False))
                elif isinstance(att, FileAttachment):
                    freq = await self.client.get_file_by_id(msg.chat_id, msg.id, att.file_id)
                    if freq and freq.url:
                        raw = await self.download_bytes(freq.url)
                        if raw:
                            prepared_atts.append(("doc", raw, att.name or "file", False))
                elif isinstance(att, StickerAttachment) and att.url:
                    raw = await self.download_bytes(att.url)
                    if raw:
                        prepared_atts.append(("sticker", raw, "sticker.webp", False))
            except Exception as exc:
                logger.warning("Failed to download attachment %s: %s", type(att).__name__, exc)

        for target_bot, target_bot_id, target_tg_chat, thread_id in targets:
            reply_to_tg: int | None = None
            if msg.link and msg.link.message:
                reply_to_tg = await self.db.find_tg_by_max_msg(
                    target_tg_chat, msg.chat_id, msg.link.message.id, bot_id=target_bot_id
                )

            caption = f"{header}\n{text_body}" if (header and text_body) else (text_body or header)
            sent_tg_msg = None

            for kind, raw, fname, is_note in prepared_atts:
                try:
                    if kind == "photo":
                        sent_tg_msg = await target_bot.send_photo(
                            chat_id=target_tg_chat,
                            message_thread_id=thread_id,
                            photo=BufferedInputFile(raw, filename=fname),
                            caption=caption[:1024] if caption else None,
                            parse_mode="HTML",
                            reply_to_message_id=reply_to_tg,
                        )
                        caption = ""
                    elif kind == "video":
                        if is_note:
                            if caption:
                                await target_bot.send_message(
                                    chat_id=target_tg_chat,
                                    message_thread_id=thread_id,
                                    text=header or "🎥 Кружочек",
                                    parse_mode="HTML",
                                    reply_to_message_id=reply_to_tg,
                                )
                                caption = ""
                            sent_tg_msg = await target_bot.send_video_note(
                                chat_id=target_tg_chat,
                                message_thread_id=thread_id,
                                video_note=BufferedInputFile(raw, filename=fname),
                                reply_to_message_id=reply_to_tg,
                            )
                        else:
                            sent_tg_msg = await target_bot.send_video(
                                chat_id=target_tg_chat,
                                message_thread_id=thread_id,
                                video=BufferedInputFile(raw, filename=fname),
                                caption=caption[:1024] if caption else None,
                                parse_mode="HTML",
                                reply_to_message_id=reply_to_tg,
                            )
                            caption = ""
                    elif kind == "voice":
                        sent_tg_msg = await target_bot.send_voice(
                            chat_id=target_tg_chat,
                            message_thread_id=thread_id,
                            voice=BufferedInputFile(raw, filename=fname),
                            caption=caption[:1024] if caption else None,
                            parse_mode="HTML",
                            reply_to_message_id=reply_to_tg,
                        )
                        caption = ""
                    elif kind == "doc":
                        sent_tg_msg = await target_bot.send_document(
                            chat_id=target_tg_chat,
                            message_thread_id=thread_id,
                            document=BufferedInputFile(raw, filename=fname),
                            caption=caption[:1024] if caption else None,
                            parse_mode="HTML",
                            reply_to_message_id=reply_to_tg,
                        )
                        caption = ""
                    elif kind == "sticker":
                        if caption and header:
                            await target_bot.send_message(
                                chat_id=target_tg_chat,
                                message_thread_id=thread_id,
                                text=header,
                                parse_mode="HTML",
                                reply_to_message_id=reply_to_tg,
                            )
                            caption = ""
                        sent_tg_msg = await target_bot.send_sticker(
                            chat_id=target_tg_chat,
                            message_thread_id=thread_id,
                            sticker=BufferedInputFile(raw, filename=fname),
                            reply_to_message_id=reply_to_tg,
                        )
                except Exception as exc:
                    logger.warning("Failed to forward %s to %s: %s", kind, target_tg_chat, exc)

            if caption:
                try:
                    sent_tg_msg = await target_bot.send_message(
                        chat_id=target_tg_chat,
                        message_thread_id=thread_id,
                        text=caption,
                        parse_mode="HTML",
                        reply_to_message_id=reply_to_tg,
                    )
                except Exception as exc:
                    logger.warning("Failed to send message to %s: %s", target_tg_chat, exc)

            if sent_tg_msg is not None:
                await self.db.save_message_map(
                    tg_chat_id=target_tg_chat,
                    tg_msg_id=sent_tg_msg.message_id,
                    max_chat_id=msg.chat_id,
                    max_msg_id=msg.id,
                    bot_id=target_bot_id,
                )

    def _resolve_target_bot(self, bot_id: int) -> Bot | None:
        if bot_id == 0:
            return self.bot
        return self.bot_manager.get_bot_by_id(bot_id)

    async def _handle_max_edit(self, msg: MaxMessage) -> None:
        mappings = await self.db.find_all_tg_by_max_msg(msg.chat_id, msg.id)
        if not mappings or not msg.text:
            return
        sender_name = await self.get_user_name(msg.sender)
        for bot_id, tg_chat_id, tg_msg_id in mappings:
            target_bot = self._resolve_target_bot(bot_id)
            if not target_bot:
                continue
            new_text = (
                f"✏️ {html.escape(msg.text)}"
                if bot_id != 0
                else f"✏️ <b>{html.escape(sender_name)}</b>\n{html.escape(msg.text)}"
            )
            try:
                await target_bot.edit_message_text(
                    chat_id=tg_chat_id, message_id=tg_msg_id, text=new_text, parse_mode="HTML"
                )
            except Exception:
                try:
                    await target_bot.edit_message_caption(
                        chat_id=tg_chat_id, message_id=tg_msg_id, caption=new_text[:1024], parse_mode="HTML"
                    )
                except Exception as exc:
                    logger.debug("Failed to mirror edit to TG: %s", exc)

    async def _handle_max_delete(self, ev: MessageDeleteEvent) -> None:
        for mid in ev.message_ids or []:
            for bot_id, tg_chat_id, tg_msg_id in await self.db.find_all_tg_by_max_msg(ev.chat_id, mid):
                target_bot = self._resolve_target_bot(bot_id)
                if not target_bot:
                    continue
                try:
                    await target_bot.send_message(
                        chat_id=tg_chat_id,
                        text="🗑 <i>Сообщение удалено в MAX</i>",
                        parse_mode="HTML",
                        reply_to_message_id=tg_msg_id,
                    )
                except Exception as exc:
                    logger.debug("Failed to mirror delete to TG: %s", exc)

    async def _handle_max_reaction(self, ev: ReactionUpdateEvent) -> None:
        mappings = await self.db.find_all_tg_by_max_msg(ev.chat_id, ev.message_id)
        if not mappings:
            return
        reactions = []
        for c in (ev.counters or [])[:1]:
            if c.reaction:
                reactions.append(ReactionTypeEmoji(emoji=c.reaction))
        for bot_id, tg_chat_id, tg_msg_id in mappings:
            target_bot = self._resolve_target_bot(bot_id)
            if not target_bot:
                continue
            try:
                await target_bot.set_message_reaction(
                    chat_id=tg_chat_id,
                    message_id=tg_msg_id,
                    reaction=reactions or None,
                )
            except Exception as exc:
                logger.debug("Failed to mirror reaction to TG: %s", exc)

    async def send_to_max(
        self,
        max_chat_id: int,
        text: str | None = None,
        reply_to: int | None = None,
        photo_bytes: bytes | None = None,
        video_bytes: bytes | None = None,
        video_note_bytes: tuple[bytes, int | None] | None = None,
        voice_bytes: bytes | None = None,
        file_bytes: tuple[bytes, str] | None = None,
    ) -> MaxMessage:
        if not self.is_connected or not self.client:
            raise RuntimeError("MAX-клиент не подключён. Используйте /login +7...")

        attachments = []
        if photo_bytes is not None:
            attachments.append(Photo(raw=photo_bytes, name="photo.jpg"))
        if video_bytes is not None:
            attachments.append(Video(raw=video_bytes, name="video.mp4"))
        if video_note_bytes is not None:
            raw, dur = video_note_bytes
            attachments.append(VideoNote(raw=raw, name="video_note.mp4", duration=dur))
        if voice_bytes is not None:
            attachments.append(Voice(raw=voice_bytes, name="voice.ogg"))
        if file_bytes is not None:
            raw, fname = file_bytes
            attachments.append(File(raw=raw, name=fname))

        sent = await self.client.send_message(
            chat_id=max_chat_id,
            text=text,
            reply_to=reply_to,
            attachments=attachments or None,
        )

        # Auto-mark last incoming message in this chat as read
        last_in = await self.db.pop_last_incoming_msg_id(max_chat_id)
        if last_in is not None:
            try:
                await self.client.read_message(message_id=last_in, chat_id=max_chat_id)
            except Exception:
                pass

        return sent

    async def edit_in_max(self, max_chat_id: int, max_msg_id: int, new_text: str) -> None:
        if not self.is_connected or not self.client:
            return
        await self.client.edit_message(chat_id=max_chat_id, message_id=max_msg_id, text=new_text)

    async def send_reaction_to_max(self, max_chat_id: int, max_msg_id: int, emoji: str) -> None:
        if not self.is_connected or not self.client:
            return
        await self.client.add_reaction(chat_id=max_chat_id, message_id=max_msg_id, reaction=emoji)
