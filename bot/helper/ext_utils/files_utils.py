from aioshutil import rmtree as aiormtree, move
from asyncio import create_subprocess_exec, wait_for
from asyncio.subprocess import PIPE
from magic import Magic
from os import walk, path as ospath
from re import I, escape, fullmatch, search as re_search
from aiofiles import open as aiopen
from aiofiles.os import (
    remove,
    path as aiopath,
    listdir,
    rmdir,
    symlink,
    makedirs as aiomakedirs,
)

from ... import LOGGER, DOWNLOAD_DIR
from ...core.config_manager import BinConfig
from ...core.torrent_manager import TorrentManager
from .bot_utils import sync_to_async
from .exceptions import NotSupportedExtractionArchive

ARCH_EXT = [
    ".7z",
    ".apfs",
    ".apk",
    ".apm",
    ".appx",
    ".ar",
    ".arj",
    ".asc",
    ".avhdx",
    ".b64",
    ".bz2",
    ".bzip2",
    ".cab",
    ".cbz",
    ".chm",
    ".cpio",
    ".cramfs",
    ".crc32",
    ".crc64",
    ".deb",
    ".dll",
    ".dmg",
    ".doc",
    ".docx",
    ".elf",
    ".epub",
    ".esd",
    ".exe",
    ".fat",
    ".gpt",
    ".gz",
    ".gzip",
    ".hfs",
    ".ihex",
    ".img",
    ".iso",
    ".jar",
    ".lha",
    ".lzh",
    ".lzma",
    ".lzma2",
    ".lzma86",
    ".macho",
    ".mbr",
    ".md5",
    ".msi",
    ".mslz",
    ".msm",
    ".msp",
    ".nsis",
    ".ntfs",
    ".obj",
    ".ods",
    ".odt",
    ".pkg",
    ".pmd",
    ".ppt",
    ".pptx",
    ".qcow",
    ".qcow2",
    ".qcow2c",
    ".rar",
    ".rpm",
    ".sha1",
    ".sha224",
    ".sha256",
    ".sha384",
    ".sha512",
    ".simg",
    ".squashfs",
    ".swf",
    ".swfc",
    ".swm",
    ".sys",
    ".tar",
    ".tar.bz2",
    ".tar.gz",
    ".tar.xz",
    ".taz",
    ".tbz",
    ".tbz2",
    ".tgz",
    ".tpz",
    ".txz",
    ".tzst",
    ".udeb",
    ".udf",
    ".vdi",
    ".vhd",
    ".vhdx",
    ".vmdk",
    ".wim",
    ".xar",
    ".xip",
    ".xls",
    ".xlsx",
    ".xpi",
    ".xz",
    ".z",
    ".zip",
    ".zipx",
    ".zst",
    ".zstd",
]


FIRST_SPLIT_REGEX = (
    r"\.part0*1\.rar$|\.7z\.0*1$|\.zip\.0*1$|^(?!.*\.part\d+\.rar$).*\.rar$"
)

SPLIT_REGEX = r"\.r\d+$|\.7z\.\d+$|\.z\d+$|\.zip\.\d+$|\.part\d+\.rar$"


def sanitize_folder_name(raw):
    raw = str(raw or "").strip()
    if not raw:
        return ""
    if "\\" in raw or "\x00" in raw or raw.startswith("/"):
        return None
    parts = [p for p in raw.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        return None
    return "/" + "/".join(parts)


def sanitize_path_segment(name, fallback="file"):
    cleaned = str(name or "").replace("\\", "/").replace("\x00", "")
    cleaned = ospath.basename(cleaned).strip()
    if not cleaned or cleaned in (".", ".."):
        return fallback
    return cleaned


def sanitize_relative_dir(rel_path):
    parts = []
    for part in str(rel_path or "").replace("\\", "/").replace("\x00", "").split("/"):
        part = part.strip()
        if not part or part in (".", ".."):
            continue
        parts.append(part)
    return "/".join(parts)


def is_valid_rclone_select_name(name):
    return bool(fullmatch(r"rclone_select_\d+(?:\.\d+)?\.txt", str(name or "")))


def is_first_archive_split(file):
    return bool(re_search(FIRST_SPLIT_REGEX, file.lower(), I))


def is_archive(file):
    return file.strip().lower().endswith(tuple(ARCH_EXT))


def is_archive_split(file):
    return bool(re_search(SPLIT_REGEX, file.lower(), I))


async def clean_target(opath):
    if await aiopath.exists(opath):
        LOGGER.info(f"Cleaning Target: {opath}")
        try:
            if await aiopath.isdir(opath):
                await aiormtree(opath, ignore_errors=True)
            else:
                await remove(opath)
        except Exception as e:
            LOGGER.error(str(e))


async def clean_download(opath):
    if await aiopath.exists(opath):
        LOGGER.info(f"Cleaning Download: {opath}")
        try:
            await aiormtree(opath, ignore_errors=True)
        except Exception as e:
            LOGGER.error(str(e))


async def clean_all():
    await TorrentManager.remove_all()
    LOGGER.info("Cleaning Download Directory")
    await (await create_subprocess_exec("rm", "-rf", DOWNLOAD_DIR)).wait()
    await aiomakedirs(DOWNLOAD_DIR, exist_ok=True)


async def clean_unwanted(opath):
    LOGGER.info(f"Cleaning unwanted files/folders: {opath}")
    walk_data = await sync_to_async(lambda: list(walk(opath, topdown=False)))
    for dirpath, _, files in walk_data:
        for filee in files:
            f_path = ospath.join(dirpath, filee)
            if filee.strip().endswith(".parts") and filee.startswith("."):
                await remove(f_path)
        if dirpath.strip().endswith(".unwanted"):
            await aiormtree(dirpath, ignore_errors=True)
    walk_data = await sync_to_async(lambda: list(walk(opath, topdown=False)))
    for dirpath, _, _files in walk_data:
        if not await listdir(dirpath):
            await rmdir(dirpath)


async def get_path_size(opath):
    total_size = 0
    if await aiopath.isfile(opath):
        if await aiopath.islink(opath):
            opath = await sync_to_async(ospath.realpath, opath)
        return await aiopath.getsize(opath)
    walk_data = await sync_to_async(lambda: list(walk(opath)))
    for root, _, files in walk_data:
        for f in files:
            abs_path = ospath.join(root, f)
            if await aiopath.islink(abs_path):
                abs_path = await sync_to_async(ospath.realpath, abs_path)
            if await aiopath.exists(abs_path):
                total_size += await aiopath.getsize(abs_path)
    return total_size


async def count_files_and_folders(opath):
    total_files = 0
    total_folders = 0
    walk_data = await sync_to_async(lambda: list(walk(opath)))
    for _, dirs, files in walk_data:
        total_files += len(files)
        total_folders += len(dirs)
    return total_folders, total_files


def get_base_name(orig_path):
    stripped = orig_path.strip()
    lowered = stripped.lower()
    extension = next(
        (ext for ext in sorted(ARCH_EXT, key=len, reverse=True) if lowered.endswith(ext)),
        "",
    )
    if extension != "":
        return stripped[: -len(extension)]
    else:
        raise NotSupportedExtractionArchive("File format not supported for extraction")


async def create_recursive_symlink(source, destination):
    if await aiopath.isdir(source):
        await aiomakedirs(destination, exist_ok=True)
        for item in await listdir(source):
            item_source = ospath.join(source, item)
            item_dest = ospath.join(destination, item)
            await create_recursive_symlink(item_source, item_dest)
    elif await aiopath.isfile(source):
        try:
            await symlink(source, destination)
        except FileExistsError:
            LOGGER.error(f"Shortcut already exists: {destination}")
        except Exception as e:
            LOGGER.error(f"Error creating shortcut for {source}: {e}")


def get_mime_type(file_path):
    if ospath.islink(file_path):
        file_path = ospath.realpath(file_path)
    mime = Magic(mime=True)
    mime_type = mime.from_file(file_path)
    mime_type = mime_type or "text/plain"
    return mime_type


async def remove_excluded_files(fpath, ee):
    lowered_ee = tuple(ext.lower() for ext in ee)
    walk_data = await sync_to_async(lambda: list(walk(fpath)))
    for root, _, files in walk_data:
        if root.strip().endswith("/yt-dlp-thumb"):
            continue
        for f in files:
            if f.strip().lower().endswith(lowered_ee):
                await remove(ospath.join(root, f))


async def remove_non_included_files(fpath, ie):
    lowered_ie = tuple(ext.lower() for ext in ie)
    walk_data = await sync_to_async(lambda: list(walk(fpath)))
    for root, _, files in walk_data:
        if root.strip().endswith("/yt-dlp-thumb"):
            continue
        for f in files:
            if f.strip().lower().endswith(lowered_ie):
                continue
            await remove(ospath.join(root, f))


async def move_and_merge(source, destination, mid):
    if not await aiopath.exists(destination):
        await aiomakedirs(destination, exist_ok=True)
    for item in await listdir(source):
        src_path = f"{source}/{item}"
        dest_path = f"{destination}/{item}"
        if await aiopath.isdir(src_path):
            if await aiopath.exists(dest_path):
                await move_and_merge(src_path, dest_path, mid)
            else:
                await move(src_path, dest_path)
        else:
            if item.lower().endswith((".aria2", ".!qb")):
                continue
            if await aiopath.exists(dest_path):
                dest_path = f"{destination}/{mid}-{item}"
            await move(src_path, dest_path)


async def join_files(opath):
    files = await listdir(opath)
    joined_groups = []
    exists = False
    for file_ in files:
        if re_search(r".+\.0+2$", file_) and await sync_to_async(
            get_mime_type, f"{opath}/{file_}"
        ) not in ["application/x-7z-compressed", "application/zip"]:
            exists = True
            final_name = file_.rsplit(".", 1)[0]
            part_pattern = rf"{escape(final_name)}\.(\d+)"
            parts = []
            for candidate in files:
                if match := fullmatch(part_pattern, candidate):
                    parts.append((int(match.group(1)), candidate))
            parts.sort(key=lambda item: item[0])
            if not parts:
                continue
            fpath = ospath.join(opath, final_name)
            try:
                async with aiopen(fpath, "wb") as out_fh:
                    for _, part_name in parts:
                        part_path = ospath.join(opath, part_name)
                        async with aiopen(part_path, "rb") as in_fh:
                            while chunk := await in_fh.read(1024 * 1024):
                                await out_fh.write(chunk)
            except Exception as e:
                LOGGER.error(f"Failed to join {final_name}: {e}")
                if await aiopath.isfile(fpath):
                    await remove(fpath)
            else:
                joined_groups.append([part_name for _, part_name in parts])
    if not exists:
        LOGGER.warning("No files to join!")
    elif joined_groups:
        LOGGER.info("Join Completed!")
        for part_names in joined_groups:
            for part_name in part_names:
                part_path = ospath.join(opath, part_name)
                if await aiopath.isfile(part_path):
                    await remove(part_path)


async def split_file(f_path, split_size, listener):
    out_path = f"{f_path}."
    if listener.is_cancelled:
        return False
    listener.subproc = await create_subprocess_exec(
        "split",
        "--numeric-suffixes=1",
        "--suffix-length=3",
        f"--bytes={split_size}",
        f_path,
        out_path,
        stderr=PIPE,
    )
    _, stderr = await listener.subproc.communicate()
    code = listener.subproc.returncode
    if listener.is_cancelled:
        return False
    if code == -9:
        listener.is_cancelled = True
        return False
    elif code != 0:
        try:
            stderr = stderr.decode().strip()
        except (UnicodeDecodeError, AttributeError):
            stderr = "Unable to decode the error!"
        LOGGER.error(f"{stderr}. Split Document: {f_path}")
    return True


class SevenZ:
    def __init__(self, listener):
        self._listener = listener
        self._processed_bytes = 0
        self._percentage = "0%"

    @property
    def processed_bytes(self):
        return self._processed_bytes

    @property
    def progress(self):
        return self._percentage

    async def _sevenz_progress(self):
        pattern = (
            r"(\d+)\s+bytes|Total Physical Size\s*=\s*(\d+)|Physical Size\s*=\s*(\d+)"
        )
        while not (
            self._listener.subproc.returncode is not None
            or self._listener.is_cancelled
            or self._listener.subproc.stdout.at_eof()
        ):
            try:
                line = await wait_for(self._listener.subproc.stdout.readline(), 2)
            except Exception:
                break
            line = line.decode().strip()
            if "%" in line:
                perc = line.split("%", 1)[0]
                if perc.isdigit():
                    self._percentage = f"{perc}%"
                    self._processed_bytes = (int(perc) / 100) * self._listener.subsize
                else:
                    self._percentage = "0%"
                continue
            if match := re_search(pattern, line):
                self._listener.subsize = int(match[1] or match[2] or match[3])
        s = b""
        while not (
            self._listener.is_cancelled
            or self._listener.subproc.returncode is not None
            or self._listener.subproc.stdout.at_eof()
        ):
            try:
                char = await wait_for(self._listener.subproc.stdout.read(1), 60)
            except Exception:
                break
            if not char:
                break
            s += char
            if char == b"%":
                try:
                    self._percentage = s.decode().rsplit(" ", 1)[-1].strip()
                    self._processed_bytes = (
                        int(self._percentage.strip("%")) / 100
                    ) * self._listener.subsize
                except (UnicodeDecodeError, ValueError, TypeError):
                    self._processed_bytes = 0
                    self._percentage = "0%"
                s = b""

        self._processed_bytes = 0
        self._percentage = "0%"

    async def extract(self, f_path, t_path, pswd):
        cmd = [
            BinConfig.SEVENZ_NAME,
            "x",
            f"-p{pswd}",
            f_path,
            f"-o{t_path}",
            "-aot",
            "-xr!@PaxHeader",
            "-bsp1",
            "-bse1",
            "-bb3",
        ]
        if not pswd:
            del cmd[2]
        if self._listener.is_cancelled:
            return False
        self._listener.subproc = await create_subprocess_exec(
            *cmd,
            stdout=PIPE,
            stderr=PIPE,
        )
        await self._sevenz_progress()
        _, stderr = await self._listener.subproc.communicate()
        code = self._listener.subproc.returncode
        if self._listener.is_cancelled:
            return False
        if code == -9:
            self._listener.is_cancelled = True
            return False
        elif code != 0:
            try:
                stderr = stderr.decode().strip()
            except (UnicodeDecodeError, AttributeError):
                stderr = "Unable to decode the error!"
            LOGGER.error(f"{stderr}. Unable to extract archive!. Path: {f_path}")
        return code

    async def zip(self, dl_path, up_path, pswd):
        size = await get_path_size(dl_path)
        if self._listener.equal_splits and size > 0 and self._listener.split_size > 0:
            parts = -(-size // self._listener.split_size)
            split_size = (size // parts) + (size % parts)
        else:
            split_size = self._listener.split_size
        cmd = [
            BinConfig.SEVENZ_NAME,
            f"-v{split_size}b",
            "a",
            "-mx=0",
            f"-p{pswd}",
            up_path,
            dl_path,
            "-bsp1",
            "-bse1",
            "-bb3",
        ]
        if self._listener.is_leech and int(size) > self._listener.split_size:
            if not pswd:
                del cmd[4]
            LOGGER.info(f"Zip: orig_path: {dl_path}, zip_path: {up_path}.0*")
        else:
            del cmd[1]
            if not pswd:
                del cmd[3]
            LOGGER.info(f"Zip: orig_path: {dl_path}, zip_path: {up_path}")
        if self._listener.is_cancelled:
            return False
        self._listener.subproc = await create_subprocess_exec(
            *cmd, stdout=PIPE, stderr=PIPE
        )
        await self._sevenz_progress()
        _, stderr = await self._listener.subproc.communicate()
        code = self._listener.subproc.returncode
        if self._listener.is_cancelled:
            return False
        if code == -9:
            self._listener.is_cancelled = True
            return False
        elif code == 0:
            await clean_target(dl_path)
            return up_path
        else:
            if await aiopath.exists(up_path):
                await remove(up_path)
            try:
                stderr = stderr.decode().strip()
            except (UnicodeDecodeError, AttributeError):
                stderr = "Unable to decode the error!"
            LOGGER.error(f"{stderr}. Unable to zip this path: {dl_path}")
            return dl_path
