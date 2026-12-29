from aiofiles.os import remove, path as aiopath
from aiofiles import open as aiopen
from asyncio import sleep, TimeoutError
from aioqbt.api import AddFormBuilder
from aioqbt.exc import AQError
from aiohttp.client_exceptions import ClientError

from time import time
from .... import (
    task_dict,
    task_dict_lock,
    intervals,
    LOGGER,
    qb_listener_lock,
    qb_torrents,
)
from ....core.config_manager import Config
from ....core.torrent_manager import TorrentManager
from ...ext_utils.bot_utils import bt_selection_buttons
from ...ext_utils.links_utils import is_gdrive_id, is_rclone_path
from ...ext_utils.task_manager import check_running_tasks
from ...listeners.qbit_batch import add_qb_batch
from ...listeners.qbit_listener import on_download_start
from ...mirror_leech_utils.status_utils.qbit_status import QbittorrentStatus
from ...telegram_helper.message_utils import (
    send_message,
    delete_message,
    send_status_message,
)

"""
Only v1 torrents
#from hashlib import sha1
#from base64 import b16encode, b32decode
#from bencoding import bencode, bdecode
#from re import search as re_search
def _get_hash_magnet(mgt: str):
    hash_ = re_search(r'(?<=xt=urn:btih:)[a-zA-Z0-9]+', mgt).group(0)
    if len(hash_) == 32:
        hash_ = b16encode(b32decode(hash_.upper())).decode()
    return hash_

def _get_hash_file(fpath):
    with open(fpath, "rb") as f:
        decodedDict = bdecode(f.read())
        return sha1(bencode(decodedDict[b'info'])).hexdigest()
"""


async def add_qb_torrent(listener, path, ratio, seed_time):
    if listener.files_per_batch > 0:
        if (
            listener.is_leech
            or is_gdrive_id(listener.up_dest)
            or is_rclone_path(listener.up_dest)
        ):
            listener.enable_batch_mode()
            await add_qb_batch(listener, path, ratio, seed_time)
            return
        LOGGER.warning(
            "Batching supports leech, Google Drive and rclone only. "
            "Downloading the whole torrent instead."
        )
    local_torrent = bool(getattr(listener, "is_local_torrent", False)) and await aiopath.exists(listener.link)
    ext_hash = None
    try:
        form = AddFormBuilder.with_client(TorrentManager.qbittorrent)
        if local_torrent:
            async with aiopen(listener.link, "rb") as f:
                data = await f.read()
                form = form.include_file(data)
        else:
            form = form.include_url(listener.link)
        form = form.savepath(path).tags([f"{listener.mid}"])
        add_to_queue, event = await check_running_tasks(listener)
        if add_to_queue:
            form = form.stopped(add_to_queue)
        if ratio:
            form = form.ratio_limit(ratio)
        if seed_time:
            form = form.seeding_time_limit(int(seed_time))
        try:
            await TorrentManager.qbittorrent.torrents.add(form.build())
        except (ClientError, TimeoutError, Exception, AQError) as e:
            LOGGER.error(
                f"{e}. {listener.mid}. Already added torrent or unsupported link/file type!"
            )
            await listener.on_download_error(
                f"{e}. {listener.mid}. Already added torrent or unsupported link/file type!"
            )
            return
        tor_info = await TorrentManager.qbittorrent.torrents.info(tag=f"{listener.mid}")
        if len(tor_info) == 0:
            started = time()
            while True:
                if listener.is_cancelled or intervals["stopAll"]:
                    return
                if time() - started >= 60:
                    await listener.on_download_error(
                        "qBittorrent did not add the torrent!"
                    )
                    return
                if add_to_queue and event.is_set():
                    add_to_queue = False
                tor_info = await TorrentManager.qbittorrent.torrents.info(
                    tag=f"{listener.mid}"
                )
                if len(tor_info) > 0:
                    break
                await sleep(1)
        tor_info = tor_info[0]
        listener.name = tor_info.name
        ext_hash = tor_info.hash

        async with task_dict_lock:
            task_dict[listener.mid] = QbittorrentStatus(listener, queued=add_to_queue)
        await on_download_start(f"{listener.mid}")

        if add_to_queue:
            LOGGER.info(f"Added to Queue/Download: {tor_info.name} - Hash: {ext_hash}")
        else:
            LOGGER.info(f"QbitDownload started: {tor_info.name} - Hash: {ext_hash}")

        await listener.on_download_start()

        if Config.BASE_URL and listener.select and not add_to_queue:
            if listener.link.startswith("magnet:"):
                metamsg = "Downloading Metadata, wait then you can select files. Use torrent file to avoid this wait."
                meta = await send_message(listener.message, metamsg)
                meta_started = time()
                while True:
                    if listener.is_cancelled or intervals["stopAll"]:
                        await delete_message(meta)
                        return
                    if time() - meta_started >= 300:
                        await delete_message(meta)
                        await listener.on_download_error("Metadata download timed out!")
                        return
                    tor_info = await TorrentManager.qbittorrent.torrents.info(
                        tag=f"{listener.mid}"
                    )
                    if len(tor_info) == 0:
                        await delete_message(meta)
                        return
                    try:
                        tor_info = tor_info[0]
                        if tor_info.state in ("error", "missingFiles"):
                            await delete_message(meta)
                            await listener.on_download_error("qBittorrent metadata error!")
                            return
                        if tor_info.state not in [
                            "metaDL",
                            "checkingResumeData",
                            "stoppedDL",
                        ]:
                            await delete_message(meta)
                            break
                    except Exception:
                        await delete_message(meta)
                        return
                    await sleep(1)

            ext_hash = tor_info.hash
            await TorrentManager.qbittorrent.torrents.stop([ext_hash])
            SBUTTONS = bt_selection_buttons(ext_hash)
            msg = "Your download paused. Choose files then press Done Selecting button to start downloading."
            await send_message(listener.message, msg, SBUTTONS)
        elif listener.multi <= 1 and not listener.is_rss:
            await send_status_message(listener.message)

        if event is not None:
            if not event.is_set():
                await event.wait()
                if listener.is_cancelled:
                    return
                async with task_dict_lock:
                    task = task_dict.get(listener.mid)
                    if task is None:
                        return
                    task.queued = False
                LOGGER.info(
                    f"Start Queued Download from Qbittorrent: {tor_info.name} - Hash: {ext_hash}"
                )
            async with qb_listener_lock:
                if f"{listener.mid}" in qb_torrents:
                    qb_torrents[f"{listener.mid}"]["start_time"] = time()
                    qb_torrents[f"{listener.mid}"]["stalled_time"] = time()
            if Config.BASE_URL and listener.select:
                SBUTTONS = bt_selection_buttons(ext_hash)
                msg = "Your download paused. Choose files then press Done Selecting button to start downloading."
                await send_message(listener.message, msg, SBUTTONS)
            else:
                await TorrentManager.qbittorrent.torrents.start([ext_hash])
    except (ClientError, TimeoutError, Exception, AQError) as e:
        if ext_hash:
            try:
                await TorrentManager.qbittorrent.torrents.delete([ext_hash], True)
            except Exception:
                pass
        async with qb_listener_lock:
            qb_torrents.pop(f"{listener.mid}", None)
        if not listener.is_cancelled:
            await listener.on_download_error(f"{e}")
    finally:
        if local_torrent and await aiopath.exists(listener.link):
            await remove(listener.link)
