from html import escape
from PIL import Image
from aioshutil import rmtree
from asyncio import sleep
from logging import getLogger
from natsort import natsorted
from os import walk, path as ospath
from time import time
from re import match as re_match, sub as re_sub
from pyrogram.errors import FloodWait, RPCError, FloodPremiumWait, BadRequest
from pyrogram.types import (
    InputMediaVideo,
    InputMediaDocument,
    InputMediaPhoto,
)
from aiofiles.os import (
    remove,
    path as aiopath,
    rename,
)

from .... import intervals
from ....core.config_manager import Config
from ....core.telegram_manager import TgClient
from ...ext_utils.bot_utils import sync_to_async
from ...ext_utils.files_utils import is_archive, get_base_name
from ...telegram_helper.message_utils import delete_message, send_message_to_chat
from ...ext_utils.media_utils import (
    get_media_info,
    get_document_type,
    get_video_thumbnail,
    get_audio_thumbnail,
    get_multiple_frames_thumbnail,
)

LOGGER = getLogger(__name__)


class TelegramUploader:
    def __init__(self, listener, path):
        self._last_uploaded = 0
        self._processed_bytes = 0
        self._listener = listener
        self._path = path
        self._start_time = time()
        self._total_files = 0
        self._thumb = self._listener.thumb or f"thumbnails/{listener.user_id}.jpg"
        self._msgs_dict = {}
        self._corrupted = 0
        self._media_dict = {"videos": {}, "documents": {}}
        self._last_msg_in_group = False
        self._up_path = ""
        self._lprefix = ""
        self._media_group = False
        self._is_private = False
        self._sent_msg = None
        self._log_msg = None
        self._bot_pm = False
        self._user_session = self._listener.user_transmission
        self._error = ""
        self._base_msg = None
        self._files_links = False

    async def _upload_progress(self, current, _):
        if self._listener.is_cancelled:
            if self._user_session:
                TgClient.user.stop_transmission()
            else:
                self._listener.client.stop_transmission()
        chunk_size = current - self._last_uploaded
        self._last_uploaded = current
        self._processed_bytes += chunk_size

    async def _user_settings(self):
        self._media_group = self._listener.user_dict.get("MEDIA_GROUP", False) or (
            Config.MEDIA_GROUP
            if "MEDIA_GROUP" not in self._listener.user_dict
            else False
        )
        self._lprefix = self._listener.user_dict.get("LEECH_FILENAME_PREFIX") or (
            Config.LEECH_FILENAME_PREFIX
            if "LEECH_FILENAME_PREFIX" not in self._listener.user_dict
            else ""
        )
        if self._thumb != "none" and not await aiopath.exists(self._thumb):
            self._thumb = None
        self._files_links = self._listener.user_dict.get("FILES_LINKS", False) or (
            Config.FILES_LINKS
            if "FILES_LINKS" not in self._listener.user_dict
            else False
        )
        self._bot_pm = self._listener.user_dict.get("BOT_PM") or Config.BOT_PM

    async def _msg_to_reply(self):
        if self._listener.up_dest:
            msg = (
                self._listener.message.link
                if self._listener.is_super_chat
                else (self._listener.message.text or "").lstrip("/")
            )
            try:
                if self._user_session:
                    self._sent_msg = await TgClient.user.send_message(
                        chat_id=self._listener.up_dest,
                        text=msg,
                        message_thread_id=self._listener.chat_thread_id,
                        disable_notification=True,
                    )
                else:
                    self._sent_msg = await self._listener.client.send_message(
                        chat_id=self._listener.up_dest,
                        text=msg,
                        message_thread_id=self._listener.chat_thread_id,
                        disable_notification=True,
                    )
                self._is_private = (
                    getattr(self._sent_msg.chat.type, "name", "") == "PRIVATE"
                )
                self._log_msg = self._sent_msg
            except Exception as e:
                await self._listener.on_upload_error(str(e))
                return False
            finally:
                self._base_msg = self._sent_msg
            if self._listener.leech_dest:
                try:
                    leech_dest = self._listener.leech_dest
                    if not isinstance(leech_dest, int):
                        if "|" in str(leech_dest):
                            leech_dest, _ = str(leech_dest).split("|", 1)
                        if str(leech_dest).lstrip("-").isdigit():
                            leech_dest = int(leech_dest)
                    await self._log_msg.copy(chat_id=leech_dest)
                except Exception as e:
                    if not self._listener.is_cancelled:
                        LOGGER.error(
                            f"Failed to copy 'Leech Started' message to {self._listener.leech_dest}: {e}"
                        )
                        await send_message_to_chat(
                            self._listener.user_id,
                            f"Failed to send 'Leech Started' message to {escape(str(self._listener.leech_dest))}\n{escape(str(e))}",
                        )
        elif self._user_session:
            self._sent_msg = await TgClient.user.get_messages(
                chat_id=self._listener.message.chat.id, message_ids=self._listener.mid
            )
            if self._sent_msg is None:
                self._sent_msg = await TgClient.user.send_message(
                    chat_id=self._listener.message.chat.id,
                    text="Deleted Cmd Message! Don't delete the cmd message again!",
                    disable_notification=True,
                )
        else:
            self._sent_msg = self._listener.message
        return True

    async def _prepare_file(self, file_, dirpath):
        plain_prefix = ""
        if self._lprefix:
            cap_mono = f"{self._lprefix} <code>{escape(file_)}</code>"
            plain_prefix = re_sub("<.*?>", "", self._lprefix)
            target_name = f"{plain_prefix} {file_}"
            new_path = ospath.join(dirpath, target_name)
            await rename(self._up_path, new_path)
            self._up_path = new_path
        else:
            target_name = file_
            cap_mono = f"<code>{escape(file_)}</code>"
        if len(target_name) > 60:
            if is_archive(target_name):
                name = get_base_name(target_name)
                ext = target_name.split(name, 1)[1]
            elif match := re_match(
                r".+(?=\..+\.0*\d+$)|.+(?=\.part\d+\..+$)", target_name
            ):
                name = match.group(0)
                ext = target_name.split(name, 1)[1]
            elif len(fsplit := ospath.splitext(target_name)) > 1:
                name = fsplit[0]
                ext = fsplit[1]
            else:
                name = target_name
                ext = ""
            extn = len(ext)
            remain = max(1, 60 - extn)
            name = name[:remain]
            new_path = ospath.join(dirpath, f"{name}{ext}")
            await rename(self._up_path, new_path)
            self._up_path = new_path
        return cap_mono

    def _get_input_media(self, subkey, key):
        rlist = []
        for msg in self._media_dict[key][subkey]:
            if key == "videos":
                input_media = InputMediaVideo(
                    media=msg.video.file_id, caption=msg.caption
                )
            else:
                input_media = InputMediaDocument(
                    media=msg.document.file_id, caption=msg.caption
                )
            rlist.append(input_media)
        return rlist

    async def _send_screenshots(self, dirpath, outputs):
        inputs = [
            InputMediaPhoto(ospath.join(dirpath, p), p.rsplit("/", 1)[-1])
            for p in outputs
        ]
        for i in range(0, len(inputs), 10):
            batch = inputs[i : i + 10]
            if self._bot_pm:
                try:
                    await TgClient.bot.send_media_group(
                        chat_id=self._listener.user_id,
                        media=batch,
                        disable_notification=True,
                    )
                except Exception as err:
                    LOGGER.error(f"Failed to send screenshots in BotPM: {err}")
            try:
                self._sent_msg = (
                    await self._sent_msg.reply_media_group(
                        media=batch,
                        disable_notification=True,
                    )
                )[-1]
            except Exception as err:
                LOGGER.error(f"Failed to send screenshots: {err}")

    async def _send_media_group(self, subkey, key, msgs):
        for index, msg in enumerate(msgs):
            if self._listener.hybrid_leech or not self._user_session:
                msgs[index] = await self._listener.client.get_messages(
                    chat_id=msg[0], message_ids=msg[1]
                )
            else:
                msgs[index] = await TgClient.user.get_messages(
                    chat_id=msg[0], message_ids=msg[1]
                )
        msgs = [m for m in msgs if m]
        if not msgs or not msgs[0].reply_to_message:
            del self._media_dict[key][subkey]
            return
        msgs_list = await msgs[0].reply_to_message.reply_media_group(
            media=self._get_input_media(subkey, key),
            disable_notification=True,
        )
        for msg in msgs:
            if msg.link in self._msgs_dict:
                del self._msgs_dict[msg.link]
            await delete_message(msg)
        del self._media_dict[key][subkey]
        if self._files_links and (
            self._listener.is_super_chat or self._listener.up_dest
        ):
            for m in msgs_list:
                self._msgs_dict[m.link] = m.caption
        self._sent_msg = msgs_list[-1]
        if self._base_msg:
            await delete_message(self._base_msg)
            self._base_msg = None

    async def _copy_media(self):
        try:
            if self._bot_pm:
                await TgClient.bot.copy_message(
                    chat_id=self._listener.user_id,
                    from_chat_id=self._sent_msg.chat.id,
                    message_id=self._sent_msg.id,
                    reply_to_message_id=getattr(self._listener.pm_msg, "id", None),
                )
        except Exception as err:
            if not self._listener.is_cancelled:
                LOGGER.error(f"Failed To Send in BotPM:\n{str(err)}")

    async def upload(self):
        await self._user_settings()
        res = await self._msg_to_reply()
        if not res:
            return
        walk_result = await sync_to_async(lambda: list(walk(self._path)))
        for dirpath, _, files in natsorted(walk_result):
            if dirpath.strip().endswith("/yt-dlp-thumb"):
                continue
            if dirpath.strip().endswith("_mltbss"):
                await self._send_screenshots(dirpath, files)
                await rmtree(dirpath, ignore_errors=True)
                continue
            for file_ in natsorted(files):
                self._error = ""
                self._up_path = f_path = ospath.join(dirpath, file_)
                if not await aiopath.exists(self._up_path):
                    if intervals["stopAll"]:
                        return
                    LOGGER.error(f"{self._up_path} not exists! Continue uploading!")
                    continue
                try:
                    f_size = await aiopath.getsize(self._up_path)
                    self._total_files += 1
                    if f_size == 0:
                        LOGGER.error(
                            f"{self._up_path} size is zero, telegram don't upload zero size files"
                        )
                        self._corrupted += 1
                        continue
                    if self._listener.is_cancelled:
                        return
                    cap_mono = await self._prepare_file(file_, dirpath)
                    if self._last_msg_in_group:
                        group_lists = [
                            x for v in self._media_dict.values() for x in v.keys()
                        ]
                        match = re_match(r".+(?=\.0*\d+$)|.+(?=\.part\d+\..+$)", f_path)
                        if not match or match and match.group(0) not in group_lists:
                            for key, value in list(self._media_dict.items()):
                                for subkey, msgs in list(value.items()):
                                    if len(msgs) > 1:
                                        await self._send_media_group(subkey, key, msgs)
                    if self._listener.hybrid_leech and self._listener.user_transmission:
                        self._user_session = f_size > 2097152000
                        if self._user_session:
                            self._sent_msg = await TgClient.user.get_messages(
                                chat_id=self._sent_msg.chat.id,
                                message_ids=self._sent_msg.id,
                            )
                        else:
                            self._sent_msg = await self._listener.client.get_messages(
                                chat_id=self._sent_msg.chat.id,
                                message_ids=self._sent_msg.id,
                            )
                    self._last_msg_in_group = False
                    self._last_uploaded = 0
                    await self._upload_file(cap_mono, file_, f_path)
                    if self._listener.is_cancelled:
                        return
                    if self._sent_msg and self._listener.clone_dump_chats:
                        for ch, ch_data in list(
                            self._listener.clone_dump_chats.items()
                        ):
                            try:
                                res = await TgClient.bot.copy_message(
                                    chat_id=ch,
                                    from_chat_id=self._sent_msg.chat.id,
                                    message_id=self._sent_msg.id,
                                    message_thread_id=ch_data.get("thread_id"),
                                    disable_notification=True,
                                    reply_to_message_id=ch_data.get("last_sent_msg"),
                                )
                                self._listener.clone_dump_chats[ch][
                                    "last_sent_msg"
                                ] = res.id
                            except Exception as e:
                                LOGGER.error(
                                    f"Can't forward message to clone dump chat: {ch}. Error: {e}"
                                )
                    if self._sent_msg:
                        await self._copy_media()
                        if self._listener.leech_dest:
                            try:
                                leech_dest = self._listener.leech_dest
                                if not isinstance(leech_dest, int):
                                    if "|" in str(leech_dest):
                                        leech_dest, _ = str(leech_dest).split("|", 1)
                                    if str(leech_dest).lstrip("-").isdigit():
                                        leech_dest = int(leech_dest)
                                await TgClient.bot.copy_message(
                                    chat_id=leech_dest,
                                    from_chat_id=self._sent_msg.chat.id,
                                    message_id=self._sent_msg.id,
                                )
                            except Exception as e:
                                if not self._listener.is_cancelled:
                                    LOGGER.error(
                                        f"Failed to forward to {self._listener.leech_dest}: {e}"
                                    )
                                    await send_message_to_chat(
                                        self._listener.user_id,
                                        f"Failed to forward to {escape(str(self._listener.leech_dest))}\n{escape(str(e))}",
                                    )
                    if self._listener.is_cancelled:
                        return
                    if (
                        self._sent_msg
                        and self._files_links
                        and (self._listener.is_super_chat or self._listener.up_dest)
                        and not self._is_private
                    ):
                        self._msgs_dict[self._sent_msg.link] = file_
                    await sleep(1)
                except Exception as err:
                    LOGGER.error(f"{err}. Path: {self._up_path}")
                    self._error = str(err)
                    self._corrupted += 1
                    if self._listener.is_cancelled:
                        return
                if not self._listener.is_cancelled and await aiopath.exists(
                    self._up_path
                ):
                    await remove(self._up_path)
        for key, value in list(self._media_dict.items()):
            for subkey, msgs in list(value.items()):
                if len(msgs) > 1:
                    try:
                        await self._send_media_group(subkey, key, msgs)
                    except Exception as e:
                        LOGGER.info(
                            f"While sending media group at the end of task. Error: {e}"
                        )
        if self._base_msg:
            await delete_message(self._base_msg)
            self._base_msg = None
        if self._listener.is_cancelled:
            return
        if self._total_files == 0:
            await self._listener.on_upload_error(
                "No files to upload. In case you have filled EXCLUDED/INCLUDED EXTENSIONS, then check if all files have those extensions or not."
            )
            return
        if self._total_files <= self._corrupted:
            await self._listener.on_upload_error(
                f"Files Corrupted or unable to upload. {self._error or 'Check logs!'}"
            )
            return
        LOGGER.info(f"Leech Completed: {self._listener.name}")
        await self._listener.on_upload_complete(
            None, self._msgs_dict, self._total_files, self._corrupted
        )
        return

    async def _flood_sleep(self, seconds):
        end = time() + seconds
        while not self._listener.is_cancelled and (remaining := end - time()) > 0:
            await sleep(min(1, remaining))

    @staticmethod
    def _image_size(path):
        with Image.open(path) as img:
            return img.size

    async def _upload_file(self, cap_mono, file, o_path, force_document=False):
        attempts = 0
        flood_attempts = 0
        while True:
            self._last_uploaded = 0
            if (
                self._thumb is not None
                and not await aiopath.exists(self._thumb)
                and self._thumb != "none"
            ):
                self._thumb = None
            thumb = self._thumb
            generated_thumb = False
            key = ""
            try:
                is_video, is_audio, is_image = await get_document_type(self._up_path)

                if not is_image and thumb is None:
                    file_name = ospath.splitext(file)[0]
                    thumb_path = f"{self._path}/yt-dlp-thumb/{file_name}.jpg"
                    if await aiopath.isfile(thumb_path):
                        thumb = thumb_path
                    elif await aiopath.isfile(thumb_path.replace("/yt-dlp-thumb", "")):
                        thumb = thumb_path.replace("/yt-dlp-thumb", "")
                    elif is_audio and not is_video:
                        thumb = await get_audio_thumbnail(self._up_path)
                        generated_thumb = thumb is not None

                if (
                    self._listener.as_doc
                    or force_document
                    or (not is_video and not is_audio and not is_image)
                ):
                    key = "documents"
                    if is_video and thumb is None:
                        thumb = await get_video_thumbnail(self._up_path, None)
                        generated_thumb = thumb is not None

                    if self._listener.is_cancelled:
                        return
                    if thumb == "none":
                        thumb = None
                    self._sent_msg = await self._sent_msg.reply_document(
                        document=self._up_path,
                        thumb=thumb,
                        caption=cap_mono,
                        force_document=True,
                        disable_notification=True,
                        progress=self._upload_progress,
                    )
                elif is_video:
                    key = "videos"
                    duration = (await get_media_info(self._up_path))[0]
                    if thumb is None and self._listener.thumbnail_layout:
                        thumb = await get_multiple_frames_thumbnail(
                            self._up_path,
                            self._listener.thumbnail_layout,
                            self._listener.screen_shots,
                        )
                        generated_thumb = thumb is not None
                    if thumb is None:
                        thumb = await get_video_thumbnail(self._up_path, duration)
                        generated_thumb = thumb is not None
                    if thumb is not None and thumb != "none":
                        width, height = await sync_to_async(self._image_size, thumb)
                    else:
                        width = 480
                        height = 320
                    if self._listener.is_cancelled:
                        return
                    if thumb == "none":
                        thumb = None
                    self._sent_msg = await self._sent_msg.reply_video(
                        video=self._up_path,
                        caption=cap_mono,
                        duration=duration,
                        width=width,
                        height=height,
                        thumb=thumb,
                        supports_streaming=True,
                        disable_notification=True,
                        progress=self._upload_progress,
                    )
                elif is_audio:
                    key = "audios"
                    duration, artist, title = await get_media_info(self._up_path)
                    if self._listener.is_cancelled:
                        return
                    if thumb == "none":
                        thumb = None
                    self._sent_msg = await self._sent_msg.reply_audio(
                        audio=self._up_path,
                        caption=cap_mono,
                        duration=duration,
                        performer=artist,
                        title=title,
                        thumb=thumb,
                        disable_notification=True,
                        progress=self._upload_progress,
                    )
                else:
                    key = "photos"
                    if self._listener.is_cancelled:
                        return
                    self._sent_msg = await self._sent_msg.reply_photo(
                        photo=self._up_path,
                        caption=cap_mono,
                        disable_notification=True,
                        progress=self._upload_progress,
                    )

                if (
                    not self._listener.is_cancelled
                    and self._media_group
                    and (self._sent_msg.video or self._sent_msg.document)
                ):
                    key = "documents" if self._sent_msg.document else "videos"
                    if match := re_match(r".+(?=\.0*\d+$)|.+(?=\.part\d+\..+$)", o_path):
                        pname = match.group(0)
                        if pname in self._media_dict[key].keys():
                            self._media_dict[key][pname].append(
                                [self._sent_msg.chat.id, self._sent_msg.id]
                            )
                        else:
                            self._media_dict[key][pname] = [
                                [self._sent_msg.chat.id, self._sent_msg.id]
                            ]
                        msgs = self._media_dict[key][pname]
                        if len(msgs) == 10:
                            await self._send_media_group(pname, key, msgs)
                        else:
                            self._last_msg_in_group = True
                if self._base_msg and not self._last_msg_in_group:
                    await delete_message(self._base_msg)
                    self._base_msg = None
                return
            except (FloodWait, FloodPremiumWait) as f:
                LOGGER.warning(str(f))
                flood_attempts += 1
                if flood_attempts > 5:
                    raise f
                await self._flood_sleep(f.value * 1.3)
                if self._listener.is_cancelled:
                    return
                continue
            except Exception as err:
                if self._listener.is_cancelled:
                    return
                err_type = "RPCError: " if isinstance(err, RPCError) else ""
                LOGGER.error(f"{err_type}{err}. Path: {self._up_path}")
                if isinstance(err, BadRequest) and key != "documents" and not force_document:
                    LOGGER.error(f"Retrying As Document. Path: {self._up_path}")
                    force_document = True
                    continue
                attempts += 1
                if attempts >= 3:
                    raise err
                await sleep(min(8, 2 ** attempts))
            finally:
                if (
                    generated_thumb
                    and thumb is not None
                    and await aiopath.exists(thumb)
                ):
                    await remove(thumb)

    @property
    def speed(self):
        try:
            return self._processed_bytes / (time() - self._start_time)
        except (ZeroDivisionError, TypeError):
            return 0

    @property
    def processed_bytes(self):
        return self._processed_bytes

    async def cancel_task(self):
        self._listener.is_cancelled = True
        LOGGER.info(f"Cancelling Upload: {self._listener.name}")
        await self._listener.on_upload_error("your upload has been stopped!")
