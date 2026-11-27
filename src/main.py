import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer

from .bot_manager import BotManager
from .config import load_config
from .db import Database
from .max_bridge import BridgeManager
from .tg_handlers import build_router

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


async def main() -> None:
    cfg = load_config()
    db = Database(cfg.data_dir / "bridge.db")
    await db.init()

    if cfg.telegram_owner_id is not None:
        await db.set_setting("owner_id", str(cfg.telegram_owner_id))

    api_server: TelegramAPIServer | None = None
    if cfg.telegram_api_url:
        api_server = TelegramAPIServer.from_base(cfg.telegram_api_url, is_local=cfg.telegram_local_files)
        logger.info("Using local Telegram Bot API at %s (is_local=%s)", cfg.telegram_api_url, cfg.telegram_local_files)

    session = AiohttpSession(api=api_server, timeout=1200) if api_server else None
    bot = Bot(token=cfg.telegram_bot_token, session=session)
    bot_manager = BotManager(db=db, main_bot_id=bot.id, api_server=api_server)
    bridge_manager = BridgeManager(bot=bot, db=db, data_dir=cfg.data_dir, bot_manager=bot_manager)

    owner_id = await db.get_int_setting("owner_id")
    if owner_id:
        bridge_manager.migrate_legacy_session(owner_id)
        if cfg.max_phone and not await db.get_user_setting(owner_id, "max_phone"):
            await db.set_user_setting(owner_id, "max_phone", cfg.max_phone)

    dp = Dispatcher()
    dp.include_router(
        build_router(bot=bot, db=db, bridge_manager=bridge_manager, bot_manager=bot_manager)
    )

    await bot_manager.start_all_from_db()
    await bridge_manager.start_all_saved()

    try:
        await dp.start_polling(
            bot,
            allowed_updates=["message", "edited_message", "callback_query", "message_reaction"],
        )
    finally:
        await bot_manager.stop_all()
        await bridge_manager.close_all()
        await db.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
