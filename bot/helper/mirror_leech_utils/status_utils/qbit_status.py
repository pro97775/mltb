from asyncio import sleep, gather

from .... import LOGGER, qb_torrents, qb_listener_lock
from ....core.torrent_manager import TorrentManager
from ...ext_utils.status_utils import (
    MirrorStatus,
    get_readable_file_size,
    get_readable_time,
)


async def get_download(tag, old_info=None):
    try:
        res = (await TorrentManager.qbittorrent.torrents.info(tag=tag))[0]
        return res or old_info
    except Exception as e:
        LOGGER.error(f"{e}: Qbittorrent, while getting torrent info. Tag: {tag}")
        return old_info


class QbittorrentStatus:
    def __init__(self, listener, seeding=False, queued=False):
        self.queued = queued
        self.seeding = seeding
        self.listener = listener
        self._info = None
        self.tool = "qbittorrent"

    async def update(self):
        self._info = await get_download(f"{self.listener.mid}", self._info)

    def progress(self):
        if self.listener.batch_mode and self.listener.batch_selected_size:
            return f"{round(self.listener.batch_completed_size / self.listener.batch_selected_size * 100, 2)}%"
        if not self._info:
            return "0%"
        return f"{round(self._info.progress * 100, 2)}%"

    def processed_bytes(self):
        return get_readable_file_size(self._info.downloaded if self._info else 0)

    def speed(self):
        return f"{get_readable_file_size(self._info.dlspeed if self._info else 0)}/s"

    def name(self):
        if self._info and self._info.state in ["metaDL", "checkingResumeData"]:
            name = f"[METADATA]{self.listener.name}"
        else:
            name = self.listener.name
        if self.listener.batch_mode and self.listener.batch_total:
            return f"[{self.listener.batch_current}/{self.listener.batch_total}] {name}"
        return name

    def size(self):
        return get_readable_file_size(self._info.size if self._info else 0)

    def eta(self):
        if not self._info:
            return "-"
        return get_readable_time(self._info.eta.total_seconds())

    async def status(self):
        await self.update()
        if not self._info:
            return MirrorStatus.STATUS_QUEUEDL if self.queued else MirrorStatus.STATUS_DOWNLOAD
        state = self._info.state
        if state == "queuedDL" or self.queued:
            return MirrorStatus.STATUS_QUEUEDL
        elif state == "queuedUP":
            return MirrorStatus.STATUS_QUEUEUP
        elif state in ["stoppedDL", "stoppedUP"]:
            return MirrorStatus.STATUS_PAUSED
        elif state in ["checkingUP", "checkingDL"]:
            return MirrorStatus.STATUS_CHECK
        elif state in ["stalledUP", "uploading"] and self.seeding:
            return MirrorStatus.STATUS_SEED
        else:
            return MirrorStatus.STATUS_DOWNLOAD

    def seeders_num(self):
        return self._info.num_seeds if self._info else 0

    def leechers_num(self):
        return self._info.num_leechs if self._info else 0

    def uploaded_bytes(self):
        return get_readable_file_size(self._info.uploaded if self._info else 0)

    def seed_speed(self):
        return f"{get_readable_file_size(self._info.upspeed if self._info else 0)}/s"

    def ratio(self):
        return f"{round(self._info.ratio, 3)}" if self._info else "0"

    def seeding_time(self):
        return get_readable_time(int(self._info.seeding_time.total_seconds())) if self._info else "0s"

    def task(self):
        return self

    def gid(self):
        return self.hash()[:12]

    def hash(self):
        return self._info.hash if self._info else ""

    async def cancel_task(self):
        self.listener.is_cancelled = True
        await self.update()
        if not self._info:
            await self.listener.on_download_error("Stopped by user!")
            return
        await TorrentManager.qbittorrent.torrents.stop([self._info.hash])
        if not self.seeding:
            if self.queued:
                LOGGER.info(f"Cancelling QueueDL: {self.name()}")
                msg = "task have been removed from queue/download"
            else:
                LOGGER.info(f"Cancelling Download: {self._info.name}")
                msg = "Stopped by user!"
            await sleep(0.3)
            coros = [
                self.listener.on_download_error(msg),
                TorrentManager.qbittorrent.torrents.delete([self._info.hash], True),
            ]
            tag = self._info.tags[0] if self._info.tags else None
            if tag:
                coros.append(
                    TorrentManager.qbittorrent.torrents.delete_tags(tags=[tag])
                )
            await gather(*coros)
            if tag:
                async with qb_listener_lock:
                    if tag in qb_torrents:
                        del qb_torrents[tag]
