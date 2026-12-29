from html import escape
from time import time
from re import search as research
from asyncio import gather
from aiofiles.os import path as aiopath
from psutil import (
    disk_usage,
    cpu_percent,
    swap_memory,
    cpu_count,
    virtual_memory,
    net_io_counters,
    boot_time,
)

from .. import bot_start_time
from ..helper.ext_utils.status_utils import get_readable_file_size, get_readable_time
from ..helper.ext_utils.bot_utils import cmd_exec, new_task, sync_to_async
from ..core.config_manager import BinConfig
from ..helper.telegram_helper.message_utils import send_message

commands = {
    "aria2": ([BinConfig.ARIA2_NAME, "--version"], r"aria2 version ([\d.]+)"),
    "qBittorrent": ([BinConfig.QBIT_NAME, "--version"], r"qBittorrent v([\d.]+)"),
    "python": (["python3", "--version"], r"Python ([\d.]+)"),
    "rclone": ([BinConfig.RCLONE_NAME, "--version"], r"rclone v([\d.]+)"),
    "yt-dlp": (["yt-dlp", "--version"], r"([\d.]+)"),
    "ffmpeg": ([BinConfig.FFMPEG_NAME, "-version"], r"ffmpeg version ([\d.]+(-\w+)?).*"),
    "7z": ([BinConfig.SEVENZ_NAME, "i"], r"7-Zip ([\d.]+)"),
}
package_versions = {tool: "Loading..." for tool in commands}
package_versions["commit"] = "Loading..."


@new_task
async def bot_stats(_, message):
    total, used, free, disk = disk_usage("/")
    swap = swap_memory()
    memory = virtual_memory()
    per_cpu = await sync_to_async(cpu_percent, interval=1, percpu=True)
    avg_cpu = round(sum(per_cpu) / len(per_cpu), 1) if per_cpu else 0.0
    per_cpu_str = " | ".join([f"CPU{i+1}: {round(p)}%" for i, p in enumerate(per_cpu)])
    stats = f"""
<b>Commit Date:</b> {package_versions["commit"]}

<b>Bot Uptime:</b> {get_readable_time(time() - bot_start_time)}
<b>OS Uptime:</b> {get_readable_time(time() - boot_time())}

<b>Total Disk Space:</b> {get_readable_file_size(total)}
<b>Used:</b> {get_readable_file_size(used)} | <b>Free:</b> {get_readable_file_size(free)}

<b>Upload:</b> {get_readable_file_size(net_io_counters().bytes_sent)}
<b>Download:</b> {get_readable_file_size(net_io_counters().bytes_recv)}

<b>CPU:</b> {avg_cpu}%
<b>CPU Cores:</b>
{per_cpu_str}

<b>RAM:</b> {memory.percent}%
<b>DISK:</b> {disk}%

<b>Physical Cores:</b> {cpu_count(logical=False)}
<b>Total Cores:</b> {cpu_count()}
<b>SWAP:</b> {get_readable_file_size(swap.total)} | <b>Used:</b> {swap.percent}%

<b>Memory Total:</b> {get_readable_file_size(memory.total)}
<b>Memory Free:</b> {get_readable_file_size(memory.available)}
<b>Memory Used:</b> {get_readable_file_size(memory.used)}

<b>python:</b> {package_versions["python"]}
<b>aria2:</b> {package_versions["aria2"]}
<b>qBittorrent:</b> {package_versions["qBittorrent"]}
<b>rclone:</b> {package_versions["rclone"]}
<b>yt-dlp:</b> {package_versions["yt-dlp"]}
<b>ffmpeg:</b> {package_versions["ffmpeg"]}
<b>7z:</b> {package_versions["7z"]}
"""
    await send_message(message, stats)


async def get_version_async(command, regex):
    try:
        out, err, code = await cmd_exec(command)
        if code != 0:
            return f"Error: {escape(err)}"
        match = research(regex, out)
        return escape(match.group(1)) if match else "Version not found"
    except Exception as e:
        return f"Exception: {escape(str(e))}"


@new_task
async def get_packages_version():
    tasks = [get_version_async(command, regex) for command, regex in commands.values()]
    versions = await gather(*tasks)
    for tool, version in zip(commands.keys(), versions):
        package_versions[tool] = version
    if await aiopath.exists(".git"):
        last_commit = await cmd_exec(
            [
                "git",
                "log",
                "-1",
                "--date=short",
                "--pretty=format:%cd From %cr",
            ]
        )
        package_versions["commit"] = escape(last_commit[0]).replace(
            " From ", " <b>From</b> ", 1
        )
    else:
        package_versions["commit"] = "No UPSTREAM_REPO"
