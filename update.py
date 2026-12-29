from sys import exit
from importlib import import_module
from logging import (
    FileHandler,
    StreamHandler,
    INFO,
    basicConfig,
    error as log_error,
    info as log_info,
    getLogger,
    ERROR,
)
from os import path, remove, getenv
from re import fullmatch
from shutil import rmtree
from urllib.parse import urlparse
from pymongo.mongo_client import MongoClient
from pymongo.server_api import ServerApi
from subprocess import run as srun
from typing import Dict, Any
from types import ModuleType

getLogger("pymongo").setLevel(ERROR)

if path.exists("log.txt"):
    with open("log.txt", "r+") as f:
        f.truncate(0)

if path.exists("rlog.txt"):
    remove("rlog.txt")

basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    handlers=[FileHandler("log.txt"), StreamHandler()],
    level=INFO,
)


def load_config() -> Dict[str, Any]:
    """Load configuration from config module or environment variables."""
    try:

        settings = import_module("config")
        return {
            key: value.strip() if isinstance(value, str) else value
            for key, value in vars(settings).items()
            if not key.startswith("__")
            and not isinstance(value, ModuleType)
            and not callable(value)
        }
    except ModuleNotFoundError:
        log_info("Config module not found, loading from environment variables...")
        return {
            "BOT_TOKEN": getenv("BOT_TOKEN", ""),
            "DATABASE_URL": getenv("DATABASE_URL", ""),
            "DATABASE_NAME": getenv("DATABASE_NAME", "cloudbot"),
            "UPSTREAM_REPO": getenv("UPSTREAM_REPO", ""),
            "UPSTREAM_BRANCH": getenv("UPSTREAM_BRANCH", "master"),
        }


config_file = load_config()

BOT_TOKEN = config_file.get("BOT_TOKEN", "")
if not BOT_TOKEN:
    log_error("BOT_TOKEN variable is missing! Exiting now")
    exit(1)

BOT_ID = BOT_TOKEN.split(":", 1)[0]

DATABASE_NAME = config_file.get("DATABASE_NAME", "cloudbot")

if DATABASE_URL := config_file.get("DATABASE_URL", "").strip():
    try:
        conn = MongoClient(DATABASE_URL, server_api=ServerApi("1"))
        db = conn[DATABASE_NAME]
        old_config = db.settings.deployConfig.find_one({"_id": BOT_ID}, {"_id": 0})
        config_dict = db.settings.config.find_one({"_id": BOT_ID})
        if (
            old_config is not None and old_config == config_file or old_config is None
        ) and config_dict is not None:
            config_file["UPSTREAM_REPO"] = config_dict.get("UPSTREAM_REPO", "")
            config_file["UPSTREAM_BRANCH"] = config_dict.get("UPSTREAM_BRANCH", "master")
        conn.close()
    except Exception as e:
        log_error(f"Database ERROR: {e}")

UPSTREAM_REPO = config_file.get("UPSTREAM_REPO", "").strip()

UPSTREAM_BRANCH = config_file.get("UPSTREAM_BRANCH", "").strip() or "master"

def _is_valid_repo_url(repo: str) -> bool:
    if not repo or repo.startswith("-") or any(ch.isspace() for ch in repo):
        return False
    parsed = urlparse(repo)
    return parsed.scheme in ("http", "https", "git", "ssh") and bool(parsed.netloc)


def _is_valid_branch(branch: str) -> bool:
    return bool(
        branch
        and not branch.startswith("-")
        and ".." not in branch
        and fullmatch(r"[A-Za-z0-9._/-]+", branch)
    )


def _run_git_update(repo: str, branch: str) -> bool:
    commands = [
        ["git", "init", "-q"],
        ["git", "config", "--global", "user.email", "deploy@cloudworker.local"],
        ["git", "config", "--global", "user.name", "cloudworker"],
        ["git", "add", "."],
        ["git", "commit", "-sm", "update", "-q"],
        ["git", "remote", "add", "origin", repo],
        ["git", "fetch", "origin", "-q"],
        ["git", "reset", "--hard", f"origin/{branch}", "-q"],
    ]
    for cmd in commands:
        result = srun(cmd, shell=False, check=False)
        if result.returncode != 0:
            return False
    return True


if UPSTREAM_REPO and "anasty17/mirror-leech-telegram-bot" not in UPSTREAM_REPO:
    if not _is_valid_repo_url(UPSTREAM_REPO) or not _is_valid_branch(UPSTREAM_BRANCH):
        log_error("Invalid UPSTREAM_REPO or UPSTREAM_BRANCH; skipping update!")
    else:
        if path.exists(".git"):
            rmtree(".git", ignore_errors=True)

        if _run_git_update(UPSTREAM_REPO, UPSTREAM_BRANCH):
            log_info("Successfully updated with latest commit from UPSTREAM_REPO")
        else:
            log_error(
                "Something went wrong while updating, check UPSTREAM_REPO if valid or not!"
            )
