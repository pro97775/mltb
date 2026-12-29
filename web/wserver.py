from uvloop import install

install()
from contextlib import asynccontextmanager
from pathlib import PurePosixPath
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from logging import getLogger, FileHandler, StreamHandler, INFO, basicConfig, WARNING
from asyncio import sleep
from aioaria2 import Aria2HttpClient
from aioqbt.client import create_client
from aiohttp.client_exceptions import ClientError
from aioqbt.exc import AQError

from web.file_access import get_file_access_secret, verify_file_access_pin
from web.nodes import extract_file_ids, make_tree

getLogger("httpx").setLevel(WARNING)
getLogger("aiohttp").setLevel(WARNING)

aria2 = None
qbittorrent = None
FILE_ACCESS_SECRET = get_file_access_secret()


@asynccontextmanager
async def lifespan(app: FastAPI):
    global aria2, qbittorrent
    aria2 = Aria2HttpClient("http://localhost:6800/jsonrpc")
    qbittorrent = await create_client("http://localhost:8090/api/v2/")
    try:
        yield
    finally:
        if aria2 is not None:
            await aria2.close()
        if qbittorrent is not None:
            await qbittorrent.close()


app = FastAPI(lifespan=lifespan)


templates = Jinja2Templates(directory="web/templates/")

basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    handlers=[FileHandler("log.txt"), StreamHandler()],
    level=INFO,
)

LOGGER = getLogger(__name__)


async def re_verify(paused, resumed, hash_id):
    k = 0
    paused_ids = {str(file_id) for file_id in paused}
    resumed_ids = {str(file_id) for file_id in resumed}
    requested_ids = paused_ids | resumed_ids
    while True:
        try:
            res = await qbittorrent.torrents.files(hash_id)
        except (ClientError, TimeoutError, Exception, AQError) as e:
            LOGGER.error(f"{e} Errored in reverification fetch!")
            return False
        verify = True
        seen_ids = set()
        for i in res:
            file_id = str(i.index)
            if file_id in requested_ids:
                seen_ids.add(file_id)
            if file_id in paused_ids and i.priority != 0:
                verify = False
                break
            if file_id in resumed_ids and i.priority == 0:
                verify = False
                break
        if not requested_ids.issubset(seen_ids):
            verify = False
        if verify:
            break
        LOGGER.info("Reverification Failed! Correcting stuff...")
        await sleep(0.5)
        if paused:
            try:
                await qbittorrent.torrents.file_prio(
                    hash=hash_id, id=paused, priority=0
                )
            except (ClientError, TimeoutError, Exception, AQError) as e:
                LOGGER.error(f"{e} Errored in reverification paused!")
        if resumed:
            try:
                await qbittorrent.torrents.file_prio(
                    hash=hash_id, id=resumed, priority=1
                )
            except (ClientError, TimeoutError, Exception, AQError) as e:
                LOGGER.error(f"{e} Errored in reverification resumed!")
        k += 1
        if k > 5:
            return False
    LOGGER.info(f"Verified! Hash: {hash_id}")
    return True


@app.get("/app/files", response_class=HTMLResponse)
async def files(request: Request):
    response = templates.TemplateResponse(request, "page.html")
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.api_route(
    "/app/files/torrent", methods=["GET", "POST"], response_class=JSONResponse
)
async def handle_torrent(request: Request):
    params = request.query_params

    if not (gid := params.get("gid")):
        return JSONResponse(
            {
                "files": [],
                "engine": "",
                "error": "GID is missing",
                "message": "GID not specified",
            },
            status_code=400,
        )

    if not (pin := params.get("pin")):
        return JSONResponse(
            {
                "files": [],
                "engine": "",
                "error": "Pin is missing",
                "message": "PIN not specified",
            },
            status_code=401,
        )

    if not verify_file_access_pin(gid, pin, FILE_ACCESS_SECRET):
        return JSONResponse(
            {
                "files": [],
                "engine": "",
                "error": "Invalid pin",
                "message": "The PIN you entered is incorrect",
            },
            status_code=403,
        )

    if (len(gid) > 20 and qbittorrent is None) or (
        len(gid) <= 20 and aria2 is None
    ):
        return JSONResponse(
            {
                "files": [],
                "engine": "",
                "error": "Service unavailable",
                "message": "Download backend is not ready yet.",
            },
            status_code=503,
        )

    if request.method == "POST":
        if not (mode := params.get("mode")):
            return JSONResponse(
                {
                    "files": [],
                    "engine": "",
                    "error": "Mode is not specified",
                    "message": "Mode is not specified",
                },
                status_code=400,
            )
        if mode == "rename":
            if len(gid) <= 20:
                return JSONResponse(
                    {
                        "files": [],
                        "engine": "",
                        "error": "Rename failed",
                        "message": "Cannot rename aria2c torrent file",
                    },
                    status_code=400,
                )
            try:
                data = await request.json()
            except ValueError:
                return JSONResponse(
                    {
                        "files": [],
                        "engine": "",
                        "error": "Invalid JSON",
                        "message": "Request body must be valid JSON.",
                    },
                    status_code=400,
                )
            if not await handle_rename(gid, data):
                return JSONResponse(
                    {
                        "files": [],
                        "engine": "",
                        "error": "Rename failed",
                        "message": "The rename operation could not be completed.",
                    },
                    status_code=502,
                )
            content = {
                "files": [],
                "engine": "",
                "error": "",
                "message": "Rename successfully.",
            }
        elif mode == "selection":
            try:
                data = await request.json()
            except ValueError:
                return JSONResponse(
                    {
                        "files": [],
                        "engine": "",
                        "error": "Invalid JSON",
                        "message": "Request body must be valid JSON.",
                    },
                    status_code=400,
                )
            if not isinstance(data, list):
                return JSONResponse(
                    {
                        "files": [],
                        "engine": "",
                        "error": "Invalid selection",
                        "message": "The requested selection is invalid.",
                    },
                    status_code=400,
                )
            try:
                selected_files, unselected_files = extract_file_ids(data)
            except ValueError as e:
                return JSONResponse(
                    {
                        "files": [],
                        "engine": "",
                        "error": "Invalid selection",
                        "message": str(e),
                    },
                    status_code=400,
                )
            if not selected_files:
                return JSONResponse(
                    {
                        "files": [],
                        "engine": "",
                        "error": "Invalid selection",
                        "message": "At least one file must be selected.",
                    },
                    status_code=400,
                )
            if len(gid) > 20:
                succeeded = await set_qbittorrent(
                    gid, selected_files, unselected_files
                )
            else:
                selected_files = ",".join(selected_files)
                succeeded = await set_aria2(gid, selected_files)
            if not succeeded:
                return JSONResponse(
                    {
                        "files": [],
                        "engine": "",
                        "error": "Selection failed",
                        "message": "The requested selection could not be applied and verified.",
                    },
                    status_code=502,
                )
            content = {
                "files": [],
                "engine": "",
                "error": "",
                "message": "Your selection has been submitted successfully.",
            }
        else:
            return JSONResponse(
                {
                    "files": [],
                    "engine": "",
                    "error": "Invalid mode",
                    "message": "The requested operation is not supported.",
                },
                status_code=400,
            )
    else:
        try:
            if len(gid) > 20:
                res = await qbittorrent.torrents.files(gid)
                content = make_tree(res, "qbittorrent")
            else:
                res = await aria2.getFiles(gid)
                op = await aria2.getOption(gid)
                fpath = f"{op['dir'].rstrip('/')}/"
                content = make_tree(res, "aria2", fpath)
        except (ClientError, TimeoutError, Exception, AQError) as e:
            LOGGER.error(str(e))
            return JSONResponse(
                {
                    "files": [],
                    "engine": "",
                    "error": "Error getting files",
                    "message": "The file list could not be loaded.",
                },
                status_code=502,
            )
    return JSONResponse(content)


def _is_safe_torrent_path(path: str) -> bool:
    if (
        not isinstance(path, str)
        or not path
        or "\\" in path
        or "\x00" in path
        or path.startswith("/")
    ):
        return False
    parts = path.split("/")
    return all(part and part not in (".", "..") for part in parts)


async def handle_rename(gid, data):
    try:
        if not isinstance(data, dict):
            return False
        data = data.copy()
        _type = data.pop("type", None)
        if set(data) != {"old_path", "new_path"} or not all(
            _is_safe_torrent_path(value) for value in data.values()
        ):
            return False
        if (
            PurePosixPath(data["old_path"]).parent
            != PurePosixPath(data["new_path"]).parent
        ):
            return False
        if _type == "file":
            await qbittorrent.torrents.rename_file(hash=gid, **data)
        elif _type == "folder":
            await qbittorrent.torrents.rename_folder(hash=gid, **data)
        else:
            return False
    except (ClientError, TimeoutError, Exception, AQError) as e:
        LOGGER.error(f"{e} Errored in renaming")
        return False
    return True


async def set_qbittorrent(gid, selected_files, unselected_files):
    if unselected_files:
        try:
            await qbittorrent.torrents.file_prio(
                hash=gid, id=unselected_files, priority=0
            )
        except (ClientError, TimeoutError, Exception, AQError) as e:
            LOGGER.error(f"{e} Errored in paused")
    if selected_files:
        try:
            await qbittorrent.torrents.file_prio(
                hash=gid, id=selected_files, priority=1
            )
        except (ClientError, TimeoutError, Exception, AQError) as e:
            LOGGER.error(f"{e} Errored in resumed")
    await sleep(0.5)
    if not await re_verify(unselected_files, selected_files, gid):
        LOGGER.error(f"Verification Failed! Hash: {gid}")
        return False
    return True


async def set_aria2(gid, selected_files):
    try:
        res = await aria2.changeOption(gid, {"select-file": selected_files})
    except (ClientError, TimeoutError, Exception, AQError) as e:
        LOGGER.error(f"{e} Errored in aria2 selection!")
        return False
    if res == "OK":
        LOGGER.info(f"Verified! Gid: {gid}")
        return True
    else:
        LOGGER.info(f"Verification Failed! Report! Gid: {gid}")
        return False


@app.get("/", response_class=HTMLResponse)
async def homepage():
    return (
        "<!DOCTYPE html><html><head><title>Worker Node Status</title></head>"
        "<body style='font-family:sans-serif;background:#0f172a;color:#e2e8f0;display:flex;align-items:center;justify-content:center;height:100vh;margin:0;'>"
        "<div style='padding:24px 32px;background:#1e293b;border-radius:12px;border:1px solid #334155;'>"
        "<h2 style='margin:0 0 8px 0;color:#38bdf8;'>Cloud Sync Worker</h2>"
        "<p style='margin:0;color:#94a3b8;'>Status: Operational</p>"
        "</div></body></html>"
    )


@app.exception_handler(Exception)
async def page_not_found(_, exc):
    LOGGER.error("Unhandled web application error", exc_info=exc)
    return JSONResponse(
        {"error": "Internal server error"},
        status_code=500,
    )
