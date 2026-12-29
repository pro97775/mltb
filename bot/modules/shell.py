from html import escape
from io import BytesIO

from .. import LOGGER
from ..helper.ext_utils.bot_utils import cmd_exec, new_task
from ..helper.telegram_helper.message_utils import send_message, send_file


@new_task
async def run_shell(_, message):
    cmd = message.text.split(maxsplit=1)
    if len(cmd) == 1:
        await send_message(message, "No command to execute was given.")
        return
    cmd = cmd[1]
    stdout, stderr, _ = await cmd_exec(cmd, shell=True)
    reply = ""
    plain_reply = ""
    if len(stdout) != 0:
        reply += f"*Stdout*\n<code>{escape(stdout)}</code>\n"
        plain_reply += f"*Stdout*\n{stdout}\n"
        LOGGER.info(f"Shell - {cmd} - {stdout}")
    if len(stderr) != 0:
        reply += f"*Stderr*\n<code>{escape(stderr)}</code>"
        plain_reply += f"*Stderr*\n{stderr}"
        LOGGER.error(f"Shell - {cmd} - {stderr}")
    if len(plain_reply) > 3000:
        with BytesIO(str.encode(plain_reply)) as out_file:
            out_file.name = "shell_output.txt"
            await send_file(message, out_file)
    elif len(reply) != 0:
        await send_message(message, reply)
    else:
        await send_message(message, "No Reply")
