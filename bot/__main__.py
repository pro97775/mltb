from signal import SIGINT, SIGTERM

from . import LOGGER, bot_loop, scheduler
from .core.telegram_manager import TgClient
from .core.config_manager import Config

Config.load()


async def main():
    from asyncio import gather
    from .core.startup import (
        load_settings,
        load_configurations,
        save_settings,
        update_aria2_options,
        update_qb_options,
        update_variables,
    )

    await load_settings()

    await gather(TgClient.start_bot(), TgClient.start_user())
    await gather(load_configurations(), update_variables())

    from .core.torrent_manager import TorrentManager

    await TorrentManager.initiate()
    await gather(
        update_qb_options(),
        update_aria2_options(),
    )
    from .helper.ext_utils.files_utils import clean_all
    from .helper.ext_utils.telegraph_helper import telegraph
    from .helper.mirror_leech_utils.rclone_utils.serve import rclone_serve_booter
    from .modules import (
        initiate_search_tools,
        get_packages_version,
    )

    await gather(
        save_settings(),
        clean_all(),
        initiate_search_tools(),
        get_packages_version(),
        telegraph.create_account(),
        rclone_serve_booter(),
    )


async def shutdown():
    LOGGER.info("Shutting down gracefully...")
    try:
        if scheduler.running:
            scheduler.shutdown(wait=False)
    except Exception as e:
        LOGGER.error(f"Error shutting down scheduler: {e}")
    try:
        from .helper.mirror_leech_utils.rclone_utils.serve import _stop_serve

        await _stop_serve()
    except Exception as e:
        LOGGER.error(f"Error stopping rclone serve: {e}")
    try:
        from .core.startup import stop_background_procs

        await stop_background_procs()
    except Exception as e:
        LOGGER.error(f"Error stopping background processes: {e}")
    try:
        from .core.torrent_manager import TorrentManager

        await TorrentManager.close_all()
    except Exception as e:
        LOGGER.error(f"Error closing torrent clients: {e}")
    try:
        from .helper.ext_utils.db_handler import database

        await database.disconnect()
    except Exception as e:
        LOGGER.error(f"Error disconnecting database: {e}")
    await TgClient.stop()


def _install_signal_handlers():
    for sig in (SIGINT, SIGTERM):
        try:
            bot_loop.add_signal_handler(sig, bot_loop.stop)
        except NotImplementedError:
            break


bot_loop.run_until_complete(main())

from .helper.ext_utils.bot_utils import create_help_buttons
from .helper.listeners.aria2_listener import add_aria2_callbacks
from .core.handlers import add_handlers

add_aria2_callbacks()
create_help_buttons()
add_handlers()

from .modules import restart_notification

bot_loop.run_until_complete(restart_notification())
_install_signal_handlers()

LOGGER.info(f"Bot Started! @{TgClient.NAME}")
try:
    bot_loop.run_forever()
finally:
    bot_loop.run_until_complete(shutdown())
