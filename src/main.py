import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer

from .bot_manager import BotManager
from .config import load_config
from .db import Database
from .max_bridge import MaxBridge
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
    bridge = MaxBridge(bot=bot, db=db, data_dir=cfg.data_dir, bot_manager=bot_manager)
    dp = Dispatcher()
    dp.include_router(
        build_router(bot=bot, db=db, bridge=bridge, bot_manager=bot_manager, data_dir=cfg.data_dir)
    )

    # Start any previously attached per-chat dedicated bots
    await bot_manager.start_all_from_db()

    # Auto-connect if session already exists and phone is known
    saved_phone = cfg.max_phone or await db.get_setting("max_phone")
    session_file = cfg.data_dir / "session.db"
    if saved_phone and session_file.exists():
        logger.info("Found saved MAX session for %s, auto-connecting...", saved_phone)
        await bridge.start_client(saved_phone)

    try:
        await dp.start_polling(
            bot,
            allowed_updates=["message", "edited_message", "callback_query", "message_reaction"],
        )
    finally:
        await bot_manager.stop_all()
        await bridge.close()
        await db.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
