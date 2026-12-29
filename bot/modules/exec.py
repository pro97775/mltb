from ast import Expr, parse as ast_parse
from asyncio import Lock
from contextlib import redirect_stdout
from html import escape
from io import StringIO, BytesIO
from textwrap import indent
from traceback import format_exc

from .. import LOGGER
from ..core.telegram_manager import TgClient
from ..helper.ext_utils.bot_utils import sync_to_async, new_task
from ..helper.telegram_helper.message_utils import send_file, send_message

namespaces = {}
_exec_lock = Lock()


def namespace_of(message):
    if message.chat.id not in namespaces:
        namespaces[message.chat.id] = {
            "__builtins__": globals()["__builtins__"],
            "bot": TgClient.bot,
            "message": message,
            "user": message.from_user or message.sender_chat,
            "chat": message.chat,
        }

    return namespaces[message.chat.id]


def log_input(message):
    LOGGER.info(
        f"IN: {message.text} (user={message.from_user.id if message.from_user else message.sender_chat.id}, chat={message.chat.id})"
    )


async def send(msg, message):
    if len(str(msg)) > 2000:
        with BytesIO(str.encode(str(msg))) as out_file:
            out_file.name = "output.txt"
            await send_file(message, out_file)
    else:
        LOGGER.info(f"OUT: '{msg}'")
        await send_message(message, f"<code>{escape(str(msg))}</code>")


@new_task
async def aioexecute(_, message):
    await send(await do("aexec", message), message)


@new_task
async def execute(_, message):
    await send(await do("exec", message), message)


def cleanup_code(code):
    if code.startswith("```") and code.endswith("```"):
        return "\n".join(code.split("\n")[1:-1])
    return code.strip("` \n")


async def do(func, message):
    log_input(message)
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        return "No code given."
    body = cleanup_code(parts[1])
    env = namespace_of(message)

    try:
        parsed = ast_parse(body, mode="exec")
        if parsed.body and isinstance(parsed.body[-1], Expr) and func == "exec":
            if len(parsed.body) == 1:
                wrapped = f"return (\n{indent(body, '  ')}\n)"
            else:
                wrapped = body
        else:
            wrapped = body
        local_ns = {}
        if func == "exec":
            exec(f"def __mltb_func__():\n{indent(wrapped, '  ')}", env, local_ns)
        else:
            exec(f"async def __mltb_func__():\n{indent(wrapped, '  ')}", env, local_ns)
        rfunc = local_ns["__mltb_func__"]
    except Exception as e:
        return f"{e.__class__.__name__}: {e}"

    stdout = StringIO()
    async with _exec_lock:
        try:
            with redirect_stdout(stdout):
                func_return = (
                    await sync_to_async(rfunc) if func == "exec" else await rfunc()
                )
        except Exception:
            value = stdout.getvalue()
            return f"{value}{format_exc()}"
        else:
            value = stdout.getvalue()
            if func_return is None:
                return value if value else None
            return f"{value}{func_return}"


@new_task
async def clear(_, message):
    log_input(message)
    if message.chat.id in namespaces:
        del namespaces[message.chat.id]
    await send("Locals Cleared.", message)
