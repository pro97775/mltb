from html import escape
from urllib.parse import urlsplit


def html_link(url, label):
    safe_label = escape(str(label))
    url = str(url or "").strip()
    try:
        parsed = urlsplit(url)
    except ValueError:
        return safe_label
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return safe_label
    return f"<a href='{escape(url, quote=True)}'>{safe_label}</a>"
