from copy import deepcopy
from importlib import import_module, invalidate_caches, reload
from os import getenv
import sys
from types import ModuleType

from bot import LOGGER
from bot.helper.ext_utils.option_utils import safe_literal_eval


_PORT_DEFAULTS = {
    "BASE_URL_PORT": 80,
    "RCLONE_SERVE_PORT": 8080,
}
_POSITIVE_INT_DEFAULTS = {
    "STATUS_LIMIT": 4,
    "STATUS_UPDATE_INTERVAL": 15,
    "RSS_DELAY": 600,
}


def _parse_port(raw_value, default=80):
    raw = str(raw_value or "").strip()
    if not raw:
        return default
    try:
        port = int(raw)
    except ValueError:
        return default
    return port if 1 <= port <= 65535 else default


class Config:
    ALLDEBRID_API_KEY = ""
    TORBOX_API_KEY = ""
    AS_DOCUMENT = False
    AUTHORIZED_CHATS = ""
    BASE_URL = ""
    BASE_URL_PORT = _parse_port(getenv("PORT"), 80)
    BATCH_MAX_SIZE = 0
    BOT_TOKEN = ""
    BOT_PM = False
    BUZZHEAVIER_ACCOUNT_ID = ""
    BUZZHEAVIER_FOLDER_ID = ""
    GOFILE_API_KEY = ""
    TLDV_TOKEN = ""
    CMD_SUFFIX = ""
    CLONE_DUMP_CHATS = ""
    DATABASE_URL = ""
    DATABASE_NAME = "cloudbot"
    DEFAULT_UPLOAD = "rc"
    EQUAL_SPLITS = False
    EXCLUDED_EXTENSIONS = ""
    INCLUDED_EXTENSIONS = ""
    FFMPEG_CMDS = {}
    FFMPEG_CORES = 0
    FILELION_API = ""
    FILES_PER_BATCH = 0
    FILES_LINKS = False
    GALLERY_DL_OPTIONS = {}
    GDRIVE_ID = ""
    INC_TASK_NOTIFY = False
    INC_TASK_RESUME = False
    INDEX_URL = ""
    INSTADL_API = ""
    IS_TEAM_DRIVE = False
    LEECH_DUMP_CHAT = ""
    LEECH_FILENAME_PREFIX = ""
    LEECH_SPLIT_SIZE = 2097152000
    MEDIA_GROUP = False
    HYBRID_LEECH = False
    NAME_SUBSTITUTE = r""
    OWNER_ID = 0
    QUEUE_ALL = 0
    QUEUE_DOWNLOAD = 0
    QUEUE_UPLOAD = 0
    RCLONE_FLAGS = ""
    RCLONE_PATH = ""
    RCLONE_SERVE_URL = ""
    RCLONE_SERVE_USER = ""
    RCLONE_SERVE_PASS = ""
    RCLONE_SERVE_PORT = 8080
    RSS_CHAT = ""
    RSS_DELAY = 600
    RSS_SIZE_LIMIT = 0
    SEARCH_API_LINK = ""
    SEARCH_LIMIT = 0
    SEARCH_PLUGINS = []
    SKIP_UPLOADED_FILES = True
    SPLIT_EXT_SUFFIX = False
    STATUS_LIMIT = 4
    STATUS_UPDATE_INTERVAL = 15
    STOP_DUPLICATE = False
    STREAMWISH_API = ""
    SUDO_USERS = ""
    TELEGRAM_API = 0
    TELEGRAM_HASH = ""
    TG_PROXY = {}
    THUMBNAIL_LAYOUT = ""
    TORRENT_FILE_TYPES = ""
    TORRENT_TIMEOUT = 0
    UPLOAD_PATHS = {}
    UPSTREAM_REPO = ""
    UPSTREAM_BRANCH = "master"
    USER_SESSION_STRING = ""
    USER_TRANSMISSION = False
    USE_SERVICE_ACCOUNTS = False
    WEB_PINCODE = False
    YT_DLP_OPTIONS = {}

    @classmethod
    def _convert(cls, key, value):
        if not hasattr(cls, key):
            raise KeyError(f"{key} is not a valid configuration key.")
        expected_type = type(getattr(cls, key))
        if expected_type is bool:
            if isinstance(value, bool):
                return value
            return str(value).strip().lower() in {"true", "1", "yes"}
        if expected_type is int:
            if isinstance(value, bool):
                raise TypeError(
                    f"Invalid type for {key}: expected int, got bool"
                )
            if isinstance(value, str) and not value.strip():
                if key in _PORT_DEFAULTS:
                    return _PORT_DEFAULTS[key]
                if key in _POSITIVE_INT_DEFAULTS:
                    return _POSITIVE_INT_DEFAULTS[key]
                return 0
            try:
                return int(value)
            except (ValueError, TypeError) as exc:
                raise TypeError(
                    f"Invalid type for {key}: expected int, got {type(value).__name__}"
                ) from exc
        if expected_type in (list, dict):
            if isinstance(value, str):
                value = value.strip()
                if not value:
                    return expected_type()
                try:
                    value = safe_literal_eval(value)
                except (ValueError, SyntaxError) as exc:
                    raise TypeError(f"Invalid value for {key}: {value!r}") from exc
            if not value:
                return expected_type()
            if not isinstance(value, expected_type):
                raise TypeError(
                    f"{key} should be {expected_type.__name__}, "
                    f"got {type(value).__name__}"
                )
            return deepcopy(value)
        if value and isinstance(value, expected_type):
            return value
        try:
            return expected_type(value)
        except (ValueError, TypeError) as exc:
            raise TypeError(
                f"Invalid type for {key}: expected {expected_type.__name__}, "
                f"got {type(value).__name__}"
            ) from exc

    @classmethod
    def get(cls, key: str):
        return getattr(cls, key, None)

    @classmethod
    def set(cls, key: str, value) -> None:
        if not hasattr(cls, key):
            raise KeyError(f"{key} is not a valid configuration key.")

        processed_value = cls._process_config_value(key, value)
        setattr(cls, key, processed_value)

    @classmethod
    def get_all(cls):
        return {
            key: deepcopy(value) if isinstance(value, (list, dict)) else value
            for key, value in cls.__dict__.items()
            if not key.startswith("__") and not callable(getattr(cls, key))
        }

    @classmethod
    def _is_valid_config_attr(cls, attr: str) -> bool:
        if attr.startswith("__") or callable(getattr(cls, attr, None)):
            return False
        return hasattr(cls, attr)

    @classmethod
    def _process_config_value(cls, attr: str, value):
        converted_value = cls._convert(attr, value)
        if isinstance(converted_value, str):
            converted_value = converted_value.strip()
        if attr == "DEFAULT_UPLOAD":
            lowered = converted_value.lower()
            return lowered if lowered in {"gd", "bh", "gf", "rc"} else "rc"
        if attr in _PORT_DEFAULTS:
            return _parse_port(converted_value, _PORT_DEFAULTS[attr])
        if attr in _POSITIVE_INT_DEFAULTS and converted_value <= 0:
            default = _POSITIVE_INT_DEFAULTS[attr]
            LOGGER.warning(
                f"Invalid non-positive value for {attr}: {converted_value}; using default {default}"
            )
            return default
        if attr in {
            "BASE_URL",
            "RCLONE_SERVE_URL",
            "SEARCH_API_LINK",
        }:
            return converted_value.rstrip("/") if converted_value else ""
        return converted_value

    @classmethod
    def _load_from_module(cls) -> bool:
        try:
            invalidate_caches()
            if "config" in sys.modules:
                settings = reload(sys.modules["config"])
            else:
                settings = import_module("config")
        except ModuleNotFoundError:
            return False
        for attr in dir(settings):
            if not cls._is_valid_config_attr(attr):
                continue
            raw_value = getattr(settings, attr)
            if isinstance(raw_value, ModuleType) or callable(raw_value):
                continue
            processed_value = cls._process_config_value(attr, raw_value)
            setattr(cls, attr, processed_value)

        return True

    @classmethod
    def _load_from_env(cls) -> None:
        for attr in dir(cls):
            if not cls._is_valid_config_attr(attr):
                continue

            env_value = getenv(attr)
            if env_value is None:
                continue

            processed_value = cls._process_config_value(attr, env_value)
            setattr(cls, attr, processed_value)

    @classmethod
    def _validate_required_config(cls) -> None:
        required_keys = ["BOT_TOKEN", "OWNER_ID", "TELEGRAM_API", "TELEGRAM_HASH"]

        for key in required_keys:
            value = getattr(cls, key)
            if isinstance(value, str):
                value = value.strip()
            if not value:
                raise ValueError(f"{key} variable is missing!")
        if ":" not in cls.BOT_TOKEN.strip():
            raise ValueError("BOT_TOKEN format is invalid!")
        if cls.OWNER_ID <= 0:
            raise ValueError("OWNER_ID must be a positive integer!")
        if cls.TELEGRAM_API <= 0:
            raise ValueError("TELEGRAM_API must be a positive integer!")

    @classmethod
    def load(cls) -> None:
        if not cls._load_from_module():
            LOGGER.info(
                "Config module not found, loading from environment variables..."
            )
            cls._load_from_env()

        cls._validate_required_config()

    @classmethod
    def load_dict(cls, config_dict) -> None:
        for key, value in config_dict.items():
            if not hasattr(cls, key):
                continue
            processed_value = cls._process_config_value(key, value)
            setattr(cls, key, processed_value)
        cls._validate_required_config()



class BinConfig:
    ARIA2_NAME = getenv("ARIA2_NAME", "blitzfetcher")
    QBIT_NAME = getenv("QBIT_NAME", "stormtorrent")
    FFMPEG_NAME = getenv("FFMPEG_NAME", "mediaforge")
    FFPROBE_NAME = getenv("FFPROBE_NAME", "mediaprobe")
    RCLONE_NAME = getenv("RCLONE_NAME", "ghostdrive")
    SEVENZ_NAME = getenv("SEVENZ_NAME", "archiver7")
