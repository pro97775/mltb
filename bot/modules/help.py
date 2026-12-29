from ..helper.ext_utils.bot_utils import COMMAND_USAGE, new_task
from ..helper.ext_utils.help_messages import (
    YT_HELP_DICT,
    GDL_HELP_DICT,
    MIRROR_HELP_DICT,
    CLONE_HELP_DICT,
)
from ..helper.telegram_helper.button_build import ButtonMaker
from ..helper.telegram_helper.filters import CustomFilters
from ..helper.telegram_helper.message_utils import edit_message, delete_message, send_message
from ..helper.ext_utils.help_messages import help_string


@new_task
async def arg_usage(_, query):
    data = query.data.split()
    message = query.message
    if not await CustomFilters.authorized("", query):
        await query.answer("Not Authorized!", show_alert=True)
        return
    await query.answer()
    if len(data) < 2:
        return
    if data[1] == "close":
        await delete_message(message)
    elif data[1] == "back" and len(data) > 2:
        back_map = {"m": "mirror", "y": "yt", "g": "gdl", "c": "clone"}
        if cmd := back_map.get(data[2]):
            if usage := COMMAND_USAGE.get(cmd):
                await edit_message(message, usage[0], usage[1])
    elif len(data) > 2:
        help_map = {
            "mirror": ("m", MIRROR_HELP_DICT),
            "yt": ("y", YT_HELP_DICT),
            "gdl": ("g", GDL_HELP_DICT),
            "clone": ("c", CLONE_HELP_DICT),
        }
        if entry := help_map.get(data[1]):
            back_key, help_dict = entry
            if content := help_dict.get(data[2]):
                buttons = ButtonMaker()
                buttons.data_button("Back", f"help back {back_key}")
                await edit_message(message, content, buttons.build_menu())


@new_task
async def bot_help(_, message):
    await send_message(message, help_string)
