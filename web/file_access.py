from importlib import import_module, invalidate_caches, reload
from hashlib import sha256
from hmac import compare_digest, new
from os import getenv
import sys


def get_file_access_secret() -> str:
    try:
        invalidate_caches()
        if "config" in sys.modules:
            settings = reload(sys.modules["config"])
        else:
            settings = import_module("config")
        if secret := str(getattr(settings, "BOT_TOKEN", "")).strip():
            return secret
    except ModuleNotFoundError as exc:
        if exc.name != "config":
            raise
    return getenv("BOT_TOKEN", "").strip()


def make_file_access_pin(gid: str, secret: str) -> str:
    message = f"mltb-file-selection:{gid}".encode()
    return new(secret.encode(), message, sha256).digest()[:16].hex()


def verify_file_access_pin(gid: str, pin: str, secret: str) -> bool:
    if (
        not secret
        or not isinstance(pin, str)
        or len(pin) != 32
        or not pin.isascii()
    ):
        return False
    return compare_digest(make_file_access_pin(gid, secret), pin)
