from html import escape
from .. import LOGGER, user_data
from ..helper.ext_utils.bot_utils import (
    sync_to_async,
    get_telegraph_list,
    new_task,
)
from ..helper.mirror_leech_utils.gdrive_utils.search import GoogleDriveSearch
from ..helper.telegram_helper.button_build import ButtonMaker
from ..helper.telegram_helper.message_utils import send_message, edit_message


async def list_buttons(user_id, is_recursive=True, user_token=False):
    buttons = ButtonMaker()
    buttons.data_button(
        "Folders", f"list_types {user_id} folders {is_recursive} {user_token}"
    )
    buttons.data_button(
        "Files", f"list_types {user_id} files {is_recursive} {user_token}"
    )
    buttons.data_button(
        "Both", f"list_types {user_id} both {is_recursive} {user_token}"
    )
    buttons.data_button(
        f"Recursive: {is_recursive}",
        f"list_types {user_id} rec {is_recursive} {user_token}",
    )
    buttons.data_button(
        f"User Token: {user_token}",
        f"list_types {user_id} ut {is_recursive} {user_token}",
    )
    buttons.data_button("Cancel", f"list_types {user_id} cancel")
    return buttons.build_menu(2)


async def _list_drive(key, message, item_type, is_recursive, user_token, user_id):
    LOGGER.info(f"listing: {key}")
    if user_token:
        user_dict = user_data.get(user_id, {})
        raw_target = user_dict.get("GDRIVE_ID", "") or ""
        if not raw_target:
            await edit_message(message, "Set GDRIVE_ID in /usettings first!")
            return
        target_id = (
            raw_target if raw_target.startswith("mt:") else f"mt:{raw_target}"
        )
        LOGGER.info(target_id)
    else:
        target_id = ""
    telegraph_content, contents_no = await sync_to_async(
        GoogleDriveSearch(is_recursive=is_recursive, item_type=item_type).drive_list,
        key,
        target_id,
        user_id,
    )
    if telegraph_content:
        try:
            button = await get_telegraph_list(telegraph_content)
        except Exception as e:
            await edit_message(message, escape(str(e)))
            return
        msg = f"<b>Found {contents_no} result for <i>{escape(key)}</i></b>"
        await edit_message(message, msg, button)
    else:
        await edit_message(message, f"No result found for <i>{escape(key)}</i>")


@new_task
async def select_type(_, query):
    user_id = query.from_user.id
    message = query.message
    data = query.data.split()
    if user_id != int(data[1]):
        return await query.answer(text="Not Yours!", show_alert=True)
    elif data[2] == "rec":
        await query.answer()
        is_recursive = data[3] != "True"
        buttons = await list_buttons(user_id, is_recursive, data[4] == "True")
        return await edit_message(message, "Choose list options:", buttons)
    elif data[2] == "ut":
        await query.answer()
        user_token = data[4] != "True"
        buttons = await list_buttons(user_id, data[3] == "True", user_token)
        return await edit_message(message, "Choose list options:", buttons)
    elif data[2] == "cancel":
        await query.answer()
        return await edit_message(message, "list has been canceled!")
    if not message.reply_to_message or not message.reply_to_message.text:
        return await query.answer("Original search message not found!", show_alert=True)
    parts = message.reply_to_message.text.split(maxsplit=1)
    if len(parts) < 2:
        return await query.answer("Search key missing!", show_alert=True)
    key = parts[1].strip()
    await query.answer()
    item_type = data[2]
    is_recursive = data[3] == "True"
    user_token = data[4] == "True"
    await edit_message(message, f"<b>Searching for <i>{escape(key)}</i></b>")
    await _list_drive(key, message, item_type, is_recursive, user_token, user_id)


@new_task
async def gdrive_search(_, message):
    if len(message.text.split()) == 1:
        return await send_message(message, "Send a search key along with command")
    user_id = message.from_user.id if message.from_user else message.sender_chat.id
    buttons = await list_buttons(user_id)
    await send_message(message, "Choose list options:", buttons)


