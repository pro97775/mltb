from aiofiles.os import path as aiopath, remove, makedirs
from aiofiles import open as aiopen
from aioshutil import rmtree
from asyncio import (
    TimeoutError,
    create_subprocess_exec,
    gather,
    get_running_loop,
    open_connection,
    sleep,
    wait_for,
)
from importlib import import_module, invalidate_caches, reload
from os import getenv, path as ospath
import sys
from types import ModuleType

from .. import (
    aria2_options,
    qbit_options,
    drives_ids,
    drives_names,
    index_urls,
    user_data,
    excluded_extensions,
    included_extensions,
    LOGGER,
    rss_dict,
    auth_chats,
    sudo_users,
)
from ..helper.ext_utils.db_handler import database
from .config_manager import Config, BinConfig
from .telegram_manager import TgClient
from .torrent_manager import TorrentManager


_RECHECK_KEYS = ("recheck_completed_torrents", "recheck_completed_torrent")
_background_procs = []


async def stop_background_procs():
    while _background_procs:
        proc = _background_procs.pop()
        if proc.returncode is None:
            try:
                proc.terminate()
                await wait_for(proc.wait(), timeout=5)
            except TimeoutError:
                proc.kill()
                await proc.wait()
            except Exception:
                pass


def _force_recheck_off(options, live=None):
    for key in _RECHECK_KEYS:
        if key in options or (live is not None and key in live):
            options[key] = False


async def _wait_for_local_service(service_name, port, timeout=30, interval=0.25):
    loop = get_running_loop()
    deadline = loop.time() + timeout

    while (remaining := deadline - loop.time()) > 0:
        try:
            _, writer = await wait_for(
                open_connection("127.0.0.1", port), timeout=min(1, remaining)
            )
        except (OSError, TimeoutError):
            await sleep(min(interval, remaining))
        else:
            writer.close()
            await writer.wait_closed()
            return

    raise RuntimeError(
        f"{service_name} did not start on 127.0.0.1:{port} within {timeout} seconds"
    )


async def update_qb_options(refresh=False):
    LOGGER.info("Get qBittorrent options from server")
    if not qbit_options or refresh:
        opt = await TorrentManager.qbittorrent.app.preferences()
        _force_recheck_off(opt)
        new_opts = dict(opt)
        new_opts.pop("listen_port", None)
        for k in list(new_opts.keys()):
            if k.startswith("rss"):
                del new_opts[k]
        new_opts.pop("web_ui_address", None)
        new_opts.pop("web_ui_password", None)
        qbit_options.clear()
        qbit_options.update(new_opts)
        prefs = {"web_ui_address": "127.0.0.1"}
        _force_recheck_off(prefs, opt)
        if prefs:
            await TorrentManager.qbittorrent.app.set_preferences(prefs)
    else:
        live = await TorrentManager.qbittorrent.app.preferences()
        _force_recheck_off(qbit_options, live)
        qbit_options.pop("web_ui_address", None)
        qbit_options.pop("web_ui_password", None)
        prefs = qbit_options.copy()
        prefs["web_ui_address"] = "127.0.0.1"
        await TorrentManager.qbittorrent.app.set_preferences(prefs)


async def update_aria2_options():
    LOGGER.info("Get aria2 options from server")
    if not aria2_options:
        op = await TorrentManager.aria2.getGlobalOption()
        aria2_options.update(op)
    else:
        await TorrentManager.aria2.changeGlobalOption(aria2_options)


async def load_settings():
    if not Config.DATABASE_URL:
        return

    for p in ["thumbnails", "tokens", "rclone"]:
        if await aiopath.exists(p):
            await rmtree(p, ignore_errors=True)

    await database.connect()
    if database.db is None:
        return

    BOT_ID = Config.BOT_TOKEN.split(":", 1)[0]

    try:
        invalidate_caches()
        if "config" in sys.modules:
            settings = reload(sys.modules["config"])
        else:
            settings = import_module("config")
        config_file = {
            key: value.strip() if isinstance(value, str) else value
            for key, value in vars(settings).items()
            if not key.startswith("__")
            and not isinstance(value, ModuleType)
            and not callable(value)
        }
    except ModuleNotFoundError:
        config_file = {}

    old_config = await database.db.settings.deployConfig.find_one(
        {"_id": BOT_ID}, {"_id": 0}
    )
    if old_config is None and config_file:
        await database.db.settings.deployConfig.replace_one(
            {"_id": BOT_ID}, config_file, upsert=True
        )
    elif old_config and config_file and old_config != config_file:
        LOGGER.info("Replacing existing deploy config in Database")
        await database.db.settings.deployConfig.replace_one(
            {"_id": BOT_ID}, config_file, upsert=True
        )
    else:
        config_dict = await database.db.settings.config.find_one(
            {"_id": BOT_ID}, {"_id": 0}
        )
        if config_dict:
            Config.load_dict(config_dict)

    if pf_dict := await database.db.settings.files.find_one(
        {"_id": BOT_ID}, {"_id": 0}
    ):
        for key, value in pf_dict.items():
            if value:
                file_ = key.replace("__", ".")
                if (
                    ospath.basename(file_) != file_
                    or file_ in ("", ".", "..")
                    or "\\" in file_
                    or "\x00" in file_
                ):
                    LOGGER.warning(f"Skipping unsafe private file key from DB: {key!r}")
                    continue
                async with aiopen(file_, "wb+") as f:
                    await f.write(value)

    if a2c_options := await database.db.settings.aria2c.find_one(
        {"_id": BOT_ID}, {"_id": 0}
    ):
        aria2_options.update(a2c_options)

    if qbit_opt := await database.db.settings.qbittorrent.find_one(
        {"_id": BOT_ID}, {"_id": 0}
    ):
        qbit_options.update(qbit_opt)
        _force_recheck_off(qbit_options)

    if await database.db.users.find_one():
        for p in ["thumbnails", "tokens", "rclone"]:
            if not await aiopath.exists(p):
                await makedirs(p)
        rows = database.db.users.find({})
        async for row in rows:
            uid = row["_id"]
            del row["_id"]
            thumb_path = f"thumbnails/{uid}.jpg"
            rclone_config_path = f"rclone/{uid}.conf"
            token_path = f"tokens/{uid}.pickle"
            if row.get("THUMBNAIL"):
                async with aiopen(thumb_path, "wb+") as f:
                    await f.write(row["THUMBNAIL"])
                row["THUMBNAIL"] = thumb_path
            if row.get("RCLONE_CONFIG"):
                async with aiopen(rclone_config_path, "wb+") as f:
                    await f.write(row["RCLONE_CONFIG"])
                row["RCLONE_CONFIG"] = rclone_config_path
            if row.get("TOKEN_PICKLE"):
                async with aiopen(token_path, "wb+") as f:
                    await f.write(row["TOKEN_PICKLE"])
                row["TOKEN_PICKLE"] = token_path
            user_data[uid] = row
        LOGGER.info("Users data has been imported from Database")

    if await database.db.rss[BOT_ID].find_one():
        rows = database.db.rss[BOT_ID].find({})
        async for row in rows:
            user_id = row["_id"]
            del row["_id"]
            rss_dict[user_id] = row
        LOGGER.info("Rss data has been imported from Database.")


async def save_settings():
    if database.db is None:
        return
    config_dict = Config.get_all()
    await database.db.settings.config.replace_one(
        {"_id": TgClient.ID}, config_dict, upsert=True
    )
    if await database.db.settings.aria2c.find_one({"_id": TgClient.ID}) is None:
        await database.db.settings.aria2c.update_one(
            {"_id": TgClient.ID}, {"$set": aria2_options}, upsert=True
        )
    if await database.db.settings.qbittorrent.find_one({"_id": TgClient.ID}) is None:
        await database.save_qbit_settings()


async def update_variables():
    if (
        Config.LEECH_SPLIT_SIZE > TgClient.MAX_SPLIT_SIZE
        or Config.LEECH_SPLIT_SIZE == 2097152000
        or not Config.LEECH_SPLIT_SIZE
    ):
        Config.LEECH_SPLIT_SIZE = TgClient.MAX_SPLIT_SIZE

    Config.HYBRID_LEECH = bool(Config.HYBRID_LEECH and TgClient.IS_PREMIUM_USER)

    auth_chats.clear()
    sudo_users.clear()
    excluded_extensions[:] = ["aria2", "!qb"]
    included_extensions.clear()
    drives_names.clear()
    drives_ids.clear()
    index_urls.clear()

    if Config.AUTHORIZED_CHATS:
        aid = Config.AUTHORIZED_CHATS.split()
        for id_ in aid:
            try:
                chat_id, *thread_ids = id_.split("|")
                parsed_chat_id = int(chat_id.strip())
                if thread_ids:
                    auth_chats[parsed_chat_id] = [
                        int(x.strip()) for x in thread_ids if x.strip()
                    ]
                else:
                    auth_chats[parsed_chat_id] = []
            except ValueError:
                LOGGER.warning(f"Ignoring invalid AUTHORIZED_CHATS entry: {id_!r}")

    if Config.SUDO_USERS:
        aid = Config.SUDO_USERS.split()
        for id_ in aid:
            try:
                sudo_users.append(int(id_.strip()))
            except ValueError:
                LOGGER.warning(f"Ignoring invalid SUDO_USERS entry: {id_!r}")

    if Config.EXCLUDED_EXTENSIONS:
        fx = Config.EXCLUDED_EXTENSIONS.split()
        for x in fx:
            cleaned = x.lstrip(".").strip().lower()
            if cleaned:
                excluded_extensions.append(cleaned)

    if Config.INCLUDED_EXTENSIONS:
        fx = Config.INCLUDED_EXTENSIONS.split()
        for x in fx:
            cleaned = x.lstrip(".").strip().lower()
            if cleaned:
                included_extensions.append(cleaned)

    if Config.GDRIVE_ID:
        drives_names.append("Main")
        drives_ids.append(Config.GDRIVE_ID)
        index_urls.append(Config.INDEX_URL)

    if await aiopath.exists("list_drives.txt"):
        async with aiopen("list_drives.txt", "r") as f:
            lines = await f.readlines()
            for line in lines:
                temp = line.split()
                if len(temp) < 2:
                    continue
                drives_ids.append(temp[1])
                drives_names.append(temp[0].replace("_", " "))
                if len(temp) > 2:
                    index_urls.append(temp[2])
                else:
                    index_urls.append("")


async def load_configurations():

    if not await aiopath.exists(".netrc"):
        async with aiopen(".netrc", "w"):
            pass

    for cmd in (
        ("chmod", "600", ".netrc"),
        ("cp", ".netrc", "/root/.netrc"),
        ("chmod", "+x", "services.sh"),
        ("./services.sh", BinConfig.ARIA2_NAME, BinConfig.QBIT_NAME),
    ):
        proc = await create_subprocess_exec(*cmd)
        if await proc.wait():
            raise RuntimeError("Failed to start aria2 and qBittorrent services")

    await gather(
        _wait_for_local_service("aria2 RPC", 6800),
        _wait_for_local_service("qBittorrent WebUI", 8090),
    )

    raw_port = str(getenv("PORT") or Config.BASE_URL_PORT or 80).strip()
    web_port = int(raw_port) if raw_port.isdigit() else 0
    if not 1 <= web_port <= 65535:
        raise ValueError(f"Invalid web server port: {raw_port!r}")
    if Config.BASE_URL or getenv("PORT"):
        web_proc = await create_subprocess_exec(
            "gunicorn",
            "-k",
            "uvicorn.workers.UvicornWorker",
            "-w",
            "1",
            "web.wserver:app",
            "--bind",
            f"0.0.0.0:{web_port}",
        )
        _background_procs.append(web_proc)

    if await aiopath.exists("accounts.zip"):
        if await aiopath.exists("accounts"):
            await rmtree("accounts", ignore_errors=True)
        await (
            await create_subprocess_exec(
                BinConfig.SEVENZ_NAME, "x", "-o.", "-aoa", "accounts.zip", "accounts/*.json"
            )
        ).wait()
        await (await create_subprocess_exec("chmod", "-R", "700", "accounts")).wait()
        await remove("accounts.zip")

    if not await aiopath.exists("accounts"):
        Config.USE_SERVICE_ACCOUNTS = False
