from httpx import AsyncClient
from os import cpu_count
from asyncio.subprocess import PIPE
from functools import partial, wraps
from concurrent.futures import ThreadPoolExecutor
from asyncio import (
    CancelledError,
    create_subprocess_exec,
    create_subprocess_shell,
    run_coroutine_threadsafe,
    sleep,
)

from pyrogram.handlers import MessageHandler
from web.file_access import make_file_access_pin

from ... import user_data, bot_loop, LOGGER
from ...core.config_manager import Config
from ..telegram_helper.bot_commands import BotCommands
from ..telegram_helper.button_build import ButtonMaker
from .option_utils import safe_literal_eval
from .telegraph_helper import telegraph
from .help_messages import (
    YT_HELP_DICT,
    GDL_HELP_DICT,
    MIRROR_HELP_DICT,
    CLONE_HELP_DICT,
)

COMMAND_USAGE = {}

THREAD_POOL = ThreadPoolExecutor(max_workers=500)


def get_ffmpeg_threads():
    total = cpu_count() or 1
    wanted = Config.FFMPEG_CORES
    if wanted <= 0:
        return max(1, total // 2)
    return min(wanted, total)


def get_ffmpeg_cores():
    return ",".join(str(i) for i in reversed(range(get_ffmpeg_threads())))


class SetInterval:
    def __init__(self, interval, action, *args, **kwargs):
        self.interval = interval
        self.action = action
        self.task = bot_loop.create_task(self._set_interval(*args, **kwargs))

    async def _set_interval(self, *args, **kwargs):
        while True:
            await sleep(self.interval)
            try:
                await self.action(*args, **kwargs)
            except CancelledError:
                raise
            except Exception as e:
                LOGGER.error(f"SetInterval error in {self.action}: {e}")

    def cancel(self):
        self.task.cancel()


def _build_command_usage(help_dict, command_key):
    buttons = ButtonMaker()
    for name in list(help_dict.keys())[1:]:
        buttons.data_button(name, f"help {command_key} {name}")
    buttons.data_button("Close", "help close")
    COMMAND_USAGE[command_key] = [help_dict["main"], buttons.build_menu(3)]
    buttons.reset()


def create_help_buttons():
    _build_command_usage(MIRROR_HELP_DICT, "mirror")
    _build_command_usage(YT_HELP_DICT, "yt")
    _build_command_usage(GDL_HELP_DICT, "gdl")
    _build_command_usage(CLONE_HELP_DICT, "clone")


def bt_selection_buttons(id_):
    gid = id_[:12] if len(id_) > 25 else id_
    pin = make_file_access_pin(id_, Config.BOT_TOKEN)
    buttons = ButtonMaker()
    if Config.WEB_PINCODE:
        buttons.url_button("Select Files", f"{Config.BASE_URL}/app/files?gid={id_}")
        buttons.data_button("Pincode", f"sel pin {gid} {pin}")
    else:
        buttons.url_button(
            "Select Files", f"{Config.BASE_URL}/app/files?gid={id_}&pin={pin}"
        )
    buttons.data_button("Done Selecting", f"sel done {gid} {id_}")
    buttons.data_button("Close", "sel close")
    return buttons.build_menu(2)


async def get_telegraph_list(telegraph_content):
    path = [
        (
            await telegraph.create_page(
                title="Mirror-Leech-Bot Drive Search", content=content
            )
        )["path"]
        for content in telegraph_content
    ]
    if not path:
        return None
    if len(path) > 1:
        await telegraph.edit_telegraph(path, telegraph_content)
    buttons = ButtonMaker()
    buttons.url_button("🔎 VIEW", f"https://telegra.ph/{path[0]}")
    return buttons.build_menu(1)


def arg_parser(items, arg_base):

    if not items:
        return

    arg_start = -1
    i = 0
    total = len(items)

    bool_arg_set = {
        "-b",
        "-e",
        "-z",
        "-s",
        "-j",
        "-d",
        "-sv",
        "-ss",
        "-f",
        "-fd",
        "-fu",
        "-sync",
        "-hl",
        "-doc",
        "-med",
        "-ut",
        "-bt",
        "-ad",
        "-tb",
        "-ses",
    }

    while i < total:
        part = items[i]

        if part in arg_base:
            if arg_start == -1:
                arg_start = i

            if (
                i + 1 == total
                and part in bool_arg_set
                or part
                in [
                    "-s",
                    "-j",
                    "-f",
                    "-fd",
                    "-fu",
                    "-sync",
                    "-hl",
                    "-doc",
                    "-med",
                    "-ut",
                    "-bt",
                    "-ad",
                    "-tb",
                    "-ses",
                ]
            ):
                arg_base[part] = True
            else:
                sub_list = []
                for j in range(i + 1, total):
                    if items[j] in arg_base:
                        if part == "-c" and items[j] == "-c":
                            sub_list.append(items[j])
                            continue
                        if part in bool_arg_set and not sub_list:
                            arg_base[part] = True
                            break
                        if not sub_list:
                            break
                        check = " ".join(sub_list).strip()
                        if part != "-ff":
                            break
                        if check.startswith("[") and check.endswith("]"):
                            break
                        elif not check.startswith("["):
                            break
                    sub_list.append(items[j])
                if sub_list:
                    value = " ".join(sub_list)
                    if part == "-ff":
                        if not value.strip().startswith("["):
                            arg_base[part].add(value)
                        else:
                            try:
                                arg_base[part].add(tuple(safe_literal_eval(value)))
                            except Exception:
                                pass
                    else:
                        arg_base[part] = value
                    i += len(sub_list)
        i += 1
    if "link" in arg_base:
        link_items = items[:arg_start] if arg_start != -1 else items
        if link_items:
            arg_base["link"] = " ".join(link_items)


def get_size_bytes(size):
    size = str(size or "").lower().strip()
    try:
        if "k" in size:
            return int(float(size.split("k", 1)[0].strip()) * 1024)
        elif "m" in size:
            return int(float(size.split("m", 1)[0].strip()) * 1048576)
        elif "g" in size:
            return int(float(size.split("g", 1)[0].strip()) * 1073741824)
        elif "t" in size:
            return int(float(size.split("t", 1)[0].strip()) * 1099511627776)
    except (ValueError, TypeError):
        return 0
    return 0


async def get_content_type(url):
    try:
        async with AsyncClient(timeout=30) as client:
            response = await client.head(url, follow_redirects=True)
            content_type = response.headers.get("Content-Type")
            if response.status_code >= 400 or not content_type:
                async with client.stream("GET", url, follow_redirects=True) as stream_res:
                    content_type = stream_res.headers.get("Content-Type")
            return content_type
    except Exception:
        return None


def update_user_ldata(id_, key, value):
    user_data.setdefault(id_, {})
    user_data[id_][key] = value


async def cmd_exec(cmd, shell=False):
    if shell:
        proc = await create_subprocess_shell(cmd, stdout=PIPE, stderr=PIPE)
    else:
        proc = await create_subprocess_exec(*cmd, stdout=PIPE, stderr=PIPE)
    stdout, stderr = await proc.communicate()
    try:
        stdout = stdout.decode().strip()
    except (UnicodeDecodeError, AttributeError):
        stdout = "Unable to decode the response!"
    try:
        stderr = stderr.decode().strip()
    except (UnicodeDecodeError, AttributeError):
        stderr = "Unable to decode the error!"
    return stdout, stderr, proc.returncode


def new_task(func):
    @wraps(func)
    async def wrapper(*args, **kwargs):
        task = bot_loop.create_task(func(*args, **kwargs))
        return task

    return wrapper


async def sync_to_async(func, *args, wait=True, **kwargs):
    pfunc = partial(func, *args, **kwargs)
    future = bot_loop.run_in_executor(THREAD_POOL, pfunc)
    return await future if wait else future


def async_to_sync(func, *args, wait=True, **kwargs):
    future = run_coroutine_threadsafe(func(*args, **kwargs), bot_loop)
    return future.result() if wait else future


def loop_thread(func):
    @wraps(func)
    def wrapper(*args, wait=False, **kwargs):
        future = run_coroutine_threadsafe(func(*args, **kwargs), bot_loop)
        return future.result() if wait else future

    return wrapper


def _find_command_filters(flt):
    if hasattr(flt, "commands"):
        yield flt
    for attr in ("base", "other"):
        if child := getattr(flt, attr, None):
            yield from _find_command_filters(child)


def _build_command_map():
    from ...core.telegram_manager import TgClient

    mapping = {}
    for group in TgClient.bot.dispatcher.groups.values():
        for handler in group:
            if not isinstance(handler, MessageHandler):
                continue
            if handler.filters is None:
                continue
            for cmd_filter in _find_command_filters(handler.filters):
                for cmd in cmd_filter.commands:
                    mapping[cmd] = handler.callback
    return mapping


def _get_allowed_commands(include_clone=False):
    groups = [
        BotCommands.MirrorCommand,
        BotCommands.QbMirrorCommand,
        BotCommands.LeechCommand,
        BotCommands.QbLeechCommand,
        BotCommands.YtdlCommand,
        BotCommands.YtdlLeechCommand,
        BotCommands.GallerydlCommand,
        BotCommands.GallerydlLeechCommand,
    ]
    if include_clone:
        groups.append(BotCommands.CloneCommand)
    allowed = set()
    for group in groups:
        for cmd in group:
            allowed.add(cmd)
            if Config.CMD_SUFFIX and cmd.endswith(Config.CMD_SUFFIX):
                allowed.add(cmd[: -len(Config.CMD_SUFFIX)])
    return allowed


def resolve_command(command_str, allowed_commands=None):
    cmd_name = command_str.strip().lstrip("/")
    if not cmd_name:
        return None
    cmd_name = cmd_name.split(maxsplit=1)[0].split("@", 1)[0]
    allowed = (
        allowed_commands
        if allowed_commands is not None
        else _get_allowed_commands(include_clone=True)
    )
    if cmd_name not in allowed and (
        not Config.CMD_SUFFIX or (cmd_name + Config.CMD_SUFFIX) not in allowed
    ):
        LOGGER.warning(f"Disallowed or unknown command '{cmd_name}' (from '{command_str}')")
        return None
    mapping = _build_command_map()
    handler = mapping.get(cmd_name)
    if handler is None and Config.CMD_SUFFIX:
        handler = mapping.get(cmd_name + Config.CMD_SUFFIX)
    if handler is None:
        LOGGER.warning(f"Unknown command '{cmd_name}' (from '{command_str}')")
    return handler
