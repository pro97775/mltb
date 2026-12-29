from html import escape
from httpx import AsyncClient
from apscheduler.triggers.interval import IntervalTrigger
from asyncio import Event, Lock, sleep
from datetime import datetime, timedelta
from feedparser import parse as feed_parse
from functools import partial
from io import BytesIO
from ipaddress import ip_address
from socket import getaddrinfo
from types import SimpleNamespace
from urllib.parse import urlparse
from pyrogram.filters import create
from pyrogram.handlers import MessageHandler
from time import time
from re import compile, I

from .. import scheduler, rss_dict, LOGGER
from ..core.config_manager import Config
from ..core.telegram_manager import TgClient
from ..helper.ext_utils.bot_utils import (
    _get_allowed_commands,
    arg_parser,
    get_size_bytes,
    new_task,
    resolve_command,
    sync_to_async,
)
from ..helper.ext_utils.status_utils import get_readable_file_size
from ..helper.ext_utils.db_handler import database
from ..helper.ext_utils.exceptions import RssShutdownException
from ..helper.ext_utils.help_messages import RSS_HELP_MESSAGE
from ..helper.telegram_helper.button_build import ButtonMaker
from ..helper.telegram_helper.filters import CustomFilters
from ..helper.telegram_helper.message_utils import (
    send_message,
    edit_message,
    send_rss,
    send_file,
    delete_message,
)

rss_dict_lock = Lock()
handler_dict = {}
size_regex = compile(r"(\d+(\.\d+)?\s?(GB|MB|KB|GiB|MiB|KiB))", I)

headers = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/117.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.5",
}


async def _is_safe_rss_url(url: str) -> bool:
    if not url or any(ch.isspace() for ch in url):
        return False
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    host = parsed.hostname.strip().lower()
    if host == "localhost" or host.endswith(".localhost"):
        return False
    try:
        ip = ip_address(host)
        return ip.is_global
    except ValueError:
        pass
    try:
        infos = await sync_to_async(getaddrinfo, host, None)
    except Exception:
        return False
    for info in infos:
        addr = info[4][0]
        try:
            if not ip_address(addr).is_global:
                return False
        except ValueError:
            return False
    return True


def _is_safe_feed_item_url(url: str) -> bool:
    if not url or any(ord(ch) <= 32 or ch == "\x7f" for ch in url):
        return False
    lower = url.lower()
    return lower.startswith(("http://", "https://", "magnet:"))


def _resolve_command(command_str):
    """Resolve an allowed download command string like 'ql -doc'."""
    if not command_str:
        return None
    allowed = _get_allowed_commands(include_clone=False)
    return resolve_command(command_str, allowed_commands=allowed)


def _cancel_user_handler(user_id):
    if event := handler_dict.pop(user_id, None):
        event.set()


def _parse_rss_chat(chat):
    rss_topic_id = rss_chat_id = None
    if isinstance(chat, int):
        rss_chat_id = chat
    elif isinstance(chat, str) and "|" in chat:
        chat_part, topic_part = chat.split("|", 1)
        rss_chat_id = int(chat_part) if chat_part.lstrip("-").isdigit() else chat_part
        topic_part = topic_part.strip()
        if topic_part:
            rss_topic_id = (
                int(topic_part) if topic_part.lstrip("-").isdigit() else topic_part
            )
    elif isinstance(chat, str) and chat.lstrip("-").isdigit():
        rss_chat_id = int(chat)
    elif chat:
        rss_chat_id = chat
    return rss_chat_id, rss_topic_id


async def _fetch_feed(url: str) -> str:
    if not await _is_safe_rss_url(url):
        raise ValueError("Blocked or invalid RSS feed URL.")
    current = url
    async with AsyncClient(
        headers=headers, follow_redirects=False, timeout=60
    ) as client:
        for _ in range(5):
            res = await client.get(current)
            if res.is_redirect and (loc := res.headers.get("location")):
                next_url = str(res.url.join(loc))
                if not await _is_safe_rss_url(next_url):
                    raise ValueError("Blocked RSS redirect target.")
                current = next_url
                continue
            res.raise_for_status()
            return res.text
    raise ValueError("Too many redirects while fetching RSS feed.")


async def _start_rss_download(
    url, command, user_id, rss_chat_id, rss_topic_id, item_title
):
    """Send a notification to RSS_CHAT and start the download directly."""
    handler = _resolve_command(command)
    if handler is None:
        LOGGER.error(f"RSS: Cannot start download, disallowed/unknown command: {command}")
        return
    if not _is_safe_feed_item_url(url):
        LOGGER.warning(f"RSS: Skipping unsafe feed item URL for '{item_title}'")
        return

    cmd_text = f"/{command.strip().lstrip('/')}"
    parts = cmd_text.split(maxsplit=1)
    if len(parts) > 1:
        cmd_text = f"{parts[0]} {url} {parts[1]}"
    else:
        cmd_text = f"{parts[0]} {url}"

    try:
        user = await TgClient.bot.get_users(user_id)
    except Exception as e:
        LOGGER.error(
            f"RSS: Failed to get user {user_id}, "
            f"cannot start download for '{item_title}': {e}"
        )
        return

    probe = SimpleNamespace(
        from_user=user,
        sender_chat=None,
        chat=SimpleNamespace(id=rss_chat_id),
        message_thread_id=rss_topic_id if isinstance(rss_topic_id, int) else None,
        topic_message=bool(rss_topic_id),
    )
    if not await CustomFilters.authorized("", probe):
        LOGGER.warning(
            f"RSS: User {user_id} is no longer authorized in {rss_chat_id}; skipping."
        )
        return

    msg = await send_rss(escape(cmd_text), rss_chat_id, rss_topic_id)
    if isinstance(msg, str):
        LOGGER.error(f"RSS: Failed to send to RSS_CHAT: {msg}")
        return

    msg.text = cmd_text
    msg.from_user = user
    msg._rss_trigger = True

    await handler(TgClient.bot, msg)


async def rss_menu(event):
    user_id = event.from_user.id
    buttons = ButtonMaker()
    buttons.data_button("Subscribe", f"rss sub {user_id}")
    buttons.data_button("Subscriptions", f"rss list {user_id} 0")
    buttons.data_button("Get Items", f"rss get {user_id}")
    buttons.data_button("Edit", f"rss edit {user_id}")
    buttons.data_button("Pause", f"rss pause {user_id}")
    buttons.data_button("Resume", f"rss resume {user_id}")
    buttons.data_button("Unsubscribe", f"rss unsubscribe {user_id}")
    if await CustomFilters.sudo("", event):
        buttons.data_button("All Subscriptions", f"rss listall {user_id} 0")
        buttons.data_button("Pause All", f"rss allpause {user_id}")
        buttons.data_button("Resume All", f"rss allresume {user_id}")
        buttons.data_button("Unsubscribe All", f"rss allunsub {user_id}")
        buttons.data_button("Delete User", f"rss deluser {user_id}")
        buttons.data_button("Use This Chat", f"rss setchat {user_id}")
        if scheduler.running:
            buttons.data_button("Shutdown Rss", f"rss shutdown {user_id}")
        else:
            buttons.data_button("Start Rss", f"rss start {user_id}")
    buttons.data_button("Close", f"rss close {user_id}")
    button = buttons.build_menu(2)
    if chat := Config.RSS_CHAT:
        rss_id, _ = _parse_rss_chat(chat)
        event_chat = getattr(event, "chat", None) or event.message.chat
        if event_chat.id == rss_id:
            chat_display = "This Chat"
        else:
            chat_display = f"<code>{escape(str(chat))}</code>"
    else:
        chat_display = "<b>Not Set!</b>"
    msg = f"Rss Menu | Users: {len(rss_dict)} | Running: {scheduler.running}\nRSS Chat: {chat_display}"
    return msg, button


async def update_rss_menu(query):
    msg, button = await rss_menu(query)
    await edit_message(query.message, msg, button)


@new_task
async def get_rss_menu(_, message):
    msg, button = await rss_menu(message)
    await send_message(message, msg, button)


@new_task
async def rss_sub(_, message, pre_event):
    actor = message.from_user or message.sender_chat
    if not actor:
        return
    user_id = actor.id
    _cancel_user_handler(user_id)
    if username := getattr(actor, "username", None):
        tag = f"@{username}"
    elif hasattr(actor, "mention"):
        tag = actor.mention
    else:
        tag = escape(getattr(actor, "title", str(user_id)))
    msg = ""
    items = message.text.split("\n")
    for index, item in enumerate(items, start=1):
        args = item.split()
        if len(args) < 2:
            await send_message(
                message,
                f"{escape(item)}. Wrong Input format. Read help message before adding new subscription!",
            )
            continue
        title = args[0].strip()
        if (user_feeds := rss_dict.get(user_id, False)) and title in user_feeds:
            await send_message(
                message,
                f"This title {escape(title)} already subscribed! Choose another title!",
            )
            continue
        feed_link = args[1].strip()
        if feed_link.startswith(("-inf", "-exf", "-c")):
            await send_message(
                message,
                f"Wrong input in line {index}! Add Title! Read the example!",
            )
            continue
        inf_lists = []
        exf_lists = []
        if len(args) > 2:
            arg_base = {"-c": None, "-inf": None, "-exf": None, "-stv": None}
            arg_parser(args[2:], arg_base)
            cmd = arg_base["-c"]
            inf = arg_base["-inf"]
            exf = arg_base["-exf"]
            stv = arg_base["-stv"]
            if stv is not None:
                stv = stv.lower() == "true"
            else:
                stv = False
            if cmd is not None and _resolve_command(cmd) is None:
                await send_message(
                    message,
                    f"Disallowed or unknown RSS command: <code>{escape(cmd)}</code>",
                )
                continue
            if inf is not None:
                filters_list = inf.split("|")
                for x in filters_list:
                    y = x.split(" or ")
                    inf_lists.append(y)
            if exf is not None:
                filters_list = exf.split("|")
                for x in filters_list:
                    y = x.split(" or ")
                    exf_lists.append(y)
        else:
            inf = None
            exf = None
            cmd = None
            stv = False
        try:
            html = await _fetch_feed(feed_link)
            rss_d = feed_parse(html)
            last_link = ""
            last_title = ""
            size = 0
            feed_title = rss_d.feed.get("title", "Unknown")
            if rss_d.entries:
                last_title = rss_d.entries[0].get("title", "")
                if rss_d.entries[0].get("size"):
                    size = int(rss_d.entries[0]["size"])
                elif rss_d.entries[0].get("summary"):
                    summary = rss_d.entries[0]["summary"]
                    matches = size_regex.findall(summary)
                    sizes = [match[0] for match in matches]
                    if sizes:
                        size = get_size_bytes(sizes[0])
                try:
                    last_link = rss_d.entries[0]["links"][1]["href"]
                except (IndexError, KeyError):
                    last_link = rss_d.entries[0].get("link", "")
            msg += "<b>Subscribed!</b>"
            msg += f"\n<b>Title: </b><code>{escape(title)}</code>\n<b>Feed Url: </b>{escape(feed_link)}"
            if rss_d.entries:
                msg += f"\n<b>latest record for </b>{escape(str(feed_title))}:"
                msg += f"\nName: <code>{escape(str(last_title))}</code>"
                msg += f"\n<b>Link: </b><code>{escape(str(last_link))}</code>"
                if size:
                    msg += f"\nSize: {get_readable_file_size(size)}"
            else:
                msg += "\n<b>Note:</b> Feed is currently empty, will be monitored for new items."
            msg += f"\n<b>Command: </b><code>{escape(str(cmd))}</code>"
            msg += f"\n<b>Filters:-</b>\ninf: <code>{escape(str(inf))}</code>\nexf: <code>{escape(str(exf))}</code>\n<b>sensitive: </b>{stv}"
            async with rss_dict_lock:
                rss_dict.setdefault(user_id, {})[title] = {
                    "link": feed_link,
                    "last_feed": last_link,
                    "last_title": last_title,
                    "inf": inf_lists,
                    "exf": exf_lists,
                    "paused": False,
                    "command": cmd,
                    "sensitive": stv,
                    "tag": tag,
                }
            LOGGER.info(
                f"Rss Feed Added: id: {user_id} - title: {title} - link: {feed_link} - c: {cmd} - inf: {inf} - exf: {exf} - stv: {stv}"
            )
        except (IndexError, AttributeError) as e:
            emsg = f"The link: {escape(feed_link)} doesn't seem to be a RSS feed or it's region-blocked!"
            await send_message(message, emsg + "\nError: " + escape(str(e)))
        except Exception as e:
            await send_message(message, escape(str(e)))
    if msg:
        await database.rss_update(user_id)
        await send_message(message, msg)
        is_sudo = await CustomFilters.sudo("", message)
        if scheduler.state == 2:
            scheduler.resume()
        elif is_sudo and not scheduler.running:
            add_job()
            scheduler.start()
    await update_rss_menu(pre_event)


async def get_user_id(title):
    async with rss_dict_lock:
        return next(
            (
                (True, user_id)
                for user_id, feed in rss_dict.items()
                if title in feed
            ),
            (False, False),
        )


@new_task
async def rss_update(_, message, pre_event, state, target_user_id=None):
    actor = message.from_user or message.sender_chat
    if not actor:
        return
    actor_id = actor.id
    _cancel_user_handler(actor_id)
    base_user_id = target_user_id if target_user_id is not None else actor_id
    titles = message.text.split()
    is_sudo = await CustomFilters.sudo("", message)
    updated = []
    dirty_users = set()
    deleted_users = set()
    for title in titles:
        title = title.strip()
        uid = base_user_id
        res = rss_dict.get(uid, {}).get(title, False)
        if not res and is_sudo:
            res, found_uid = await get_user_id(title)
            if res:
                uid = found_uid
        if not res:
            await send_message(message, f"{escape(title)} not found!")
            continue
        feed_data = rss_dict.get(uid, {}).get(title)
        if not feed_data:
            await send_message(message, f"{escape(title)} not found!")
            continue
        istate = feed_data.get("paused", False)
        if istate and state == "pause" or not istate and state == "resume":
            await send_message(message, f"{escape(title)} already {state}d!")
            continue
        async with rss_dict_lock:
            if uid not in rss_dict or title not in rss_dict[uid]:
                continue
            updated.append(title)
            if state == "unsubscribe":
                del rss_dict[uid][title]
                if not rss_dict[uid]:
                    del rss_dict[uid]
                    deleted_users.add(uid)
                    dirty_users.discard(uid)
                else:
                    dirty_users.add(uid)
            elif state == "pause":
                rss_dict[uid][title]["paused"] = True
                dirty_users.add(uid)
            elif state == "resume":
                rss_dict[uid][title]["paused"] = False
                dirty_users.add(uid)
        if state == "resume":
            if scheduler.state == 2:
                scheduler.resume()
            elif is_sudo and not scheduler.running:
                add_job()
                scheduler.start()
    for uid in deleted_users:
        await database.rss_delete(uid)
    for uid in dirty_users:
        await database.rss_update(uid)
    if not rss_dict and deleted_users:
        await database.trunc_table("rss")
    if updated:
        LOGGER.info(f"Rss link with Title(s): {updated} has been {state}d!")
        await send_message(
            message,
            f"Rss links with Title(s): <code>{escape(str(updated))}</code> has been {state}d!",
        )
    await update_rss_menu(pre_event)


async def rss_list(query, start, all_users=False, target_user_id=None):
    user_id = target_user_id if target_user_id is not None else query.from_user.id
    buttons = ButtonMaker()
    if all_users:
        list_feed = f"<b>All subscriptions | Page: {int(start / 5)} </b>"
        async with rss_dict_lock:
            entries = [
                (title, data)
                for titles in rss_dict.values()
                for title, data in titles.items()
            ]
            keysCount = len(entries)
            for title, data in entries[start : start + 5]:
                list_feed += f"\n\n<b>Title:</b> <code>{escape(title)}</code>\n"
                list_feed += f"<b>Feed Url:</b> <code>{escape(str(data['link']))}</code>\n"
                list_feed += f"<b>Command:</b> <code>{escape(str(data['command']))}</code>\n"
                list_feed += f"<b>Inf:</b> <code>{escape(str(data['inf']))}</code>\n"
                list_feed += f"<b>Exf:</b> <code>{escape(str(data['exf']))}</code>\n"
                list_feed += f"<b>Sensitive:</b> <code>{data.get('sensitive', False)}</code>\n"
                list_feed += f"<b>Paused:</b> <code>{data['paused']}</code>\n"
                list_feed += f"<b>User:</b> {data['tag'].replace('@', '', 1)}"
    else:
        list_feed = f"<b>Your subscriptions | Page: {int(start / 5)} </b>"
        async with rss_dict_lock:
            user_feeds = rss_dict.get(user_id, {})
            keysCount = len(user_feeds)
            for title, data in list(user_feeds.items())[start : start + 5]:
                list_feed += f"\n\n<b>Title:</b> <code>{escape(title)}</code>\n<b>Feed Url: </b><code>{escape(str(data['link']))}</code>\n"
                list_feed += f"<b>Command:</b> <code>{escape(str(data['command']))}</code>\n"
                list_feed += f"<b>Inf:</b> <code>{escape(str(data['inf']))}</code>\n"
                list_feed += f"<b>Exf:</b> <code>{escape(str(data['exf']))}</code>\n"
                list_feed += (
                    f"<b>Sensitive:</b> <code>{data.get('sensitive', False)}</code>\n"
                )
                list_feed += f"<b>Paused:</b> <code>{data['paused']}</code>\n"
    buttons.data_button("Back", f"rss back {user_id}")
    buttons.data_button("Close", f"rss close {user_id}")
    if keysCount > 5:
        action = "listall" if all_users else "list"
        for x in range(0, keysCount, 5):
            buttons.data_button(
                f"{int(x / 5)}", f"rss {action} {user_id} {x}", position="footer"
            )
    button = buttons.build_menu(2)
    if query.message.text and query.message.text.html == list_feed:
        return
    await edit_message(query.message, list_feed, button)


@new_task
async def rss_get(_, message, pre_event, target_user_id=None):
    actor = message.from_user or message.sender_chat
    if not actor:
        return
    _cancel_user_handler(actor.id)
    user_id = target_user_id if target_user_id is not None else actor.id
    args = message.text.split()
    if len(args) < 2:
        await send_message(
            message,
            f"{escape(str(args))}. Wrong Input format. You should add number of the items you want to get. Read help message before adding new subscription!",
        )
        await update_rss_menu(pre_event)
        return
    msg = None
    try:
        title = args[0]
        count = int(args[1])
        data = rss_dict.get(user_id, {}).get(title, False)
        if data and count > 0:
            try:
                msg = await send_message(
                    message, f"Getting the last <b>{count}</b> item(s) from {escape(title)}"
                )
                html = await _fetch_feed(data["link"])
                rss_d = feed_parse(html)
                item_info = ""
                for item_num in range(count):
                    try:
                        link = rss_d.entries[item_num]["links"][1]["href"]
                    except (IndexError, KeyError):
                        link = rss_d.entries[item_num]["link"]
                    item_info += f"<b>Name: </b><code>{escape(str(rss_d.entries[item_num]['title']))}</code>\n"
                    item_info += f"<b>Link: </b><code>{escape(str(link))}</code>\n\n"
                item_info_ecd = item_info.encode()
                if len(item_info_ecd) > 4000:
                    with BytesIO(item_info_ecd) as out_file:
                        out_file.name = f"rssGet {title} items_no. {count}.txt"
                        await send_file(message, out_file)
                    await delete_message(msg)
                else:
                    await edit_message(msg, item_info)
            except IndexError as e:
                LOGGER.error(str(e))
                await edit_message(
                    msg, "Parse depth exceeded. Try again with a lower value."
                )
            except Exception as e:
                LOGGER.error(str(e))
                if msg:
                    await edit_message(msg, escape(str(e)))
                else:
                    await send_message(message, escape(str(e)))
        else:
            await send_message(message, "Enter a valid title. Title not found!")
    except Exception as e:
        LOGGER.error(str(e))
        await send_message(message, f"Enter a valid value!. {escape(str(e))}")
    await update_rss_menu(pre_event)


@new_task
async def rss_edit(_, message, pre_event, target_user_id=None):
    actor = message.from_user or message.sender_chat
    if not actor:
        return
    _cancel_user_handler(actor.id)
    user_id = target_user_id if target_user_id is not None else actor.id
    items = message.text.split("\n")
    updated = False
    for item in items:
        args = item.split()
        if not args:
            continue
        if len(args) < 2:
            await send_message(
                message,
                f"{escape(item)}. Wrong Input format. Read help message before editing!",
            )
            continue
        title = args[0].strip()
        if not rss_dict.get(user_id, {}).get(title, False):
            await send_message(message, "Enter a valid title. Title not found!")
            continue
        inf_lists = []
        exf_lists = []
        arg_base = {"-c": None, "-inf": None, "-exf": None, "-stv": None}
        arg_parser(args[1:], arg_base)
        cmd = arg_base["-c"]
        inf = arg_base["-inf"]
        exf = arg_base["-exf"]
        stv = arg_base["-stv"]
        if cmd is not None and cmd.lower() != "none" and _resolve_command(cmd) is None:
            await send_message(
                message,
                f"Disallowed or unknown RSS command: <code>{escape(cmd)}</code>",
            )
            continue
        async with rss_dict_lock:
            if user_id not in rss_dict or title not in rss_dict[user_id]:
                continue
            updated = True
            if stv is not None:
                stv = stv.lower() == "true"
                rss_dict[user_id][title]["sensitive"] = stv
            if cmd is not None:
                if cmd.lower() == "none":
                    cmd = None
                rss_dict[user_id][title]["command"] = cmd
            if inf is not None:
                if inf.lower() != "none":
                    filters_list = inf.split("|")
                    for x in filters_list:
                        y = x.split(" or ")
                        inf_lists.append(y)
                rss_dict[user_id][title]["inf"] = inf_lists
            if exf is not None:
                if exf.lower() != "none":
                    filters_list = exf.split("|")
                    for x in filters_list:
                        y = x.split(" or ")
                        exf_lists.append(y)
                rss_dict[user_id][title]["exf"] = exf_lists
    if updated:
        await database.rss_update(user_id)
    await update_rss_menu(pre_event)


@new_task
async def rss_delete(_, message, pre_event):
    actor = message.from_user or message.sender_chat
    if not actor:
        return
    _cancel_user_handler(actor.id)
    if not await CustomFilters.sudo("", message):
        await send_message(message, "You don't have permission!")
        return
    users = message.text.split()
    for user in users:
        try:
            uid = int(user)
        except ValueError:
            await send_message(message, f"Invalid user ID: <code>{escape(user)}</code>")
            continue
        async with rss_dict_lock:
            removed = rss_dict.pop(uid, None)
        if removed is not None:
            await database.rss_delete(uid)
    await update_rss_menu(pre_event)


async def event_handler(client, query, pfunc):
    user_id = query.from_user.id
    _cancel_user_handler(user_id)
    cancel_event = Event()
    handler_dict[user_id] = cancel_event
    start_time = time()

    async def event_filter(_, __, event):
        user = event.from_user or event.sender_chat
        return bool(
            user
            and user.id == user_id
            and event.chat.id == query.message.chat.id
            and event.text
        )

    handler = client.add_handler(MessageHandler(pfunc, create(event_filter)), group=-1)
    try:
        while not cancel_event.is_set():
            await sleep(0.5)
            if time() - start_time > 60:
                cancel_event.set()
                await update_rss_menu(query)
    finally:
        if handler_dict.get(user_id) is cancel_event:
            handler_dict.pop(user_id, None)
        client.remove_handler(*handler)


@new_task
async def rss_listener(client, query):
    user_id = query.from_user.id
    message = query.message
    data = query.data.split()
    if len(data) < 3:
        await query.answer(text="Invalid action!", show_alert=True)
        return
    if not await CustomFilters.authorized("", query):
        await query.answer(
            text="You don't have permission to use these buttons!", show_alert=True
        )
        return
    is_sudo = await CustomFilters.sudo("", query)
    target_uid = int(data[2])
    sudo_actions = {"deluser", "listall", "shutdown", "start", "setchat"}
    if data[1].startswith("all") or data[1] in sudo_actions:
        if not is_sudo:
            await query.answer(
                text="You don't have permission to use these buttons!", show_alert=True
            )
            return
    elif target_uid != user_id and not is_sudo:
        await query.answer(
            text="You don't have permission to use these buttons!", show_alert=True
        )
        return
    if data[1] == "close":
        await query.answer()
        _cancel_user_handler(user_id)
        await delete_message(message.reply_to_message)
        await delete_message(message)
    elif data[1] == "back":
        await query.answer()
        _cancel_user_handler(user_id)
        await update_rss_menu(query)
    elif data[1] == "sub":
        await query.answer()
        _cancel_user_handler(user_id)
        buttons = ButtonMaker()
        buttons.data_button("Back", f"rss back {user_id}")
        buttons.data_button("Close", f"rss close {user_id}")
        button = buttons.build_menu(2)
        await edit_message(message, RSS_HELP_MESSAGE, button)
        pfunc = partial(rss_sub, pre_event=query)
        await event_handler(client, query, pfunc)
    elif data[1] == "list":
        _cancel_user_handler(user_id)
        if len(rss_dict.get(target_uid, {})) == 0:
            await query.answer(text="No subscriptions!", show_alert=True)
        else:
            await query.answer()
            start = int(data[3])
            await rss_list(query, start, target_user_id=target_uid)
    elif data[1] == "get":
        _cancel_user_handler(user_id)
        if len(rss_dict.get(target_uid, {})) == 0:
            await query.answer(text="No subscriptions!", show_alert=True)
        else:
            await query.answer()
            buttons = ButtonMaker()
            buttons.data_button("Back", f"rss back {user_id}")
            buttons.data_button("Close", f"rss close {user_id}")
            button = buttons.build_menu(2)
            await edit_message(
                message,
                "Send one title with value separated by space get last X items.\nTitle Value\nTimeout: 60 sec.",
                button,
            )
            pfunc = partial(rss_get, pre_event=query, target_user_id=target_uid)
            await event_handler(client, query, pfunc)
    elif data[1] in ["unsubscribe", "pause", "resume"]:
        _cancel_user_handler(user_id)
        if len(rss_dict.get(target_uid, {})) == 0:
            await query.answer(text="No subscriptions!", show_alert=True)
        else:
            await query.answer()
            buttons = ButtonMaker()
            buttons.data_button("Back", f"rss back {user_id}")
            if data[1] == "pause":
                buttons.data_button("Pause AllMyFeeds", f"rss uallpause {target_uid}")
            elif data[1] == "resume":
                buttons.data_button("Resume AllMyFeeds", f"rss uallresume {target_uid}")
            elif data[1] == "unsubscribe":
                buttons.data_button("Unsub AllMyFeeds", f"rss uallunsub {target_uid}")
            buttons.data_button("Close", f"rss close {user_id}")
            button = buttons.build_menu(2)
            await edit_message(
                message,
                f"Send one or more rss titles separated by space to {data[1]}.\nTimeout: 60 sec.",
                button,
            )
            pfunc = partial(
                rss_update, pre_event=query, state=data[1], target_user_id=target_uid
            )
            await event_handler(client, query, pfunc)
    elif data[1] == "edit":
        _cancel_user_handler(user_id)
        if len(rss_dict.get(target_uid, {})) == 0:
            await query.answer(text="No subscriptions!", show_alert=True)
        else:
            await query.answer()
            buttons = ButtonMaker()
            buttons.data_button("Back", f"rss back {user_id}")
            buttons.data_button("Close", f"rss close {user_id}")
            button = buttons.build_menu(2)
            msg = """Send one or more rss titles with new filters or command separated by new line.
Examples:
Title1 -c mirror -up remote:path/subdir -exf none -inf 1080 or 720 -stv true
Title2 -c none -inf none -stv false
Title3 -c mirror -rcf xxx -up xxx -z pswd -stv false
Note: Only what you provide will be edited, the rest will be the same like example 2: exf will stay same as it is.
Timeout: 60 sec. Argument -c for command and arguments
            """
            await edit_message(message, msg, button)
            pfunc = partial(rss_edit, pre_event=query, target_user_id=target_uid)
            await event_handler(client, query, pfunc)
    elif data[1].startswith("uall"):
        _cancel_user_handler(user_id)
        if len(rss_dict.get(target_uid, {})) == 0:
            await query.answer(text="No subscriptions!", show_alert=True)
            return
        await query.answer()
        if data[1].endswith("unsub"):
            async with rss_dict_lock:
                rss_dict.pop(target_uid, None)
            await database.rss_delete(target_uid)
        elif data[1].endswith("pause"):
            async with rss_dict_lock:
                for info in rss_dict.get(target_uid, {}).values():
                    info["paused"] = True
            await database.rss_update(target_uid)
        elif data[1].endswith("resume"):
            async with rss_dict_lock:
                for info in rss_dict.get(target_uid, {}).values():
                    info["paused"] = False
            if scheduler.state == 2:
                scheduler.resume()
            await database.rss_update(target_uid)
        await update_rss_menu(query)
    elif data[1].startswith("all"):
        if len(rss_dict) == 0:
            await query.answer(text="No subscriptions!", show_alert=True)
            return
        await query.answer()
        if data[1].endswith("unsub"):
            async with rss_dict_lock:
                rss_dict.clear()
            await database.trunc_table("rss")
            await update_rss_menu(query)
        elif data[1].endswith("pause"):
            async with rss_dict_lock:
                for user_feeds in rss_dict.values():
                    for feed in user_feeds.values():
                        feed["paused"] = True
            if scheduler.running:
                scheduler.pause()
            await database.rss_update_all()
        elif data[1].endswith("resume"):
            async with rss_dict_lock:
                for user_feeds in rss_dict.values():
                    for feed in user_feeds.values():
                        feed["paused"] = False
            if scheduler.state == 2:
                scheduler.resume()
            elif not scheduler.running:
                add_job()
                scheduler.start()
                await update_rss_menu(query)
            await database.rss_update_all()
    elif data[1] == "deluser":
        if len(rss_dict) == 0:
            await query.answer(text="No subscriptions!", show_alert=True)
        else:
            await query.answer()
            buttons = ButtonMaker()
            buttons.data_button("Back", f"rss back {user_id}")
            buttons.data_button("Close", f"rss close {user_id}")
            button = buttons.build_menu(2)
            msg = "Send one or more user_id separated by space to delete their resources.\nTimeout: 60 sec."
            await edit_message(message, msg, button)
            pfunc = partial(rss_delete, pre_event=query)
            await event_handler(client, query, pfunc)
    elif data[1] == "listall":
        if not rss_dict:
            await query.answer(text="No subscriptions!", show_alert=True)
        else:
            await query.answer()
            start = int(data[3])
            await rss_list(query, start, all_users=True, target_user_id=target_uid)
    elif data[1] == "shutdown":
        if scheduler.running:
            await query.answer()
            scheduler.shutdown(wait=False)
            await sleep(0.5)
            await update_rss_menu(query)
        else:
            await query.answer(text="Already Stopped!", show_alert=True)
    elif data[1] == "start":
        if not scheduler.running:
            await query.answer()
            add_job()
            scheduler.start()
            await update_rss_menu(query)
        else:
            await query.answer(text="Already Running!", show_alert=True)
    elif data[1] == "setchat":
        chat_id = message.chat.id
        topic_msg = getattr(message, "topic_message", False)
        thread_id = message.message_thread_id if topic_msg else None
        chat_value = f"{chat_id}|{thread_id}" if thread_id else str(chat_id)
        old_value = Config.RSS_CHAT
        Config.set("RSS_CHAT", chat_value)
        await database.update_config({"RSS_CHAT": chat_value})
        await query.answer(text=f"RSS_CHAT set to {chat_value}", show_alert=True)
        if not scheduler.running:
            add_job()
            scheduler.start()
        if str(old_value) != chat_value:
            await update_rss_menu(query)


async def rss_monitor():
    chat = Config.RSS_CHAT
    if not chat:
        LOGGER.warning("RSS_CHAT not added! Shutting down rss scheduler...")
        scheduler.shutdown(wait=False)
        return
    if len(rss_dict) == 0:
        scheduler.pause()
        return
    all_paused = True
    rss_chat_id, rss_topic_id = _parse_rss_chat(chat)
    async with rss_dict_lock:
        snapshot = [
            (user, [(title, dict(data)) for title, data in items.items()])
            for user, items in rss_dict.items()
        ]
    for user, items in snapshot:
        for title, data in items:
            try:
                if data["paused"]:
                    continue
                all_paused = False
                tries = 0
                while True:
                    try:
                        html = await _fetch_feed(data["link"])
                        break
                    except ValueError:
                        raise
                    except Exception:
                        tries += 1
                        if tries > 3:
                            raise
                        continue
                rss_d = feed_parse(html)
                if not rss_d.entries:
                    LOGGER.warning(
                        f"No entries found for > Feed Title: {title} - Feed Link: {data['link']}"
                    )
                    continue
                entry0 = rss_d.entries[0]
                links = entry0.get("links", [])
                if len(links) > 1:
                    last_link = links[1].get("href")
                elif links:
                    last_link = links[0].get("href")
                else:
                    last_link = entry0.get("link")
                last_title = entry0.get("title")
                if data["last_feed"] == last_link or data["last_title"] == last_title:
                    continue
                feed_count = 0
                while True:
                    try:
                        await sleep(10)
                    except Exception:
                        raise RssShutdownException("Rss Monitor Stopped!")
                    try:
                        item_title = rss_d.entries[feed_count]["title"]
                        try:
                            url = rss_d.entries[feed_count]["links"][1]["href"]
                        except (IndexError, KeyError):
                            url = rss_d.entries[feed_count]["link"]
                        if data["last_feed"] == url or data["last_title"] == item_title:
                            break
                        if rss_d.entries[feed_count].get("size"):
                            size = int(rss_d.entries[feed_count]["size"])
                        elif rss_d.entries[feed_count].get("summary"):
                            summary = rss_d.entries[feed_count]["summary"]
                            matches = size_regex.findall(summary)
                            sizes = [match[0] for match in matches]
                            size = get_size_bytes(sizes[0]) if sizes else 0
                        else:
                            size = 0
                    except IndexError:
                        LOGGER.warning(
                            f"Reached Max index no. {feed_count} for this feed: {title}. Maybe you need to use less RSS_DELAY to not miss some torrents"
                        )
                        break
                    parse = True
                    sensitive = data.get("sensitive", False)
                    for flist in data["inf"]:
                        if (
                            sensitive
                            and all(x not in item_title for x in flist)
                        ) or (
                            not sensitive
                            and all(x.lower() not in item_title.lower() for x in flist)
                        ):
                            parse = False
                            feed_count += 1
                            break
                    if not parse:
                        continue
                    for flist in data["exf"]:
                        if (
                            sensitive
                            and any(x in item_title for x in flist)
                        ) or (
                            not sensitive
                            and any(x.lower() in item_title.lower() for x in flist)
                        ):
                            parse = False
                            feed_count += 1
                            break
                    if not parse:
                        continue
                    if command := data["command"]:
                        if (
                            size
                            and Config.RSS_SIZE_LIMIT
                            and Config.RSS_SIZE_LIMIT < size
                        ):
                            feed_count += 1
                            continue
                        await _start_rss_download(
                            url=url,
                            command=command,
                            user_id=user,
                            rss_chat_id=rss_chat_id,
                            rss_topic_id=rss_topic_id,
                            item_title=item_title,
                        )
                    else:
                        feed_msg = f"<b>Name: </b><code>{escape(str(item_title))}</code>"
                        feed_msg += f"\n\n<b>Link: </b><code>{escape(str(url))}</code>"
                        if size:
                            feed_msg += f"\n<b>Size: </b>{get_readable_file_size(size)}"
                        feed_msg += f"\n<b>Tag: </b>{data['tag']} <code>{user}</code>"
                        await send_rss(feed_msg, rss_chat_id, rss_topic_id)
                    feed_count += 1
                async with rss_dict_lock:
                    if user not in rss_dict or not rss_dict[user].get(title, False):
                        continue
                    rss_dict[user][title].update(
                        {"last_feed": last_link, "last_title": last_title}
                    )
                await database.rss_update(user)
                LOGGER.info(f"Feed Name: {title}")
                LOGGER.info(f"Last item: {last_link}")
            except RssShutdownException as ex:
                LOGGER.info(ex)
                break
            except Exception as e:
                LOGGER.error(f"{e} - Feed Name: {title} - Feed Link: {data['link']}")
                continue
    if all_paused:
        scheduler.pause()


def add_job():
    scheduler.add_job(
        rss_monitor,
        trigger=IntervalTrigger(seconds=Config.RSS_DELAY),
        id="0",
        name="RSS",
        misfire_grace_time=15,
        max_instances=1,
        next_run_time=datetime.now() + timedelta(seconds=20),
        replace_existing=True,
    )


add_job()
scheduler.start()
