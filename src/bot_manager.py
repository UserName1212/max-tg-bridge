import asyncio
import html
import io
import logging

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.filters import Command
from aiogram.types import (
    KeyboardButton,
    Message as TgMessage,
    MessageReactionUpdated,
    ReactionTypeEmoji,
    ReplyKeyboardMarkup,
)

from .db import Database

logger = logging.getLogger(__name__)

BTN_HISTORY = "📜 История"


class DedicatedBotRunner:
    def __init__(
        self,
        max_chat_id: int,
        owner_tg_id: int,
        bot: Bot,
        bot_username: str,
        dp: Dispatcher,
        task: asyncio.Task,
    ) -> None:
        self.max_chat_id = max_chat_id
        self.owner_tg_id = owner_tg_id
        self.bot = bot
        self.bot_username = bot_username
        self.dp = dp
        self.task = task


class BotManager:
    """Manages dedicated per-chat Telegram bots."""

    def __init__(
        self,
        db: Database,
        main_bot_id: int | None = None,
        api_server: TelegramAPIServer | None = None,
    ) -> None:
        self.db = db
        self.main_bot_id = main_bot_id
        self.api_server = api_server
        self.bridge = None  # Set after MaxBridge is constructed
        self._runners: dict[int, DedicatedBotRunner] = {}
        self._bots_by_id: dict[int, Bot] = {}

    def get_runner(self, max_chat_id: int) -> DedicatedBotRunner | None:
        return self._runners.get(max_chat_id)

    def get_bot_by_id(self, bot_id: int) -> Bot | None:
        return self._bots_by_id.get(bot_id)

    async def start_all_from_db(self) -> None:
        for row in await self.db.list_chat_bots():
            try:
                await self.attach_bot(
                    max_chat_id=row["max_chat_id"],
                    bot_token=row["bot_token"],
                    owner_tg_id=row["owner_tg_id"],
                    save_to_db=False,
                )
            except Exception as exc:
                logger.error(
                    "Failed to start dedicated bot for chat %s (@%s): %s",
                    row["max_chat_id"],
                    row["bot_username"],
                    exc,
                )

    async def attach_bot(
        self,
        max_chat_id: int,
        bot_token: str,
        owner_tg_id: int,
        save_to_db: bool = True,
    ) -> str:
        """Validate token, start dedicated polling, and optionally persist to DB. Returns bot username."""
        session = AiohttpSession(api=self.api_server, timeout=1200) if self.api_server else None
        sub_bot = Bot(token=bot_token.strip(), session=session)
        try:
            me = await sub_bot.get_me()
        except Exception:
            await sub_bot.session.close()
            raise

        bot_username = me.username or str(me.id)

        if self.main_bot_id is not None and me.id == self.main_bot_id:
            await sub_bot.session.close()
            raise ValueError("Нельзя прикрепить основного бота. Создайте отдельного бота в @BotFather.")

        if save_to_db:
            clean_token = bot_token.strip()
            for existing in await self.db.list_chat_bots():
                if existing["max_chat_id"] != max_chat_id and (
                    existing["bot_token"] == clean_token or existing["bot_username"] == bot_username
                ):
                    await sub_bot.session.close()
                    other_title = (
                        await self.bridge.get_chat_title(existing["max_chat_id"])
                        if (self.bridge and self.bridge.is_connected)
                        else f"Chat {existing['max_chat_id']}"
                    )
                    raise ValueError(
                        f"Бот @{bot_username} уже привязан к чату «{other_title}». "
                        "Сначала отвяжите его там или используйте токен другого бота."
                    )

        # Stop previous runner for this chat if any
        await self.detach_bot(max_chat_id, remove_from_db=False)

        if save_to_db:
            await self.db.set_chat_bot(
                max_chat_id=max_chat_id,
                bot_token=bot_token.strip(),
                bot_username=bot_username,
                owner_tg_id=owner_tg_id,
            )

        dp = Dispatcher()
        dp.include_router(self._build_dedicated_router(sub_bot, max_chat_id, owner_tg_id))

        task = asyncio.create_task(
            self._run_polling(dp, sub_bot, max_chat_id, bot_username),
            name=f"dedicated-bot-{max_chat_id}",
        )
        runner = DedicatedBotRunner(
            max_chat_id=max_chat_id,
            owner_tg_id=owner_tg_id,
            bot=sub_bot,
            bot_username=bot_username,
            dp=dp,
            task=task,
        )
        self._runners[max_chat_id] = runner
        self._bots_by_id[sub_bot.id] = sub_bot
        logger.info("Started dedicated bot @%s for MAX chat %s (owner=%s)", bot_username, max_chat_id, owner_tg_id)
        return bot_username

    async def _run_polling(self, dp: Dispatcher, sub_bot: Bot, max_chat_id: int, username: str) -> None:
        try:
            await dp.start_polling(
                sub_bot,
                handle_signals=False,
                allowed_updates=["message", "edited_message", "message_reaction"],
            )
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.exception("Dedicated bot @%s (chat %s) crashed: %s", username, max_chat_id, exc)
        finally:
            await sub_bot.session.close()

    async def detach_bot(self, max_chat_id: int, remove_from_db: bool = True) -> None:
        runner = self._runners.pop(max_chat_id, None)
        if runner is not None:
            self._bots_by_id.pop(runner.bot.id, None)
            runner.task.cancel()
            try:
                await runner.task
            except asyncio.CancelledError:
                pass
            try:
                await runner.bot.session.close()
            except Exception:
                pass
        if remove_from_db:
            await self.db.delete_chat_bot(max_chat_id)

    async def stop_all(self) -> None:
        for cid in list(self._runners.keys()):
            await self.detach_bot(cid, remove_from_db=False)

    def _build_dedicated_router(self, sub_bot: Bot, max_chat_id: int, owner_tg_id: int) -> Router:
        router = Router()
        kb = ReplyKeyboardMarkup(
            keyboard=[[KeyboardButton(text=BTN_HISTORY)]],
            resize_keyboard=True,
        )

        async def _download(file_id: str) -> bytes:
            buf = io.BytesIO()
            file_ = await sub_bot.get_file(file_id, request_timeout=1200)
            await sub_bot.download_file(file_.file_path, destination=buf, timeout=1200)
            return buf.getvalue()

        @router.message(Command("start"))
        async def cmd_start(msg: TgMessage) -> None:
            if not msg.from_user or msg.from_user.id != owner_tg_id:
                await msg.answer("⛔ Доступ запрещён. Этот бот закреплён за другим пользователем.")
                return
            title = (
                await self.bridge.get_chat_title(max_chat_id)
                if (self.bridge and self.bridge.is_connected)
                else f"Chat {max_chat_id}"
            )
            await msg.answer(
                f"👋 Это ваш личный бот для чата <b>{html.escape(title)}</b> в MAX.\n\n"
                "Просто пишите сообщения, отправляйте фото, видео, кружочки, голосовые или стикеры — всё уйдёт напрямую собеседнику.",
                parse_mode="HTML",
                reply_markup=kb,
            )

        @router.message(Command("history"))
        @router.message(F.text == BTN_HISTORY)
        async def cmd_history(msg: TgMessage) -> None:
            if not msg.from_user or msg.from_user.id != owner_tg_id:
                return
            if not self.bridge or not self.bridge.is_connected:
                await msg.answer("🔴 MAX-клиент сейчас не подключён.")
                return
            title = await self.bridge.get_chat_title(max_chat_id)
            lines = await self.bridge.fetch_chat_history(max_chat_id, limit=10)
            if not lines:
                await msg.answer(f"В чате <b>{html.escape(title)}</b> пока нет сообщений.", parse_mode="HTML")
                return
            await msg.answer(
                f"📜 <b>Последние сообщения ({html.escape(title)}):</b>\n\n" + "\n".join(lines),
                parse_mode="HTML",
            )

        @router.edited_message()
        async def on_edited(msg: TgMessage) -> None:
            if not msg.from_user or msg.from_user.id != owner_tg_id or not self.bridge:
                return
            new_text = msg.text or msg.caption
            if not new_text:
                return
            mapped = await self.db.find_max_by_tg_msg(msg.chat.id, msg.message_id, bot_id=sub_bot.id)
            if not mapped:
                return
            _, max_msg_id_str = mapped
            try:
                await self.bridge.edit_in_max(max_chat_id, int(max_msg_id_str), new_text)
            except Exception as exc:
                logger.debug("Dedicated bot edit_in_max failed: %s", exc)

        @router.message_reaction()
        async def on_reaction(event: MessageReactionUpdated) -> None:
            if not event.user or event.user.id != owner_tg_id or not self.bridge:
                return
            mapped = await self.db.find_max_by_tg_msg(event.chat.id, event.message_id, bot_id=sub_bot.id)
            if not mapped:
                return
            _, max_msg_id_str = mapped
            for r in event.new_reaction:
                if isinstance(r, ReactionTypeEmoji):
                    try:
                        await self.bridge.send_reaction_to_max(max_chat_id, int(max_msg_id_str), r.emoji)
                    except Exception as exc:
                        logger.debug("Dedicated bot reaction failed: %s", exc)
                    break

        @router.message()
        async def on_message(msg: TgMessage) -> None:
            # Strict owner check: silently ignore anyone else
            if not msg.from_user or msg.from_user.id != owner_tg_id:
                return
            if not self.bridge or not self.bridge.is_connected:
                await msg.answer("🔴 MAX-клиент не подключён. Проверьте статус в основном боте.")
                return
            if msg.text and msg.text.startswith("/"):
                await msg.answer("Неизвестная команда. Просто напишите сообщение, чтобы отправить его в MAX.")
                return

            reply_to_max: int | None = None
            if msg.reply_to_message:
                mapped = await self.db.find_max_by_tg_msg(
                    msg.chat.id, msg.reply_to_message.message_id, bot_id=sub_bot.id
                )
                if mapped:
                    try:
                        reply_to_max = int(mapped[1])
                    except ValueError:
                        reply_to_max = None

            text = msg.text or msg.caption
            photo_bytes = None
            video_bytes = None
            video_note_bytes = None
            voice_bytes = None
            file_bytes = None

            try:
                if msg.photo:
                    photo_bytes = await _download(msg.photo[-1].file_id)
                elif msg.video:
                    video_bytes = await _download(msg.video.file_id)
                elif msg.video_note:
                    raw = await _download(msg.video_note.file_id)
                    video_note_bytes = (raw, msg.video_note.duration)
                elif msg.voice:
                    voice_bytes = await _download(msg.voice.file_id)
                elif msg.sticker:
                    if msg.sticker.is_video:
                        video_bytes = await _download(msg.sticker.file_id)
                    elif not msg.sticker.is_animated:
                        photo_bytes = await _download(msg.sticker.file_id)
                    else:
                        text = msg.sticker.emoji or "🎭 [стикер]"
                elif msg.document:
                    raw = await _download(msg.document.file_id)
                    file_bytes = (raw, msg.document.file_name or "file")

                sent = await self.bridge.send_to_max(
                    max_chat_id=max_chat_id,
                    text=text,
                    reply_to=reply_to_max,
                    photo_bytes=photo_bytes,
                    video_bytes=video_bytes,
                    video_note_bytes=video_note_bytes,
                    voice_bytes=voice_bytes,
                    file_bytes=file_bytes,
                )
                await self.db.save_message_map(
                    tg_chat_id=msg.chat.id,
                    tg_msg_id=msg.message_id,
                    max_chat_id=max_chat_id,
                    max_msg_id=sent.id,
                    bot_id=sub_bot.id,
                )
            except Exception as exc:
                logger.exception("Dedicated bot send_to_max failed: %s", exc)
                await msg.answer(f"❌ Не удалось отправить в MAX: <code>{html.escape(str(exc))}</code>", parse_mode="HTML")

        return router
