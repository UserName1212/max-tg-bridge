import html
import io
import logging

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message as TgMessage,
    MessageReactionUpdated,
    ReactionTypeEmoji,
    ReplyKeyboardMarkup,
)

from .bot_manager import BotManager
from .db import Database
from .max_bridge import BridgeManager

logger = logging.getLogger(__name__)

BTN_CHATS = "💬 Чаты"
BTN_NEW_CHAT = "✉️ Новый чат"
BTN_HISTORY = "📜 История"
BTN_BOTS = "🤖 Боты чатов"
BTN_STATUS = "📊 Статус"
BTN_SETTINGS = "⚙️ Настройки"
BTN_CANCEL = "❌ Отмена"


def main_menu_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_CHATS), KeyboardButton(text=BTN_NEW_CHAT)],
            [KeyboardButton(text=BTN_HISTORY), KeyboardButton(text=BTN_BOTS)],
            [KeyboardButton(text=BTN_STATUS), KeyboardButton(text=BTN_SETTINGS)],
        ],
        resize_keyboard=True,
    )


def build_router(
    bot: Bot, db: Database, bridge_manager: BridgeManager, bot_manager: BotManager
) -> Router:
    router = Router()
    awaiting_phone: set[int] = set()
    awaiting_bot_token: dict[int, int] = {}  # tg_user_id -> max_chat_id
    awaiting_access_add: set[int] = set()

    async def is_admin(user_id: int | None) -> bool:
        if user_id is None:
            return False
        owner_id = await db.get_int_setting("owner_id")
        return owner_id == user_id

    async def is_allowed(user_id: int | None) -> bool:
        if user_id is None:
            return False
        return await db.is_user_allowed(user_id)

    async def _do_write(msg: TgMessage, user_id: int, phone: str) -> None:
        sess = bridge_manager.get_session(user_id)
        if not sess.is_connected:
            await msg.answer(
                "🔴 Ваш аккаунт MAX не подключён. Сначала войдите через <code>/login +7...</code>",
                parse_mode="HTML",
                reply_markup=main_menu_keyboard(),
            )
            return

        try:
            _chat_id, name, topic_id = await sess.start_dialog_by_phone(phone)
            if topic_id is not None:
                await msg.answer(
                    f"✅ Найден контакт <b>{html.escape(name)}</b>. Создана/открыта тема в вашей группе.",
                    parse_mode="HTML",
                    reply_markup=main_menu_keyboard(),
                )
            else:
                await msg.answer(
                    f"✅ Найден контакт <b>{html.escape(name)}</b> (активный чат переключён на него).\n"
                    "Можете сразу писать сообщение сюда — оно уйдёт ему в MAX.",
                    parse_mode="HTML",
                    reply_markup=main_menu_keyboard(),
                )
        except Exception as exc:
            logger.warning("search_by_phone failed for %s: %s", phone, exc)
            await msg.answer(
                f"❌ Не удалось найти пользователя с номером <code>{html.escape(phone)}</code>:\n"
                f"<code>{html.escape(str(exc))}</code>",
                parse_mode="HTML",
                reply_markup=main_menu_keyboard(),
            )

    async def _send_chats(target_msg: TgMessage, user_id: int) -> None:
        sess = bridge_manager.get_session(user_id)
        if not sess.is_connected:
            await target_msg.answer(
                "🔴 Ваш MAX-аккаунт не подключён. Выполните <code>/login +7...</code>",
                parse_mode="HTML",
            )
            return

        chats = await sess.list_chats(limit=20)
        if not chats:
            await target_msg.answer(
                "Чаты не найдены. Нажмите <b>✉️ Новый чат</b>, чтобы написать кому-то по номеру телефона.",
                parse_mode="HTML",
            )
            return

        active_id = await db.get_user_int(user_id, "active_max_chat_id")
        buttons = [
            [
                InlineKeyboardButton(
                    text=("✅ " if cid == active_id else "") + title[:38],
                    callback_data=f"sel_chat:{cid}",
                )
            ]
            for cid, title in chats
        ]
        buttons.append([InlineKeyboardButton(text="✉️ Написать по номеру", callback_data="act:new_chat")])
        await target_msg.answer(
            "Выберите активный чат MAX:",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
        )

    @router.message(Command("start"))
    async def cmd_start(msg: TgMessage) -> None:
        if not msg.from_user:
            return
        owner_id = await db.get_int_setting("owner_id")
        if owner_id is None:
            await db.set_setting("owner_id", str(msg.from_user.id))
            owner_id = msg.from_user.id
        elif not await is_allowed(msg.from_user.id):
            await msg.answer("⛔ Доступ запрещён. Попросите администратора открыть вам доступ.")
            return

        awaiting_phone.discard(msg.from_user.id)
        sess = bridge_manager.get_session(msg.from_user.id)
        status = "🟢 Подключён" if sess.is_connected else "🔴 Не подключён"
        await msg.answer(
            "👋 <b>MAX ↔ Telegram мост</b>\n\n"
            f"Статус вашего MAX: {status}\n"
            f"Ваш Telegram ID: <code>{msg.from_user.id}</code>\n\n"
            "Используйте кнопки внизу или команды:\n"
            "• <code>/login +79991234567</code> — вход в <b>свой</b> аккаунт MAX\n"
            "• <code>/write +79991234567</code> (или <code>/newchat</code>) — написать по номеру\n"
            "• <code>/chats</code> — список ваших чатов MAX\n"
            "• <code>/history</code> — последние 10 сообщений активного чата\n"
            "• <code>/bots</code> — прикрепить отдельного бота к чату\n"
            "• <code>/bind</code> — привязать группу с темами\n\n"
            "💡 У каждого пользователя свой изолированный аккаунт MAX. Поддерживаются медиа, кружочки, стикеры, ответы, правки и реакции.",
            parse_mode="HTML",
            reply_markup=main_menu_keyboard(),
        )

    @router.message(Command("login"))
    async def cmd_login(msg: TgMessage, command: CommandObject) -> None:
        if not msg.from_user or not await is_allowed(msg.from_user.id):
            return
        phone = (command.args or "").strip()
        if not phone or not phone.startswith("+"):
            await msg.answer(
                "Укажите номер телефона в международном формате, например:\n"
                "<code>/login +79991234567</code>",
                parse_mode="HTML",
            )
            return

        await msg.answer(f"⏳ Подключаюсь к MAX для номера <code>{html.escape(phone)}</code>...", parse_mode="HTML")
        await bridge_manager.get_session(msg.from_user.id).start_client(phone)

    @router.message(Command("logout"))
    async def cmd_logout(msg: TgMessage) -> None:
        if not msg.from_user or not await is_allowed(msg.from_user.id):
            return
        sess = bridge_manager.get_session(msg.from_user.id)
        await sess.stop()
        await db.set_user_setting(msg.from_user.id, "max_phone", None)
        sess.clear_session_files()
        await msg.answer("🚪 Ваша сессия MAX удалена.", reply_markup=main_menu_keyboard())

    @router.message(Command("status"))
    @router.message(F.text == BTN_STATUS)
    async def cmd_status(msg: TgMessage) -> None:
        if not msg.from_user or not await is_allowed(msg.from_user.id):
            return
        uid = msg.from_user.id
        sess = bridge_manager.get_session(uid)
        status = "🟢 Подключён" if sess.is_connected else "🔴 Не подключён"
        phone = await db.get_user_setting(uid, "max_phone") or "не задан"
        forum_id = await db.get_user_int(uid, "forum_chat_id")
        active_id = await db.get_user_int(uid, "active_max_chat_id")
        active_title = (
            await sess.get_chat_title(active_id)
            if (active_id and sess.is_connected)
            else str(active_id or "не выбран")
        )

        await msg.answer(
            f"<b>Статус вашего моста</b>\n"
            f"• MAX: {status}\n"
            f"• Телефон: <code>{html.escape(phone)}</code>\n"
            f"• Режим тем (группа): <code>{forum_id or 'выкл (личка)'}</code>\n"
            f"• Активный чат: <b>{html.escape(active_title)}</b>",
            parse_mode="HTML",
            reply_markup=main_menu_keyboard(),
        )

    @router.message(Command("chats"))
    @router.message(F.text == BTN_CHATS)
    async def cmd_chats(msg: TgMessage) -> None:
        if not msg.from_user or not await is_allowed(msg.from_user.id):
            return
        await _send_chats(msg, msg.from_user.id)

    @router.message(Command("history"))
    @router.message(F.text == BTN_HISTORY)
    async def cmd_history(msg: TgMessage) -> None:
        if not msg.from_user or not await is_allowed(msg.from_user.id):
            return
        uid = msg.from_user.id
        sess = bridge_manager.get_session(uid)
        if not sess.is_connected:
            await msg.answer("🔴 Ваш MAX-аккаунт не подключён. Выполните <code>/login +7...</code>", parse_mode="HTML")
            return
        max_chat_id = None
        if msg.message_thread_id:
            max_chat_id = await db.get_max_chat_by_topic(uid, msg.message_thread_id)
        if max_chat_id is None:
            max_chat_id = await db.get_user_int(uid, "active_max_chat_id")
        if max_chat_id is None:
            await msg.answer("Сначала выберите чат через <b>💬 Чаты</b>.", parse_mode="HTML")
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

    @router.message(Command("write"))
    @router.message(Command("newchat"))
    async def cmd_write(msg: TgMessage, command: CommandObject) -> None:
        if not msg.from_user or not await is_allowed(msg.from_user.id):
            return
        phone = (command.args or "").strip()
        if not phone:
            awaiting_phone.add(msg.from_user.id)
            await msg.answer(
                "📱 Введите номер телефона для поиска в MAX (например, <code>+79526583682</code>):",
                parse_mode="HTML",
                reply_markup=ReplyKeyboardMarkup(
                    keyboard=[[KeyboardButton(text=BTN_CANCEL)]],
                    resize_keyboard=True,
                ),
            )
            return
        await _do_write(msg, msg.from_user.id, phone)

    @router.message(F.text == BTN_NEW_CHAT)
    async def btn_new_chat(msg: TgMessage) -> None:
        if not msg.from_user or not await is_allowed(msg.from_user.id):
            return
        awaiting_phone.add(msg.from_user.id)
        await msg.answer(
            "📱 Введите номер телефона контакта в MAX (например, <code>+79526583682</code>):",
            parse_mode="HTML",
            reply_markup=ReplyKeyboardMarkup(
                keyboard=[[KeyboardButton(text=BTN_CANCEL)]],
                resize_keyboard=True,
            ),
        )

    @router.message(F.text == BTN_CANCEL)
    async def btn_cancel(msg: TgMessage) -> None:
        if not msg.from_user or not await is_allowed(msg.from_user.id):
            return
        awaiting_phone.discard(msg.from_user.id)
        awaiting_bot_token.pop(msg.from_user.id, None)
        awaiting_access_add.discard(msg.from_user.id)
        await msg.answer("Отменено.", reply_markup=main_menu_keyboard())

    # --- Admin-only access management ---
    async def _send_access_menu(target_msg: TgMessage) -> None:
        users = await db.list_allowed_users()
        buttons = [
            [InlineKeyboardButton(text=f"❌ {u['label']} ({u['user_id']})", callback_data=f"acc_del:{u['user_id']}")]
            for u in users
        ]
        buttons.append([InlineKeyboardButton(text="➕ Добавить пользователя (Контакт / ID)", callback_data="acc_add")])
        text = (
            "👥 <b>Доступ к боту (мультиаккаунт)</b>\n\n"
            f"Допущено пользователей: <b>{len(users)}</b>\n"
            "• У каждого пользователя будет <b>свой</b> аккаунт MAX (через <code>/login</code>), свой список чатов и свои боты.\n"
            "• Чтобы выдать доступ, нажмите кнопку ниже или просто отправьте сюда <b>Контакт</b> пользователя."
        )
        await target_msg.answer(text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))

    @router.message(Command("access"))
    async def cmd_access(msg: TgMessage) -> None:
        if not await is_admin(msg.from_user.id if msg.from_user else None):
            return
        await _send_access_menu(msg)

    @router.message(Command("allow"))
    async def cmd_allow(msg: TgMessage, command: CommandObject) -> None:
        if not await is_admin(msg.from_user.id if msg.from_user else None):
            return
        args = (command.args or "").strip().split(maxsplit=1)
        if not args or not args[0].lstrip("-").isdigit():
            await msg.answer("Использование: <code>/allow 123456789 Имя</code> или просто отправьте контакт боту.", parse_mode="HTML")
            return
        uid = int(args[0])
        label = args[1] if len(args) > 1 else f"User {uid}"
        await db.add_allowed_user(uid, label)
        await msg.answer(f"✅ Доступ открыт для <b>{html.escape(label)}</b> (ID <code>{uid}</code>).", parse_mode="HTML")

    @router.message(Command("revoke"))
    async def cmd_revoke(msg: TgMessage, command: CommandObject) -> None:
        if not await is_admin(msg.from_user.id if msg.from_user else None):
            return
        arg = (command.args or "").strip()
        if not arg.lstrip("-").isdigit():
            await msg.answer("Использование: <code>/revoke 123456789</code>", parse_mode="HTML")
            return
        uid = int(arg)
        await db.remove_allowed_user(uid)
        await bridge_manager.stop_user(uid)
        await msg.answer(f"🚫 Доступ закрыт и сессия остановлена для ID <code>{uid}</code>.", parse_mode="HTML")

    @router.callback_query(F.data == "acc_add")
    async def cb_acc_add(cb: CallbackQuery) -> None:
        if not await is_admin(cb.from_user.id):
            await cb.answer("Только админ может управлять доступом", show_alert=True)
            return
        awaiting_access_add.add(cb.from_user.id)
        await cb.answer()
        if cb.message:
            await cb.message.answer(
                "👤 Отправьте <b>Контакт</b> пользователя (через скрепку → Контакт) "
                "или введите его <b>Telegram ID</b> (число):",
                parse_mode="HTML",
                reply_markup=ReplyKeyboardMarkup(
                    keyboard=[[KeyboardButton(text=BTN_CANCEL)]],
                    resize_keyboard=True,
                ),
            )

    @router.callback_query(F.data.startswith("acc_del:"))
    async def cb_acc_del(cb: CallbackQuery) -> None:
        if not await is_admin(cb.from_user.id):
            await cb.answer("Только админ может управлять доступом", show_alert=True)
            return
        uid = int(cb.data.split(":", 1)[1])
        await db.remove_allowed_user(uid)
        await bridge_manager.stop_user(uid)
        await cb.answer("Доступ закрыт")
        if cb.message:
            await cb.message.edit_text(f"🚫 Доступ закрыт для ID <code>{uid}</code>.", parse_mode="HTML")

    # --- Per-chat dedicated bots (per user) ---
    async def _send_bots_menu(target_msg: TgMessage, user_id: int) -> None:
        sess = bridge_manager.get_session(user_id)
        chats = await sess.list_chats(limit=20)
        if not chats:
            await target_msg.answer(
                "Чаты не найдены. Сначала войдите в MAX (<code>/login</code>) и откройте диалог через <b>✉️ Новый чат</b>.",
                parse_mode="HTML",
            )
            return
        attached = {b["max_chat_id"]: b for b in await db.list_chat_bots(tg_user_id=user_id)}
        buttons = []
        for cid, title in chats:
            info = attached.get(cid)
            label = f"🤖 {title[:26]} (@{info['bot_username']})" if info else f"➕ {title[:36]}"
            buttons.append([InlineKeyboardButton(text=label, callback_data=f"bot_chat:{cid}")])
        await target_msg.answer(
            "<b>Отдельные боты для ваших чатов MAX</b>\n"
            "Выберите чат, чтобы прикрепить к нему отдельного Telegram-бота (или отвязать существующего):",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
        )

    @router.message(Command("bots"))
    @router.message(F.text == BTN_BOTS)
    async def cmd_bots(msg: TgMessage) -> None:
        if not msg.from_user or not await is_allowed(msg.from_user.id):
            return
        await _send_bots_menu(msg, msg.from_user.id)

    @router.callback_query(F.data.startswith("bot_chat:"))
    async def cb_bot_chat(cb: CallbackQuery) -> None:
        uid = cb.from_user.id
        if not await is_allowed(uid):
            await cb.answer("Нет доступа", show_alert=True)
            return
        cid = int(cb.data.split(":", 1)[1])
        sess = bridge_manager.get_session(uid)
        title = await sess.get_chat_title(cid) if sess.is_connected else f"Chat {cid}"
        info = await db.get_chat_bot(uid, cid)
        await cb.answer()

        if info:
            buttons = [
                [InlineKeyboardButton(text="🔄 Заменить токен", callback_data=f"bot_set:{cid}")],
                [InlineKeyboardButton(text="🗑 Отвязать бота", callback_data=f"bot_del:{cid}")],
                [InlineKeyboardButton(text="⬅️ Назад", callback_data="act:bots")],
            ]
            if cb.message:
                await cb.message.edit_text(
                    f"🤖 К чату <b>{html.escape(title)}</b> привязан бот @{html.escape(info['bot_username'])}.\n"
                    f"Доступ разрешён только вам (ID <code>{uid}</code>).",
                    parse_mode="HTML",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
                )
        else:
            awaiting_bot_token[uid] = cid
            if cb.message:
                await cb.message.answer(
                    f"🔑 Отправьте токен Telegram-бота (из @BotFather), которого нужно закрепить за чатом <b>{html.escape(title)}</b>:",
                    parse_mode="HTML",
                    reply_markup=ReplyKeyboardMarkup(
                        keyboard=[[KeyboardButton(text=BTN_CANCEL)]],
                        resize_keyboard=True,
                    ),
                )

    @router.callback_query(F.data.startswith("bot_set:"))
    async def cb_bot_set(cb: CallbackQuery) -> None:
        uid = cb.from_user.id
        if not await is_allowed(uid):
            await cb.answer("Нет доступа", show_alert=True)
            return
        cid = int(cb.data.split(":", 1)[1])
        sess = bridge_manager.get_session(uid)
        title = await sess.get_chat_title(cid) if sess.is_connected else f"Chat {cid}"
        awaiting_bot_token[uid] = cid
        await cb.answer()
        if cb.message:
            await cb.message.answer(
                f"🔑 Отправьте новый токен Telegram-бота для чата <b>{html.escape(title)}</b>:",
                parse_mode="HTML",
                reply_markup=ReplyKeyboardMarkup(
                    keyboard=[[KeyboardButton(text=BTN_CANCEL)]],
                    resize_keyboard=True,
                ),
            )

    @router.callback_query(F.data.startswith("bot_del:"))
    async def cb_bot_del(cb: CallbackQuery) -> None:
        uid = cb.from_user.id
        if not await is_allowed(uid):
            await cb.answer("Нет доступа", show_alert=True)
            return
        cid = int(cb.data.split(":", 1)[1])
        await bot_manager.detach_bot(uid, cid, remove_from_db=True)
        await cb.answer("Бот отвязан")
        if cb.message:
            await cb.message.edit_text(
                "✅ Выделенный бот отвязан. Уведомления из этого чата снова будут приходить сюда."
            )

    @router.message(F.text == BTN_SETTINGS)
    async def btn_settings(msg: TgMessage) -> None:
        if not msg.from_user or not await is_allowed(msg.from_user.id):
            return
        uid = msg.from_user.id
        forum_id = await db.get_user_int(uid, "forum_chat_id")
        buttons = [
            [InlineKeyboardButton(text="🔄 Обновить список чатов", callback_data="act:chats")],
        ]
        if await is_admin(uid):
            buttons.append([InlineKeyboardButton(text="👥 Доступ к боту", callback_data="act:access")])
        if forum_id:
            buttons.append([InlineKeyboardButton(text="🔓 Отвязать группу с темами", callback_data="act:unbind")])
        buttons.append([InlineKeyboardButton(text="🚪 Выйти из своего аккаунта MAX", callback_data="act:logout")])

        await msg.answer(
            "<b>Настройки вашего моста</b>\n"
            "Для включения режима «одна тема = один чат» добавьте бота админом в свою группу с темами и отправьте там <code>/bind</code>.",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
        )

    @router.callback_query(F.data.startswith("sel_chat:"))
    async def cb_select_chat(cb: CallbackQuery) -> None:
        uid = cb.from_user.id
        if not await is_allowed(uid):
            await cb.answer("Нет доступа", show_alert=True)
            return
        cid = int(cb.data.split(":", 1)[1])
        await db.set_user_setting(uid, "active_max_chat_id", str(cid))
        sess = bridge_manager.get_session(uid)
        title = await sess.get_chat_title(cid) if sess.is_connected else str(cid)
        await cb.answer(f"Выбран: {title}")
        if cb.message:
            await cb.message.edit_text(f"✅ Активный чат MAX: <b>{html.escape(title)}</b>", parse_mode="HTML")

    @router.callback_query(F.data.startswith("act:"))
    async def cb_action(cb: CallbackQuery) -> None:
        uid = cb.from_user.id
        if not await is_allowed(uid):
            await cb.answer("Нет доступа", show_alert=True)
            return
        action = cb.data.split(":", 1)[1]
        await cb.answer()
        if action == "new_chat" and cb.message:
            awaiting_phone.add(uid)
            await cb.message.answer(
                "📱 Введите номер телефона контакта в MAX (например, <code>+79526583682</code>):",
                parse_mode="HTML",
                reply_markup=ReplyKeyboardMarkup(
                    keyboard=[[KeyboardButton(text=BTN_CANCEL)]],
                    resize_keyboard=True,
                ),
            )
        elif action == "chats" and cb.message:
            await _send_chats(cb.message, uid)
        elif action == "access" and cb.message:
            if await is_admin(uid):
                await _send_access_menu(cb.message)
        elif action == "bots" and cb.message:
            await _send_bots_menu(cb.message, uid)
        elif action == "unbind" and cb.message:
            await db.set_user_setting(uid, "forum_chat_id", None)
            await cb.message.answer("✅ Режим группы отключён.", reply_markup=main_menu_keyboard())
        elif action == "logout" and cb.message:
            sess = bridge_manager.get_session(uid)
            await sess.stop()
            await db.set_user_setting(uid, "max_phone", None)
            sess.clear_session_files()
            await cb.message.answer("🚪 Ваша сессия MAX удалена.", reply_markup=main_menu_keyboard())

    @router.message(Command("bind"))
    async def cmd_bind(msg: TgMessage) -> None:
        if not msg.from_user or not await is_allowed(msg.from_user.id):
            return
        if msg.chat.type not in ("group", "supergroup") or not getattr(msg.chat, "is_forum", False):
            await msg.answer(
                "⚠️ Эту команду нужно отправить внутри супергруппы с включёнными <b>Темы (Topics)</b>, где бот назначен администратором.",
                parse_mode="HTML",
            )
            return
        await db.set_user_setting(msg.from_user.id, "forum_chat_id", str(msg.chat.id))
        await msg.answer("✅ Группа привязана! Теперь для каждого вашего чата из MAX здесь будет создаваться отдельная тема.")

    @router.message(Command("unbind"))
    async def cmd_unbind(msg: TgMessage) -> None:
        if not msg.from_user or not await is_allowed(msg.from_user.id):
            return
        await db.set_user_setting(msg.from_user.id, "forum_chat_id", None)
        await msg.answer("✅ Режим группы отключён. Сообщения снова будут приходить в личку с ботом.")

    async def _download_tg_file(file_id: str) -> bytes:
        buf = io.BytesIO()
        file_ = await bot.get_file(file_id, request_timeout=1200)
        await bot.download_file(file_.file_path, destination=buf, timeout=1200)
        return buf.getvalue()

    @router.edited_message()
    async def on_tg_edited(msg: TgMessage) -> None:
        if not msg.from_user or not await is_allowed(msg.from_user.id):
            return
        new_text = msg.text or msg.caption
        if not new_text:
            return
        mapped = await db.find_max_by_tg_msg(msg.chat.id, msg.message_id)
        if not mapped:
            return
        sess = bridge_manager.get_session(msg.from_user.id)
        try:
            await sess.edit_in_max(mapped[0], int(mapped[1]), new_text)
        except Exception as exc:
            logger.debug("Failed to edit message in MAX: %s", exc)

    @router.message_reaction()
    async def on_tg_reaction(event: MessageReactionUpdated) -> None:
        if not event.user or not await is_allowed(event.user.id):
            return
        mapped = await db.find_max_by_tg_msg(event.chat.id, event.message_id)
        if not mapped:
            return
        sess = bridge_manager.get_session(event.user.id)
        for r in event.new_reaction:
            if isinstance(r, ReactionTypeEmoji):
                try:
                    await sess.send_reaction_to_max(mapped[0], int(mapped[1]), r.emoji)
                except Exception as exc:
                    logger.debug("Failed to send reaction to MAX: %s", exc)
                break

    @router.message()
    async def on_tg_message(msg: TgMessage) -> None:
        if not msg.from_user or not await is_allowed(msg.from_user.id):
            return

        uid = msg.from_user.id

        # 0. Admin sending a Telegram Contact grants access immediately
        if msg.contact and await is_admin(uid):
            awaiting_access_add.discard(uid)
            target_uid = msg.contact.user_id
            if not target_uid:
                await msg.answer(
                    "⚠️ У этого контакта нет привязанного Telegram ID. Пришлите числовой Telegram ID пользователя.",
                    reply_markup=main_menu_keyboard(),
                )
                return
            label = " ".join(p for p in [msg.contact.first_name, msg.contact.last_name] if p) or f"User {target_uid}"
            await db.add_allowed_user(target_uid, label)
            await msg.answer(
                f"✅ Доступ к боту открыт для <b>{html.escape(label)}</b> (ID <code>{target_uid}</code>).\n"
                "Теперь он может нажать /start и подключить <b>свой</b> аккаунт MAX через <code>/login</code>.",
                parse_mode="HTML",
                reply_markup=main_menu_keyboard(),
            )
            return

        # 0b. Admin entering numeric Telegram ID to grant access
        if uid in awaiting_access_add and msg.text:
            awaiting_access_add.discard(uid)
            raw_id = msg.text.strip()
            if not raw_id.lstrip("-").isdigit():
                await msg.answer("❌ Ожидался числовой Telegram ID или контакт.", reply_markup=main_menu_keyboard())
                return
            target_uid = int(raw_id)
            await db.add_allowed_user(target_uid, f"User {target_uid}")
            await msg.answer(
                f"✅ Доступ к боту открыт для ID <code>{target_uid}</code>.\n"
                "Теперь он может нажать /start и подключить <b>свой</b> аккаунт MAX через <code>/login</code>.",
                parse_mode="HTML",
                reply_markup=main_menu_keyboard(),
            )
            return

        sess = bridge_manager.get_session(uid)

        # 1. Check if this user's MAX auth is waiting for SMS code or 2FA password
        if sess.awaiting_input_kind and msg.text:
            if sess.provide_input(msg.text):
                await msg.answer("✅ Принято, проверяю...")
                return

        # 2. Check if waiting for phone number after pressing "✉️ Новый чат"
        if uid in awaiting_phone and msg.text:
            awaiting_phone.discard(uid)
            await _do_write(msg, uid, msg.text.strip())
            return

        # 2b. Check if waiting for dedicated bot token
        if uid in awaiting_bot_token and msg.text:
            target_max_chat_id = awaiting_bot_token.pop(uid)
            token = msg.text.strip()
            try:
                await msg.delete()
            except Exception:
                pass
            try:
                username = await bot_manager.attach_bot(
                    tg_user_id=uid,
                    max_chat_id=target_max_chat_id,
                    bot_token=token,
                    save_to_db=True,
                )
                title = await sess.get_chat_title(target_max_chat_id) if sess.is_connected else f"Chat {target_max_chat_id}"
                await msg.answer(
                    f"✅ Бот @{html.escape(username)} закреплён за вашим чатом <b>{html.escape(title)}</b>!\n\n"
                    f"• Все сообщения из этого чата будут приходить <b>только</b> в @{html.escape(username)}.\n"
                    f"• Доступ к @{html.escape(username)} есть только у вас (ID <code>{uid}</code>).\n\n"
                    f"Откройте @{html.escape(username)} и нажмите /start.",
                    parse_mode="HTML",
                    reply_markup=main_menu_keyboard(),
                )
            except Exception as exc:
                await msg.answer(
                    f"❌ Не удалось подключить бота с этим токеном: <code>{html.escape(str(exc))}</code>",
                    parse_mode="HTML",
                    reply_markup=main_menu_keyboard(),
                )
            return

        # 3. Never forward unknown /commands to MAX
        if msg.text and msg.text.startswith("/"):
            await msg.answer(
                "❓ Неизвестная команда. Используйте кнопки внизу или <code>/start</code>.",
                parse_mode="HTML",
                reply_markup=main_menu_keyboard(),
            )
            return

        if not sess.is_connected:
            await msg.answer(
                "🔴 Ваш аккаунт MAX не подключён. Выполните <code>/login +7...</code>",
                parse_mode="HTML",
            )
            return

        # 4. Determine target MAX chat and optional reply_to
        max_chat_id: int | None = None
        reply_to_max: int | None = None

        if msg.reply_to_message:
            mapped = await db.find_max_by_tg_msg(msg.chat.id, msg.reply_to_message.message_id)
            if mapped:
                max_chat_id, max_msg_id_str = mapped
                try:
                    reply_to_max = int(max_msg_id_str)
                except ValueError:
                    reply_to_max = None

        if max_chat_id is None and msg.message_thread_id:
            max_chat_id = await db.get_max_chat_by_topic(uid, msg.message_thread_id)

        if max_chat_id is None:
            max_chat_id = await db.get_user_int(uid, "active_max_chat_id")

        if max_chat_id is None:
            await msg.answer(
                "❓ Непонятно, в какой чат MAX отправить.\n"
                "Нажмите <b>💬 Чаты</b> или <b>✉️ Новый чат</b>, либо ответьте (Reply) на входящее сообщение.",
                parse_mode="HTML",
                reply_markup=main_menu_keyboard(),
            )
            return

        # 5. Extract text & media
        text = msg.text or msg.caption
        photo_bytes = None
        video_bytes = None
        video_note_bytes = None
        voice_bytes = None
        file_bytes = None

        try:
            if msg.photo:
                photo_bytes = await _download_tg_file(msg.photo[-1].file_id)
            elif msg.video:
                video_bytes = await _download_tg_file(msg.video.file_id)
            elif msg.video_note:
                raw = await _download_tg_file(msg.video_note.file_id)
                video_note_bytes = (raw, msg.video_note.duration)
            elif msg.voice:
                voice_bytes = await _download_tg_file(msg.voice.file_id)
            elif msg.sticker:
                if msg.sticker.is_video:
                    video_bytes = await _download_tg_file(msg.sticker.file_id)
                elif not msg.sticker.is_animated:
                    photo_bytes = await _download_tg_file(msg.sticker.file_id)
                else:
                    text = msg.sticker.emoji or "🎭 [стикер]"
            elif msg.document:
                raw = await _download_tg_file(msg.document.file_id)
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
            await db.save_message_map(
                tg_chat_id=msg.chat.id,
                tg_msg_id=msg.message_id,
                max_chat_id=max_chat_id,
                max_msg_id=sent.id,
                tg_user_id=uid,
            )
        except Exception as exc:
            err_str = str(exc)
            if "chat.control" in err_str or "restriction to input" in err_str:
                await msg.answer(
                    "⚠️ В этот чат нельзя писать (он системный / только для чтения, например «Безопасность»).\n"
                    "Выберите другой чат через <b>💬 Чаты</b> или начните новый через <b>✉️ Новый чат</b>.",
                    parse_mode="HTML",
                    reply_markup=main_menu_keyboard(),
                )
            else:
                logger.exception("Failed to send message to MAX: %s", exc)
                await msg.answer(
                    f"❌ Не удалось отправить в MAX: <code>{html.escape(err_str)}</code>",
                    parse_mode="HTML",
                )

    return router
