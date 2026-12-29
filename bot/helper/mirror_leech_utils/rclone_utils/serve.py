from aiofiles import open as aiopen
from aiofiles.os import path as aiopath
from asyncio import create_subprocess_exec
from configparser import RawConfigParser
from io import StringIO

from ....core.config_manager import Config, BinConfig

RcloneServe = []


async def _stop_serve():
    if RcloneServe:
        proc = RcloneServe.pop(0)
        RcloneServe.clear()
        try:
            proc.kill()
            await proc.wait()
        except Exception:
            pass


async def rclone_serve_booter():
    if not Config.RCLONE_SERVE_URL or not await aiopath.exists("rclone.conf"):
        await _stop_serve()
        return
    config = RawConfigParser()
    async with aiopen("rclone.conf", "r") as f:
        contents = await f.read()
        config.read_string(contents)
    if not config.has_section("combine"):
        upstreams = " ".join(
            f'"{remote}={remote}:"' if any(c.isspace() for c in remote) else f"{remote}={remote}:"
            for remote in config.sections()
        )
        config.add_section("combine")
        config.set("combine", "type", "combine")
        config.set("combine", "upstreams", upstreams)
        buf = StringIO()
        config.write(buf, space_around_delimiters=False)
        async with aiopen("rclone.conf", "w") as f:
            await f.write(buf.getvalue())
    await _stop_serve()
    cmd = [
        BinConfig.RCLONE_NAME,
        "serve",
        "http",
        "--config",
        "rclone.conf",
        "--no-modtime",
        "combine:",
        "--addr",
        f":{Config.RCLONE_SERVE_PORT}",
        "--vfs-cache-mode",
        "full",
        "--vfs-cache-max-age",
        "1m0s",
        "--buffer-size",
        "64M",
        "-v",
        "--log-file",
        "rlog.txt",
    ]
    if (user := Config.RCLONE_SERVE_USER) and (pswd := Config.RCLONE_SERVE_PASS):
        cmd.extend(("--user", user, "--pass", pswd))
    rcs = await create_subprocess_exec(*cmd)
    RcloneServe.append(rcs)
