from aiofiles import open as aiopen
from aiofiles.os import remove, rename, path as aiopath
from aioshutil import rmtree
from asyncio import (
    Event,
    create_subprocess_exec,
    sleep,
    gather,
)
from functools import partial
from io import BytesIO
from os import getcwd, path as ospath
from re import fullmatch
from pyrogram.filters import create
from pyrogram.handlers import MessageHandler
from time import time

from .. import (
    drives_ids,
    drives_names,
    index_urls,
    intervals,
    aria2_options,
    task_dict,
    qbit_options,
    excluded_extensions,
    included_extensions,
    auth_chats,
    sudo_users,
)
from ..helper.ext_utils.bot_utils import (
    SetInterval,
    new_task,
    sync_to_async,
)
from ..helper.ext_utils.option_utils import safe_literal_eval
from ..core.config_manager import Config, BinConfig
from ..core.telegram_manager import TgClient
from ..core.torrent_manager import TorrentManager
from ..core.startup import update_qb_options, update_variables
from ..helper.ext_utils.db_handler import database
from ..helper.ext_utils.task_manager import start_from_queued
from ..helper.mirror_leech_utils.rclone_utils.serve import rclone_serve_booter
from ..helper.telegram_helper.button_build import ButtonMaker
from ..helper.telegram_helper.message_utils import (
    send_message,
    send_file,
    edit_message,
    update_status_message,
    delete_message,
)
from .rss import add_job
from .search import initiate_search_tools

start = 0
state = "view"
handler_dict = {}
DEFAULT_VALUES = {
    "LEECH_SPLIT_SIZE": TgClient.MAX_SPLIT_SIZE,
    "RSS_DELAY": 600,
    "STATUS_LIMIT": 4,
    "STATUS_UPDATE_INTERVAL": 15,
    "SEARCH_LIMIT": 0,
    "SKIP_UPLOADED_FILES": True,
    "RCLONE_SERVE_PORT": 8080,
    "DATABASE_NAME": "cloudbot",
    "UPSTREAM_BRANCH": "master",
    "DEFAULT_UPLOAD": "rc",
}
ALLOWED_PRIVATE_FILES = {
    "config.py",
    "token.pickle",
    "rclone.conf",
    "accounts.zip",
    "list_drives.txt",
    "cookies.txt",
    ".netrc",
    "netrc",
}


def _cancel_handler(chat_id):
    if event := handler_dict.pop(chat_id, None):
        event.set()


def _is_valid_private_filename(name):
    if not name or "\\" in name or "/" in name or "\x00" in name:
        return False
    base = ospath.basename(name)
    return base == name and base in ALLOWED_PRIVATE_FILES


def _is_valid_branch(branch):
    return bool(
        branch
        and not branch.startswith("-")
        and ".." not in branch
        and fullmatch(r"[A-Za-z0-9._/-]+", branch)
    )


async def _start_gunicorn(port):
    port_num = int(port)
    if not 1 <= port_num <= 65535:
        raise ValueError(f"Invalid port: {port_num}")
    await create_subprocess_exec(
        "gunicorn",
        "-k",
        "uvicorn.workers.UvicornWorker",
        "-w",
        "1",
        "web.wserver:app",
        "--bind",
        f"0.0.0.0:{port_num}",
    )


async def get_buttons(key=None, edit_type=None):
    buttons = ButtonMaker()
    if key is None:
        buttons.data_button("Config Variables", "botset var")
        buttons.data_button("Private Files", "botset private")
        buttons.data_button("Qbit Settings", "botset qbit")
        buttons.data_button("Aria2c Settings", "botset aria")
        buttons.data_button("Close", "botset close")
        msg = "Bot Settings:"
    elif edit_type is not None:
        if edit_type == "botvar":
            msg = ""
            buttons.data_button("Back", "botset var")
            if key not in ["TELEGRAM_HASH", "TELEGRAM_API", "OWNER_ID", "BOT_TOKEN"]:
                buttons.data_button("Default", f"botset resetvar {key}")
            buttons.data_button("Close", "botset close")
            if key in [
                "CMD_SUFFIX",
                "OWNER_ID",
                "USER_SESSION_STRING",
                "TELEGRAM_HASH",
                "TELEGRAM_API",
                "BOT_TOKEN",
                "TG_PROXY",
            ]:
                msg += "Restart required for this edit to take effect! You will not see the changes in bot vars, the edit will be in database only!\n\n"
            msg += f"Send a valid value for {key}. Current value is '{Config.get(key)}'. Timeout: 60 sec"
        elif edit_type == "ariavar":
            buttons.data_button("Back", "botset aria")
            if key != "newkey":
                buttons.data_button("Empty String", f"botset emptyaria {key}")
            buttons.data_button("Close", "botset close")
            msg = (
                "Send a key with value. Example: https-proxy-user:value. Timeout: 60 sec"
                if key == "newkey"
                else f"Send a valid value for {key}. Current value is '{aria2_options.get(key)}'. Timeout: 60 sec"
            )
        elif edit_type == "qbitvar":
            buttons.data_button("Back", "botset qbit")
            buttons.data_button("Empty String", f"botset emptyqbit {key}")
            buttons.data_button("Close", "botset close")
            msg = f"Send a valid value for {key}. Current value is '{qbit_options.get(key)}'. Timeout: 60 sec"
    elif key == "var":
        conf_dict = Config.get_all()
        for k in list(conf_dict.keys())[start : 10 + start]:
            if k in ["DATABASE_URL", "DATABASE_NAME"] and state != "view":
                continue
            buttons.data_button(k, f"botset botvar {k}")
        if state == "view":
            buttons.data_button("Edit", "botset edit var")
        else:
            buttons.data_button("View", "botset view var")
        buttons.data_button("Back", "botset back")
        buttons.data_button("Close", "botset close")
        for x in range(0, len(conf_dict), 10):
            buttons.data_button(
                f"{int(x / 10)}", f"botset start var {x}", position="footer"
            )
        msg = f"Config Variables | Page: {int(start / 10)} | State: {state}"
    elif key == "private":
        buttons.data_button("Back", "botset back")
        buttons.data_button("Close", "botset close")
        msg = """Send private file: config.py, token.pickle, rclone.conf, accounts.zip, list_drives.txt, cookies.txt, .netrc or any other private file!
To delete private file send only the file name as text message.
Note: Changing .netrc will not take effect for aria2c until restart.
Timeout: 60 sec"""
    elif key == "aria":
        for k in list(aria2_options.keys())[start : 10 + start]:
            if k not in ["checksum", "index-out", "out", "pause", "select-file"]:
                buttons.data_button(k, f"botset ariavar {k}")
        if state == "view":
            buttons.data_button("Edit", "botset edit aria")
        else:
            buttons.data_button("View", "botset view aria")
        buttons.data_button("Add new key", "botset ariavar newkey")
        buttons.data_button("Back", "botset back")
        buttons.data_button("Close", "botset close")
        for x in range(0, len(aria2_options), 10):
            buttons.data_button(
                f"{int(x / 10)}", f"botset start aria {x}", position="footer"
            )
        msg = f"Aria2c Options | Page: {int(start / 10)} | State: {state}"
    elif key == "qbit":
        for k in list(qbit_options.keys())[start : 10 + start]:
            buttons.data_button(k, f"botset qbitvar {k}")
        if state == "view":
            buttons.data_button("Edit", "botset edit qbit")
        else:
            buttons.data_button("View", "botset view qbit")
        buttons.data_button("Sync Qbittorrent", "botset syncqbit")
        buttons.data_button("Back", "botset back")
        buttons.data_button("Close", "botset close")
        for x in range(0, len(qbit_options), 10):
            buttons.data_button(
                f"{int(x / 10)}", f"botset start qbit {x}", position="footer"
            )
        msg = f"Qbittorrent Options | Page: {int(start / 10)} | State: {state}"
    button = buttons.build_menu(1) if key is None else buttons.build_menu(2)
    return msg, button


async def update_buttons(message, key=None, edit_type=None):
    msg, button = await get_buttons(key, edit_type)
    await edit_message(message, msg, button)


@new_task
async def edit_variable(_, message, pre_message, key):
    _cancel_handler(message.chat.id)
    value = str(message.text)
    if value.lower() == "true":
        value = True
    elif value.lower() == "false":
        value = False
    elif key == "STATUS_UPDATE_INTERVAL":
        try:
            value = int(value)
        except ValueError:
            await send_message(message, "Invalid integer value.")
            return
        if value < 1:
            await send_message(message, "STATUS_UPDATE_INTERVAL must be >= 1.")
            return
        if len(task_dict) != 0 and (st := intervals["status"]):
            for cid, intvl in list(st.items()):
                intvl.cancel()
                intervals["status"][cid] = SetInterval(
                    value, update_status_message, cid
                )
    elif key == "STATUS_LIMIT":
        try:
            value = int(value)
        except ValueError:
            await send_message(message, "Invalid integer value.")
            return
        if value < 1:
            await send_message(message, "STATUS_LIMIT must be >= 1.")
            return
    elif key == "TORRENT_TIMEOUT":
        try:
            value = int(value)
        except ValueError:
            await send_message(message, "Invalid integer value.")
            return
        await TorrentManager.change_aria2_option("bt-stop-timeout", str(value))
    elif key == "LEECH_SPLIT_SIZE":
        try:
            parsed_size = int(value)
        except ValueError:
            await send_message(message, "Invalid integer value.")
            return
        if parsed_size <= 0:
            await send_message(message, "LEECH_SPLIT_SIZE must be > 0.")
            return
        value = min(parsed_size, TgClient.MAX_SPLIT_SIZE)
    elif key == "BASE_URL_PORT":
        try:
            value = int(value)
            if not 1 <= value <= 65535:
                raise ValueError("out of range")
        except ValueError:
            await send_message(message, "BASE_URL_PORT must be between 1 and 65535.")
            return
        if Config.BASE_URL:
            await (await create_subprocess_exec("pkill", "-9", "-f", "gunicorn")).wait()
            await _start_gunicorn(value)
    elif key == "EXCLUDED_EXTENSIONS":
        fx = value.split()
        excluded_extensions.clear()
        excluded_extensions.extend(["aria2", "!qb"])
        for x in fx:
            cleaned = x.lstrip(".").strip().lower()
            if cleaned:
                excluded_extensions.append(cleaned)
    elif key == "INCLUDED_EXTENSIONS":
        fx = value.split()
        included_extensions.clear()
        for x in fx:
            cleaned = x.lstrip(".").strip().lower()
            if cleaned:
                included_extensions.append(cleaned)
    elif key == "GDRIVE_ID":
        if drives_names and drives_names[0] == "Main":
            drives_ids[0] = value
        else:
            drives_names.insert(0, "Main")
            drives_ids.insert(0, value)
            index_urls.insert(0, Config.INDEX_URL)
    elif key == "INDEX_URL":
        if drives_names and drives_names[0] == "Main":
            index_urls[0] = value
        elif drives_ids:
            drives_names.insert(0, "Main")
            drives_ids.insert(0, Config.GDRIVE_ID)
            index_urls.insert(0, value)
    elif key == "AUTHORIZED_CHATS":
        parsed_chats = {}
        try:
            for id_ in value.split():
                chat_id, *thread_ids = id_.split("|")
                chat_id = int(chat_id.strip())
                if thread_ids:
                    parsed_chats[chat_id] = [int(x.strip()) for x in thread_ids]
                else:
                    parsed_chats[chat_id] = []
        except ValueError:
            await send_message(message, "Invalid AUTHORIZED_CHATS value.")
            return
        auth_chats.clear()
        auth_chats.update(parsed_chats)
    elif key == "SUDO_USERS":
        try:
            parsed_sudo = [int(id_.strip()) for id_ in value.split()]
        except ValueError:
            await send_message(message, "Invalid SUDO_USERS value.")
            return
        sudo_users.clear()
        sudo_users.extend(parsed_sudo)
    elif value.isdigit():
        value = int(value)
    elif value.startswith("[") and value.endswith("]"):
        try:
            value = safe_literal_eval(value)
        except (ValueError, SyntaxError):
            await send_message(message, "Invalid list value.")
            return
    elif value.startswith("{") and value.endswith("}"):
        try:
            value = safe_literal_eval(value)
        except (ValueError, SyntaxError):
            await send_message(message, "Invalid dictionary value.")
            return
    Config.set(key, value)
    if (
        key in ("INC_TASK_NOTIFY", "INC_TASK_RESUME")
        and not (Config.INC_TASK_NOTIFY or Config.INC_TASK_RESUME)
        and Config.DATABASE_URL
    ):
        await database.trunc_table("tasks")
    await update_buttons(pre_message, "var")
    await delete_message(message)
    await database.update_config({key: Config.get(key)})
    if key in ["SEARCH_PLUGINS", "SEARCH_API_LINK"]:
        await initiate_search_tools()
    elif key in ["QUEUE_ALL", "QUEUE_DOWNLOAD", "QUEUE_UPLOAD"]:
        await start_from_queued()
    elif key in [
        "RCLONE_SERVE_URL",
        "RCLONE_SERVE_PORT",
        "RCLONE_SERVE_USER",
        "RCLONE_SERVE_PASS",
    ]:
        await rclone_serve_booter()
    elif key == "RSS_DELAY":
        add_job()


@new_task
async def edit_aria(_, message, pre_message, key):
    _cancel_handler(message.chat.id)
    value = str(message.text)
    if key == "newkey":
        if ":" not in value:
            await send_message(message, "Invalid format. Use key:value.")
            return
        key, value = [x.strip() for x in value.split(":", 1)]
    elif value.lower() == "true":
        value = "true"
    elif value.lower() == "false":
        value = "false"
    await TorrentManager.change_aria2_option(key, value)
    await update_buttons(pre_message, "aria")
    await delete_message(message)
    await database.update_aria2(key, value)


@new_task
async def edit_qbit(_, message, pre_message, key):
    _cancel_handler(message.chat.id)
    value = str(message.text)
    if value.lower() == "true":
        value = True
    elif value.lower() == "false":
        value = False
    elif key == "max_ratio":
        try:
            value = float(value)
        except ValueError:
            await send_message(message, "Invalid float value.")
            return
    elif value.isdigit():
        value = int(value)
    await TorrentManager.qbittorrent.app.set_preferences({key: value})
    qbit_options[key] = value
    await update_buttons(pre_message, "qbit")
    await delete_message(message)
    await database.update_qbittorrent(key, value)


@new_task
async def update_private_file(_, message, pre_message):
    _cancel_handler(message.chat.id)
    file_name = None
    if not message.media and (raw_name := str(message.text or "").strip()):
        if not _is_valid_private_filename(raw_name):
            await send_message(message, "Disallowed private file name.")
            return
        file_name = raw_name
        fpath = await sync_to_async(
            lambda: ospath.realpath(ospath.join(getcwd(), file_name))
        )
        cwd_real = await sync_to_async(lambda: ospath.realpath(getcwd()))
        if ospath.dirname(fpath) != cwd_real:
            await send_message(message, "Disallowed private file path.")
            return
        if await aiopath.isfile(fpath) and file_name != "config.py":
            await remove(fpath)
        if file_name == "accounts.zip":
            if await aiopath.exists("accounts"):
                await rmtree("accounts", ignore_errors=True)
            if await aiopath.exists("rclone_sa"):
                await rmtree("rclone_sa", ignore_errors=True)
            Config.USE_SERVICE_ACCOUNTS = False
            await database.update_config({"USE_SERVICE_ACCOUNTS": False})
        elif file_name in {".netrc", "netrc"}:
            await (await create_subprocess_exec("touch", ".netrc")).wait()
            await (await create_subprocess_exec("chmod", "600", ".netrc")).wait()
            await (await create_subprocess_exec("cp", ".netrc", "/root/.netrc")).wait()
        await delete_message(message)
    elif doc := message.document:
        raw_name = (doc.file_name or "").strip()
        if not _is_valid_private_filename(raw_name):
            await send_message(message, "Disallowed private file name.")
            return
        file_name = raw_name
        fpath = await sync_to_async(
            lambda: ospath.realpath(ospath.join(getcwd(), file_name))
        )
        cwd_real = await sync_to_async(lambda: ospath.realpath(getcwd()))
        if ospath.dirname(fpath) != cwd_real:
            await send_message(message, "Disallowed private file path.")
            return
        if await aiopath.exists(fpath):
            await remove(fpath)
        await message.download(file_name=fpath)
        if file_name == "accounts.zip":
            if await aiopath.exists("accounts"):
                await rmtree("accounts", ignore_errors=True)
            if await aiopath.exists("rclone_sa"):
                await rmtree("rclone_sa", ignore_errors=True)
            await (
                await create_subprocess_exec(
                    BinConfig.SEVENZ_NAME, "x", "-o.", "-aoa", "accounts.zip", "accounts/*.json"
                )
            ).wait()
            await (
                await create_subprocess_exec("chmod", "-R", "700", "accounts")
            ).wait()
        elif file_name == "list_drives.txt":
            drives_ids.clear()
            drives_names.clear()
            index_urls.clear()
            if Config.GDRIVE_ID:
                drives_names.append("Main")
                drives_ids.append(Config.GDRIVE_ID)
                index_urls.append(Config.INDEX_URL)
            async with aiopen("list_drives.txt", "r") as f:
                lines = await f.readlines()
                for line in lines:
                    temp = line.strip().split()
                    if len(temp) < 2:
                        continue
                    drives_ids.append(temp[1])
                    drives_names.append(temp[0].replace("_", " "))
                    if len(temp) > 2:
                        index_urls.append(temp[2])
                    else:
                        index_urls.append("")
        elif file_name in [".netrc", "netrc"]:
            if file_name == "netrc":
                await rename("netrc", ".netrc")
                file_name = ".netrc"
            await (await create_subprocess_exec("chmod", "600", ".netrc")).wait()
            await (await create_subprocess_exec("cp", ".netrc", "/root/.netrc")).wait()
        elif file_name == "config.py":
            await load_config()
        if "@github.com" in Config.UPSTREAM_REPO:
            buttons = ButtonMaker()
            msg = "Push to UPSTREAM_REPO ?"
            buttons.data_button("Yes!", f"botset push {file_name}")
            buttons.data_button("No", "botset close")
            await send_message(message, msg, buttons.build_menu(2))
        else:
            await delete_message(message)
    else:
        await send_message(message, "Send a valid private file document or file name.")
        return
    if file_name == "rclone.conf":
        await rclone_serve_booter()
    await update_buttons(pre_message)
    await database.update_private_file(file_name)


async def event_handler(client, query, pfunc, rfunc, document=False):
    chat_id = query.message.chat.id
    _cancel_handler(chat_id)
    cancel_event = Event()
    handler_dict[chat_id] = cancel_event
    start_time = time()

    async def event_filter(_, __, event):
        user = event.from_user or event.sender_chat
        return bool(
            user
            and user.id == query.from_user.id
            and event.chat.id == chat_id
            and (event.text or event.document and document)
        )

    handler = client.add_handler(
        MessageHandler(pfunc, filters=create(event_filter)), group=-1
    )
    try:
        while not cancel_event.is_set():
            await sleep(0.5)
            if time() - start_time > 60:
                cancel_event.set()
                await rfunc()
    finally:
        if handler_dict.get(chat_id) is cancel_event:
            handler_dict.pop(chat_id, None)
        client.remove_handler(*handler)


@new_task
async def edit_bot_settings(client, query):
    data = query.data.split()
    message = query.message
    _cancel_handler(message.chat.id)
    if data[1] == "close":
        await query.answer()
        await delete_message(message.reply_to_message)
        await delete_message(message)
    elif data[1] == "back":
        await query.answer()
        globals()["start"] = 0
        await update_buttons(message, None)
    elif data[1] in ["var", "aria", "qbit"]:
        await query.answer()
        await update_buttons(message, data[1])
    elif data[1] == "resetvar":
        await query.answer()
        expected_type = type(getattr(Config, data[2]))
        if expected_type == bool:
            value = False
        elif expected_type == int:
            value = 0
        elif expected_type == str:
            value = ""
        elif expected_type == list:
            value = []
        elif expected_type == dict:
            value = {}
        if data[2] in DEFAULT_VALUES:
            value = DEFAULT_VALUES[data[2]]
            if (
                data[2] == "STATUS_UPDATE_INTERVAL"
                and len(task_dict) != 0
                and (st := intervals["status"])
            ):
                for key, intvl in list(st.items()):
                    intvl.cancel()
                    intervals["status"][key] = SetInterval(
                        value, update_status_message, key
                    )
        elif data[2] == "EXCLUDED_EXTENSIONS":
            excluded_extensions.clear()
            excluded_extensions.extend(["aria2", "!qb"])
        elif data[2] == "INCLUDED_EXTENSIONS":
            included_extensions.clear()
        elif data[2] == "TORRENT_TIMEOUT":
            await TorrentManager.change_aria2_option("bt-stop-timeout", "0")
            await database.update_aria2("bt-stop-timeout", "0")
        elif data[2] == "BASE_URL":
            await (await create_subprocess_exec("pkill", "-9", "-f", "gunicorn")).wait()
        elif data[2] == "BASE_URL_PORT":
            value = 80
            if Config.BASE_URL:
                await (
                    await create_subprocess_exec("pkill", "-9", "-f", "gunicorn")
                ).wait()
                await _start_gunicorn(value)
        elif data[2] == "GDRIVE_ID":
            if drives_names and drives_names[0] == "Main":
                drives_names.pop(0)
                drives_ids.pop(0)
                index_urls.pop(0)
        elif data[2] == "INDEX_URL":
            if drives_names and drives_names[0] == "Main":
                index_urls[0] = ""
        elif data[2] == "AUTHORIZED_CHATS":
            auth_chats.clear()
        elif data[2] == "SUDO_USERS":
            sudo_users.clear()
        Config.set(data[2], value)
        if (
            data[2] in ("INC_TASK_NOTIFY", "INC_TASK_RESUME")
            and not (Config.INC_TASK_NOTIFY or Config.INC_TASK_RESUME)
        ):
            await database.trunc_table("tasks")
        await update_buttons(message, "var")
        await database.update_config({data[2]: value})
        if data[2] == "DATABASE_URL":
            await database.disconnect()
        if data[2] in ["SEARCH_PLUGINS", "SEARCH_API_LINK"]:
            await initiate_search_tools()
        elif data[2] in ["QUEUE_ALL", "QUEUE_DOWNLOAD", "QUEUE_UPLOAD"]:
            await start_from_queued()
        elif data[2] in [
            "RCLONE_SERVE_URL",
            "RCLONE_SERVE_PORT",
            "RCLONE_SERVE_USER",
            "RCLONE_SERVE_PASS",
        ]:
            await rclone_serve_booter()
    elif data[1] == "syncqbit":
        await query.answer(
            "Synchronization Started. It takes up to 2 sec!", show_alert=True
        )
        await update_qb_options(refresh=True)
        await database.save_qbit_settings()
    elif data[1] == "emptyaria":
        await query.answer()
        aria2_options[data[2]] = ""
        await update_buttons(message, "aria")
        await TorrentManager.change_aria2_option(data[2], "")
        await database.update_aria2(data[2], "")
    elif data[1] == "emptyqbit":
        await query.answer()
        await TorrentManager.qbittorrent.app.set_preferences({data[2]: ""})
        qbit_options[data[2]] = ""
        await update_buttons(message, "qbit")
        await database.update_qbittorrent(data[2], "")
    elif data[1] == "private":
        await query.answer()
        await update_buttons(message, data[1])
        pfunc = partial(update_private_file, pre_message=message)
        rfunc = partial(update_buttons, message)
        await event_handler(client, query, pfunc, rfunc, True)
    elif data[1] == "botvar" and state == "edit":
        await query.answer()
        await update_buttons(message, data[2], data[1])
        pfunc = partial(edit_variable, pre_message=message, key=data[2])
        rfunc = partial(update_buttons, message, "var")
        await event_handler(client, query, pfunc, rfunc)
    elif data[1] == "botvar" and state == "view":
        value = f"{Config.get(data[2])}"
        if len(value) > 200:
            await query.answer()
            with BytesIO(str.encode(value)) as out_file:
                out_file.name = f"{data[2]}.txt"
                await send_file(message, out_file)
            return
        elif value == "":
            value = None
        await query.answer(f"{value}", show_alert=True)
    elif data[1] == "ariavar" and (state == "edit" or data[2] == "newkey"):
        await query.answer()
        await update_buttons(message, data[2], data[1])
        pfunc = partial(edit_aria, pre_message=message, key=data[2])
        rfunc = partial(update_buttons, message, "aria")
        await event_handler(client, query, pfunc, rfunc)
    elif data[1] == "ariavar" and state == "view":
        value = f"{aria2_options.get(data[2], '')}"
        if len(value) > 200:
            await query.answer()
            with BytesIO(str.encode(value)) as out_file:
                out_file.name = f"{data[2]}.txt"
                await send_file(message, out_file)
            return
        elif value == "":
            value = None
        await query.answer(f"{value}", show_alert=True)
    elif data[1] == "qbitvar" and state == "edit":
        await query.answer()
        await update_buttons(message, data[2], data[1])
        pfunc = partial(edit_qbit, pre_message=message, key=data[2])
        rfunc = partial(update_buttons, message, "qbit")
        await event_handler(client, query, pfunc, rfunc)
    elif data[1] == "qbitvar" and state == "view":
        value = f"{qbit_options.get(data[2], '')}"
        if len(value) > 200:
            await query.answer()
            with BytesIO(str.encode(value)) as out_file:
                out_file.name = f"{data[2]}.txt"
                await send_file(message, out_file)
            return
        elif value == "":
            value = None
        await query.answer(f"{value}", show_alert=True)
    elif data[1] == "edit":
        await query.answer()
        globals()["state"] = "edit"
        await update_buttons(message, data[2])
    elif data[1] == "view":
        await query.answer()
        globals()["state"] = "view"
        await update_buttons(message, data[2])
    elif data[1] == "start":
        await query.answer()
        if start != int(data[3]):
            globals()["start"] = int(data[3])
            await update_buttons(message, data[2])
    elif data[1] == "push":
        raw_name = data[2] if len(data) > 2 else ""
        if not _is_valid_private_filename(raw_name) or not _is_valid_branch(
            Config.UPSTREAM_BRANCH
        ):
            await query.answer("Invalid file or branch name!", show_alert=True)
            return
        await query.answer()
        filename = raw_name.rsplit(".zip", 1)[0]
        if await aiopath.exists(filename):
            git_cmd = ["git", "add", "-f", "--", filename]
        else:
            git_cmd = ["git", "rm", "-r", "--cached", "--", filename]
        for cmd in (
            git_cmd,
            ["git", "commit", "-sm", "botsettings", "-q"],
            ["git", "push", "origin", Config.UPSTREAM_BRANCH, "-qf"],
        ):
            proc = await create_subprocess_exec(*cmd)
            if await proc.wait() != 0:
                break
        await delete_message(message.reply_to_message)
        await delete_message(message)


@new_task
async def send_bot_settings(_, message):
    _cancel_handler(message.chat.id)
    msg, button = await get_buttons()
    globals()["start"] = 0
    await send_message(message, msg, button)


async def load_config():
    Config.load()
    drives_ids.clear()
    drives_names.clear()
    index_urls.clear()
    await update_variables()

    if not await aiopath.exists("accounts"):
        Config.USE_SERVICE_ACCOUNTS = False

    if len(task_dict) != 0 and (st := intervals["status"]):
        for key, intvl in list(st.items()):
            intvl.cancel()
            intervals["status"][key] = SetInterval(
                Config.STATUS_UPDATE_INTERVAL, update_status_message, key
            )

    if Config.TORRENT_TIMEOUT:
        await TorrentManager.change_aria2_option(
            "bt-stop-timeout", f"{Config.TORRENT_TIMEOUT}"
        )
        await database.update_aria2("bt-stop-timeout", f"{Config.TORRENT_TIMEOUT}")

    if not (Config.INC_TASK_NOTIFY or Config.INC_TASK_RESUME):
        await database.trunc_table("tasks")

    await (await create_subprocess_exec("pkill", "-9", "-f", "gunicorn")).wait()
    if Config.BASE_URL:
        await _start_gunicorn(Config.BASE_URL_PORT)

    if Config.DATABASE_URL:
        await database.connect()
        config_dict = Config.get_all()
        await database.update_config(config_dict)
    else:
        await database.disconnect()
    await gather(initiate_search_tools(), start_from_queued(), rclone_serve_booter())
    add_job()
