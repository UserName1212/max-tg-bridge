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
        tg_user_id: int,
        max_chat_id: int,
        bot: Bot,
        bot_username: str,
        dp: Dispatcher,
        task: asyncio.Task,
    ) -> None:
        self.tg_user_id = tg_user_id
        self.max_chat_id = max_chat_id
        self.bot = bot
        self.bot_username = bot_username
        self.dp = dp
        self.task = task


class BotManager:
    """Manages dedicated per-chat Telegram bots, isolated per Telegram user."""

    def __init__(
        self,
        db: Database,
        main_bot_id: int | None = None,
        api_server: TelegramAPIServer | None = None,
    ) -> None:
        self.db = db
        self.main_bot_id = main_bot_id
        self.api_server = api_server
        self.bridge_manager = None  # Set after BridgeManager is constructed
        self._runners: dict[tuple[int, int], DedicatedBotRunner] = {}
        self._bots_by_id: dict[int, Bot] = {}

    def get_runner(self, tg_user_id: int, max_chat_id: int) -> DedicatedBotRunner | None:
        return self._runners.get((tg_user_id, max_chat_id))

    def get_bot_by_id(self, bot_id: int) -> Bot | None:
        return self._bots_by_id.get(bot_id)

    async def start_all_from_db(self) -> None:
        for row in await self.db.list_chat_bots():
            try:
                await self.attach_bot(
                    tg_user_id=row["tg_user_id"],
                    max_chat_id=row["max_chat_id"],
                    bot_token=row["bot_token"],
                    save_to_db=False,
                )
            except Exception as exc:
                logger.error(
                    "Failed to start dedicated bot for user %s chat %s (@%s): %s",
                    row["tg_user_id"],
                    row["max_chat_id"],
                    row["bot_username"],
                    exc,
                )

    async def attach_bot(
        self,
        tg_user_id: int,
        max_chat_id: int,
        bot_token: str,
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
                if (existing["tg_user_id"], existing["max_chat_id"]) != (tg_user_id, max_chat_id) and (
                    existing["bot_token"] == clean_token or existing["bot_username"] == bot_username
                ):
                    await sub_bot.session.close()
                    raise ValueError(
                        f"Бот @{bot_username} уже привязан к другому чату. "
                        "Сначала отвяжите его там или используйте токен другого бота."
                    )

        await self.detach_bot(tg_user_id, max_chat_id, remove_from_db=False)

        if save_to_db:
            await self.db.set_chat_bot(
                tg_user_id=tg_user_id,
                max_chat_id=max_chat_id,
                bot_token=bot_token.strip(),
                bot_username=bot_username,
            )

        dp = Dispatcher()
        dp.include_router(self._build_dedicated_router(sub_bot, tg_user_id, max_chat_id))

        task = asyncio.create_task(
            self._run_polling(dp, sub_bot, tg_user_id, max_chat_id, bot_username),
            name=f"dedicated-bot-{tg_user_id}-{max_chat_id}",
        )
        runner = DedicatedBotRunner(
            tg_user_id=tg_user_id,
            max_chat_id=max_chat_id,
            bot=sub_bot,
            bot_username=bot_username,
            dp=dp,
            task=task,
        )
        self._runners[(tg_user_id, max_chat_id)] = runner
        self._bots_by_id[sub_bot.id] = sub_bot
        logger.info("Started dedicated bot @%s for user %s MAX chat %s", bot_username, tg_user_id, max_chat_id)
        return bot_username

    async def _run_polling(
        self, dp: Dispatcher, sub_bot: Bot, tg_user_id: int, max_chat_id: int, username: str
    ) -> None:
        try:
            await dp.start_polling(
                sub_bot,
                handle_signals=False,
                allowed_updates=["message", "edited_message", "message_reaction"],
            )
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.exception("Dedicated bot @%s (user %s chat %s) crashed: %s", username, tg_user_id, max_chat_id, exc)
        finally:
            await sub_bot.session.close()

    async def detach_bot(self, tg_user_id: int, max_chat_id: int, remove_from_db: bool = True) -> None:
        runner = self._runners.pop((tg_user_id, max_chat_id), None)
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
            await self.db.delete_chat_bot(tg_user_id, max_chat_id)

    async def detach_user_bots(self, tg_user_id: int, remove_from_db: bool = True) -> None:
        for uid, cid in [k for k in self._runners if k[0] == tg_user_id]:
            await self.detach_bot(uid, cid, remove_from_db=remove_from_db)

    async def stop_all(self) -> None:
        for uid, cid in list(self._runners.keys()):
            await self.detach_bot(uid, cid, remove_from_db=False)

    def _build_dedicated_router(self, sub_bot: Bot, tg_user_id: int, max_chat_id: int) -> Router:
        router = Router()
        kb = ReplyKeyboardMarkup(
            keyboard=[[KeyboardButton(text=BTN_HISTORY)]],
            resize_keyboard=True,
        )

        def _get_session():
            if not self.bridge_manager:
                return None
            return self.bridge_manager.get_session(tg_user_id)

        async def _download(file_id: str) -> bytes:
            buf = io.BytesIO()
            file_ = await sub_bot.get_file(file_id, request_timeout=1200)
            await sub_bot.download_file(file_.file_path, destination=buf, timeout=1200)
            return buf.getvalue()

        @router.message(Command("start"))
        async def cmd_start(msg: TgMessage) -> None:
            if not msg.from_user or msg.from_user.id != tg_user_id:
                await msg.answer("⛔ Доступ запрещён. Этот бот закреплён за другим пользователем.")
                return
            sess = _get_session()
            title = (
                await sess.get_chat_title(max_chat_id)
                if (sess and sess.is_connected)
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
            if not msg.from_user or msg.from_user.id != tg_user_id:
                return
            sess = _get_session()
            if not sess or not sess.is_connected:
                await msg.answer("🔴 Ваш MAX-аккаунт сейчас не подключён.")
                return
            title = await sess.get_chat_title(max_chat_id)
            lines = await sess.fetch_chat_history(max_chat_id, limit=10)
            if not lines:
                await msg.answer(f"В чате <b>{html.escape(title)}</b> пока нет сообщений.", parse_mode="HTML")
                return
            await msg.answer(
                f"📜 <b>Последние сообщения ({html.escape(title)}):</b>\n\n" + "\n".join(lines),
                parse_mode="HTML",
            )

        @router.edited_message()
        async def on_edited(msg: TgMessage) -> None:
            if not msg.from_user or msg.from_user.id != tg_user_id:
                return
            sess = _get_session()
            if not sess:
                return
            new_text = msg.text or msg.caption
            if not new_text:
                return
            mapped = await self.db.find_max_by_tg_msg(msg.chat.id, msg.message_id, bot_id=sub_bot.id)
            if not mapped:
                return
            try:
                await sess.edit_in_max(max_chat_id, int(mapped[1]), new_text)
            except Exception as exc:
                logger.debug("Dedicated bot edit_in_max failed: %s", exc)

        @router.message_reaction()
        async def on_reaction(event: MessageReactionUpdated) -> None:
            if not event.user or event.user.id != tg_user_id:
                return
            sess = _get_session()
            if not sess:
                return
            mapped = await self.db.find_max_by_tg_msg(event.chat.id, event.message_id, bot_id=sub_bot.id)
            if not mapped:
                return
            for r in event.new_reaction:
                if isinstance(r, ReactionTypeEmoji):
                    try:
                        await sess.send_reaction_to_max(max_chat_id, int(mapped[1]), r.emoji)
                    except Exception as exc:
                        logger.debug("Dedicated bot reaction failed: %s", exc)
                    break

        @router.message()
        async def on_message(msg: TgMessage) -> None:
            if not msg.from_user or msg.from_user.id != tg_user_id:
                return
            sess = _get_session()
            if not sess or not sess.is_connected:
                await msg.answer("🔴 Ваш MAX-аккаунт не подключён. Войдите через /login в основном боте.")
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

                sent = await sess.send_to_max(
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
                    tg_user_id=tg_user_id,
                )
            except Exception as exc:
                logger.exception("Dedicated bot send_to_max failed: %s", exc)
                await msg.answer(f"❌ Не удалось отправить в MAX: <code>{html.escape(str(exc))}</code>", parse_mode="HTML")

        return router
