from cloudscraper import create_scraper
from functools import lru_cache
from hashlib import sha256
from http.cookiejar import MozillaCookieJar
from json import loads
from lxml.etree import HTML
from os import path as ospath
from re import I, findall, match, search, sub
from requests import Session, post, get
from requests.adapters import HTTPAdapter
from time import sleep, time
from urllib.parse import parse_qs, urljoin, urlparse
from urllib3.util.retry import Retry
from uuid import uuid4
from base64 import b64decode, b64encode
from curl_cffi import Session as CurlSession

from ....core.config_manager import Config
from ...ext_utils.exceptions import DirectDownloadLinkException
from ...ext_utils.files_utils import sanitize_path_segment, sanitize_relative_dir
from ...ext_utils.help_messages import PASSWORD_ERROR_MESSAGE
from ...ext_utils.links_utils import is_share_link
from ...ext_utils.status_utils import speed_string_to_bytes
from .url_shortener_bypass import bypass_shortener, is_url_shortener

user_agent = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:122.0) Gecko/20100101 Firefox/122.0"
)
_MAX_REDIRECT_DEPTH = 5


def _domain_matches(domain, candidates):
    host = (domain or "").lower().rstrip(".")
    return any(host == c or host.endswith(f".{c}") for c in candidates)


def _label_matches(domain, labels):
    parts = (domain or "").lower().rstrip(".").split(".")
    return any(label in parts for label in labels)


def _parse_html(text):
    tree = HTML(text)
    if tree is None:
        raise DirectDownloadLinkException("ERROR: Empty or invalid HTML response")
    return tree


def _split_password(url):
    if "::" in url:
        base, pswd = url.split("::", 1)
        return base, pswd
    return url, ""


def _extract_id(url):
    return url.rstrip("/").split("/")[-1].split("?", 1)[0]


def _check_depth(url, _visited, _depth):
    visited = set(_visited) if _visited is not None else set()
    if _depth > _MAX_REDIRECT_DEPTH:
        raise DirectDownloadLinkException("ERROR: Too many redirects while resolving link")
    if url in visited:
        raise DirectDownloadLinkException("ERROR: Redirect loop detected while resolving link")
    visited.add(url)
    return visited


def mega(url):
    api = "https://megadl.the-zake.workers.dev/api/mega"
    deadline = time() + 120
    try:
        data = get(api, params={"url": url}, timeout=40).json()
        if "error" in data:
            raise DirectDownloadLinkException(f"ERROR: {data.get('message') or data['error']}")
    except DirectDownloadLinkException:
        raise
    except Exception as e:
        raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}: {e}")

    job_id = data.get("job_id")
    while data.get("state") not in ("completed", "partial", "failed", "expired"):
        remaining = deadline - time()
        if remaining <= 2:
            break
        sleep(2)
        try:
            data = get(f"{api}/status", params={"id": job_id}, timeout=min(20, remaining)).json()
        except Exception:
            break

    if data.get("state") in ("failed", "expired"):
        raise DirectDownloadLinkException(f"ERROR: Job {data.get('state')}")

    files = [f for f in data.get("files", []) if f.get("download_url")]
    if not files:
        raise DirectDownloadLinkException("ERROR: No downloadable files found")

    if len(files) == 1:
        return files[0]["download_url"]

    details = {
        "contents": [],
        "title": sanitize_path_segment(data.get("name") or "Mega", "Mega"),
        "total_size": 0,
    }
    for f in files:
        details["total_size"] += f.get("size") or 0
        details["contents"].append({
            "url": f["download_url"],
            "filename": sanitize_path_segment(f.get("name"), "file"),
            "path": "",
        })
    return details


def koramaup(url):
    with Session() as session:
        session.headers.update({"User-Agent": user_agent})

        try:
            response = session.get(url, timeout=10)
            if response.status_code != 200:
                raise DirectDownloadLinkException(
                    f"ERROR: HTTP status {response.status_code}"
                )
        except DirectDownloadLinkException:
            raise
        except Exception as e:
            raise DirectDownloadLinkException(f"ERROR: Fallo de conexión -> {e}")

        html = _parse_html(response.text)

        if error := html.xpath('//div[@class="uk-alert-danger uk-alert"]//p/text()'):
            raise DirectDownloadLinkException(f"ERROR: {error[0]}")

        if content := html.xpath("//script[contains(text(),'download-timer')]"):
            content = content[0].text or ""
            if match := search(r"""href\s=\s\\['"]([^'"]+)[\\"]';""", content):
                intermediate_url = urljoin(url, match.group(1))
                if urlparse(intermediate_url).scheme not in ("http", "https"):
                    raise DirectDownloadLinkException("ERROR: Invalid redirect URL")

                sleep(5)
                try:
                    redirect_response = session.get(
                        intermediate_url,
                        timeout=15,
                        allow_redirects=False,
                        headers={"Referer": url},
                    )
                except Exception as e:
                    raise DirectDownloadLinkException(
                        f"ERROR: Failure while following a redirection -> {e}"
                    )

                if redirect_response.status_code in (301, 302, 303, 307, 308):
                    final_url = redirect_response.headers.get("Location")
                    if final_url:
                        return urljoin(intermediate_url, final_url)

                    raise DirectDownloadLinkException(
                        "ERROR: Redirect without a header Location"
                    )

                return intermediate_url

    raise DirectDownloadLinkException("ERROR: Direct Link not found")


def direct_link_generator(link, _visited=None, _depth=0):
    """direct links generator"""
    parsed = urlparse(link)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise DirectDownloadLinkException("ERROR: Invalid URL")
    domain = parsed.hostname.lower().rstrip(".")
    visited = _check_depth(link, _visited, _depth)
    if is_url_shortener(domain):
        resolved = bypass_shortener(link)
        try:
            return direct_link_generator(resolved, visited, _depth + 1)
        except DirectDownloadLinkException as e:
            if str(e).startswith(
                ("ERROR: No Direct link function found", "No Direct link function found")
            ):
                return resolved
            raise
    elif _domain_matches(domain, ("yadi.sk",)) or search(
        r"(?:^|\.)disk\.yandex\.[a-z.]+$", domain
    ):
        return yandex_disk(link)
    elif _domain_matches(domain, ("buzzheavier.com", "bzzhr.co", "bzzhr.to")):
        return buzzheavier(link, visited, _depth + 1)
    elif _label_matches(domain, ("gdflix",)):
        return gdflix(link, visited, _depth + 1)
    elif _label_matches(domain, ("hubdrive",)):
        return hubdrive(link, visited, _depth + 1)
    elif _label_matches(domain, ("hubcloud",)):
        return hubcloud(link)
    elif _label_matches(domain, ("linkshub",)):
        return linkshub(link, visited, _depth + 1)
    elif _label_matches(domain, ("hubcdn",)):
        return hubcdn(link)
    elif _label_matches(domain, ("drivehub",)):
        return drivehub(link)
    elif _domain_matches(domain, ("vikingfile.com", "vik1ngfile.site")):
        return vikingfile(link)
    elif _label_matches(domain, ("devuploads",)):
        return devuploads(link)
    elif _domain_matches(domain, ("lulacloud.com",)):
        return lulacloud(link)
    elif _label_matches(domain, ("uploadhaven",)):
        return uploadhaven(link)
    elif _domain_matches(domain, ("fuckingfast.co",)):
        return fuckingfast_dl(link)
    elif _domain_matches(domain, ("mediafile.cc",)):
        return mediafile(link)
    elif _domain_matches(domain, ("mediafire.com",)):
        return mediafire(link, _visited=visited, _depth=_depth + 1)
    elif _domain_matches(domain, ("osdn.net",)):
        return osdn(link)
    elif _domain_matches(domain, ("sourceforge.net",)):
        return sourceforge(link)
    elif _domain_matches(domain, ("github.com",)):
        return github(link)
    elif _domain_matches(domain, ("transfer.it",)):
        return transfer_it(link)
    elif _domain_matches(domain, ("hxfile.co",)):
        return hxfile(link)
    elif _domain_matches(domain, ("1drv.ms",)):
        return onedrive(link)
    elif _domain_matches(domain, ("pixeldrain.com", "pixeldra.in")):
        return pixeldrain(link)
    elif _label_matches(domain, ("racaty",)):
        return racaty(link)
    elif _domain_matches(domain, ("1fichier.com",)):
        return fichier(link)
    elif _domain_matches(domain, ("solidfiles.com",)):
        return solidfiles(link)
    elif _domain_matches(domain, ("krakenfiles.com",)):
        return krakenfiles(link)
    elif _domain_matches(domain, ("upload.ee",)):
        return uploadee(link)
    elif _domain_matches(domain, ("gofile.io",)):
        return gofile(link)
    elif _domain_matches(domain, ("send.cm",)):
        return send_cm(link)
    elif _domain_matches(domain, ("tmpsend.com",)):
        return tmpsend(link)
    elif _domain_matches(domain, ("easyupload.io",)):
        return easyupload(link)
    elif _domain_matches(domain, ("streamvid.net",)):
        return streamvid(link)
    elif _domain_matches(domain, ("shrdsk.me",)):
        return shrdsk(link)
    elif _domain_matches(domain, ("u.pcloud.link",)):
        return pcloud(link)
    elif _domain_matches(domain, ("qiwi.gg",)):
        return qiwi(link)
    elif _domain_matches(domain, ("mp4upload.com",)):
        return mp4upload(link)
    elif _domain_matches(domain, ("berkasdrive.com",)):
        return berkasdrive(link)
    elif _domain_matches(domain, ("swisstransfer.com",)):
        return swisstransfer(link)
    elif _domain_matches(domain, ("mega.nz",)):
        return mega(link)
    elif _domain_matches(domain, ("koramaup.com",)):
        return koramaup(link)
    elif _domain_matches(domain, ("instagram.com",)):
        return instagram(link)
    elif _domain_matches(domain, ("akmfiles.com", "akmfls.xyz")):
        return akmfiles(link)
    elif _domain_matches(
        domain,
        (
            "dood.watch",
            "doodstream.com",
            "dood.to",
            "dood.so",
            "dood.cx",
            "dood.la",
            "dood.ws",
            "dood.sh",
            "doodstream.co",
            "dood.pm",
            "dood.wf",
            "dood.re",
            "dood.video",
            "dooood.com",
            "dood.yt",
            "doods.yt",
            "dood.stream",
            "doods.pro",
            "ds2play.com",
            "d0o0d.com",
            "ds2video.com",
            "do0od.com",
            "d000d.com",
        ),
    ):
        return doods(link)
    elif _domain_matches(
        domain,
        (
            "streamtape.com",
            "streamtape.co",
            "streamtape.cc",
            "streamtape.to",
            "streamtape.net",
            "streamta.pe",
            "streamtape.xyz",
        ),
    ):
        return streamtape(link)
    elif _domain_matches(domain, ("wetransfer.com", "we.tl")):
        return wetransfer(link)
    elif _domain_matches(
        domain,
        (
            "terabox.com",
            "nephobox.com",
            "4funbox.com",
            "mirrobox.com",
            "momerybox.com",
            "teraboxapp.com",
            "1024tera.com",
            "terabox.app",
            "gibibox.com",
            "goaibox.com",
            "terasharelink.com",
            "teraboxlink.com",
            "freeterabox.com",
            "1024terabox.com",
            "teraboxshare.com",
            "terafileshare.com",
            "terabox.club",
        ),
    ):
        return terabox(link)
    elif _domain_matches(
        domain,
        (
            "filelions.co",
            "filelions.site",
            "filelions.live",
            "filelions.to",
            "mycloudz.cc",
            "cabecabean.lol",
            "filelions.online",
            "embedwish.com",
            "kitabmarkaz.xyz",
            "wishfast.top",
            "streamwish.to",
            "kissmovies.net",
        ),
    ):
        return filelions_and_streamwish(link)
    elif _domain_matches(domain, ("streamhub.ink", "streamhub.to")):
        return streamhub(link)
    elif _domain_matches(
        domain,
        (
            "linkbox.to",
            "lbx.to",
            "teltobx.net",
            "telbx.net",
            "linkbox.cloud",
            "linkbox.zone",
        ),
    ):
        return linkBox(link)
    elif is_share_link(link):
        return filepress(link) if _label_matches(domain, ("filepress",)) else sharer_scraper(link)
    elif _domain_matches(
        domain,
        (
            "anonfiles.com",
            "zippyshare.com",
            "letsupload.io",
            "hotfile.io",
            "bayfiles.com",
            "megaupload.nz",
            "letsupload.cc",
            "filechan.org",
            "myfile.is",
            "vshare.is",
            "rapidshare.nu",
            "lolabits.se",
            "openload.cc",
            "share-online.is",
            "upvid.cc",
            "uptobox.com",
            "uptobox.fr",
        ),
    ):
        raise DirectDownloadLinkException(f"ERROR: R.I.P {domain}")
    else:
        raise DirectDownloadLinkException(f"No Direct link function found for {link}")


def get_captcha_token(session, params):
    recaptcha_api = "https://www.google.com/recaptcha/api2"
    res = session.get(f"{recaptcha_api}/anchor", params=params, timeout=20)
    anchor_html = _parse_html(res.text)
    if not (anchor_token := anchor_html.xpath('//input[@id="recaptcha-token"]/@value')):
        return None
    params["c"] = anchor_token[0]
    params["reason"] = "q"
    res = session.post(f"{recaptcha_api}/reload", params=params, timeout=20)
    if token := findall(r'"rresp","(.*?)"', res.text):
        return token[0]


def sourceforge(url):
    if not url.rstrip("/").endswith("/download"):
        url = f"{url.rstrip('/')}/download"
    with CurlSession(impersonate="chrome") as session:
        res = session.get(url, headers={"Referer": url.rsplit("/", 2)[0] + "/"}, timeout=30)
        meta = [
            x
            for x in _parse_html(res.text).xpath("//meta[@http-equiv]/@content")
            if "url=http" in x
        ]
        if not meta:
            raise DirectDownloadLinkException("ERROR: File Not Found")
        res = session.get(
            meta[0].split("url=", 1)[1],
            headers={"Referer": url},
            allow_redirects=False,
            timeout=30,
        )
    if not (durl := res.headers.get("location", "")):
        raise DirectDownloadLinkException("ERROR: File Not Found")
    return durl


def transfer_it(url):
    xh = urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]
    api = "https://g.api.mega.co.nz/cs"
    with CurlSession(impersonate="chrome") as session:
        try:
            info = session.post(
                api, params={"x": xh}, json=[{"a": "xi", "xh": xh}], timeout=30
            ).json()[0]
            name = b64decode(
                info["t"].replace("-", "+").replace("_", "/") + "=="
            ).decode()
            if info["size"][1] == 1:
                nodes = session.post(
                    api,
                    params={"x": xh},
                    json=[{"a": "f", "c": 1, "r": 1}],
                    timeout=30,
                ).json()[0]["f"]
                handle = next(n["h"] for n in nodes if not n["t"])
            else:
                handle = info["z"]
                name = f"{xh}{handle}.zip"
        except Exception as e:
            raise DirectDownloadLinkException(
                "ERROR: File Expired or File Not Found"
            ) from e
        res = session.get(
            "https://bt7.api.mega.co.nz/cs/g",
            params={"x": xh, "n": handle, "fn": name},
            headers={"Referer": "https://transfer.it/"},
            allow_redirects=False,
            timeout=30,
        )
    if "userstorage" not in (durl := res.headers.get("location", "")):
        raise DirectDownloadLinkException("ERROR: File Expired or File Not Found")
    return durl


def _hubcloud_links(session, url):
    try:
        tree = _parse_html(session.get(url, timeout=30).text)
        if gen := tree.xpath(
            "//a[contains(@href, 'gamerxyt.com/hubcloud.php')]/@href"
        ):
            gen_url = urljoin(url, gen[0])
            page = _parse_html(
                session.get(gen_url, headers={"Referer": url}, timeout=30).text
            )
            generated = [
                urljoin(gen_url, h)
                for h in page.xpath("//a/@href")
                if any(
                    key in h
                    for key in (
                        "cloudflarestorage",
                        "pixel.hubcloud",
                        "fuckingfast",
                    )
                )
            ]
            if generated:
                return generated
        if gen := tree.xpath("//a[@id='download']/@href"):
            next_url = urljoin(url, gen[0])
            tree = _parse_html(session.get(next_url, timeout=30).text)
            url = next_url
        return [
            urljoin(url, h)
            for h in tree.xpath("//a[contains(@class, 'btn-lg')]/@href")
            if h.startswith("http") and "vdplay" not in h
        ]
    except Exception:
        return []


def _first_alive(session, links, _visited=None, _depth=0):
    fallback = ""
    links = sorted(
        links,
        key=lambda item: (
            2
            if "r2.dev" in item
            else (0 if "cloudflarestorage.com" in item else 1)
        ),
    )
    for durl in links:
        if "r2.dev" in durl:
            continue
        try:
            if _domain_matches(urlparse(durl).hostname, ("bzzhr.co", "bzzhr.to")):
                return buzzheavier(durl, _visited, _depth + 1)
            probe = session.get(
                durl,
                headers={"Range": "bytes=0-0"},
                timeout=20,
                allow_redirects=True,
                stream=True,
            )
            final = str(probe.url)
            if inner := parse_qs(urlparse(final).query).get("link"):
                final = inner[0]
            ok = (
                probe.status_code in (200, 206)
                and "text/html" not in probe.headers.get("content-type", "")
            )
            probe.close()
            if ok:
                return final
            fallback = fallback or durl
        except Exception:
            continue
    return fallback


def hubcloud(url):
    with CurlSession(impersonate="chrome") as session:
        if durl := _first_alive(session, _hubcloud_links(session, url)):
            return durl
    raise DirectDownloadLinkException("ERROR: File Not Found or Expired")


def hubdrive(url, _visited=None, _depth=0):
    visited = _check_depth(url, _visited, _depth)
    parsed = urlparse(url)
    file_id = parsed.path.rstrip("/").rsplit("/", 1)[-1]
    host = f"{parsed.scheme}://{parsed.netloc}"
    links = []
    with CurlSession(impersonate="chrome") as session:
        tree = _parse_html(session.get(url, timeout=30).text)
        if "/packs/" in url:
            details = {
                "contents": [],
                "title": sanitize_path_segment(
                    (tree.xpath("//title/text()") or [""])[0].split("|")[-1].strip(),
                    "hubdrive",
                ),
                "total_size": 0,
            }
            for row in tree.xpath("//div[contains(@class, 'pack-clean-file')]"):
                name = row.xpath(".//div[contains(@class, 'pack-clean-title')]/text()")
                size = row.xpath(".//div[contains(@class, 'pack-clean-size')]/text()")
                item = row.xpath(".//a[contains(@class, 'pack-clean-link')]/@href")
                if not name or not item:
                    continue
                details["contents"].append(
                    {
                        "path": "",
                        "filename": sanitize_path_segment(name[0].strip(), "file"),
                        "url": hubdrive(urljoin(url, item[0]), visited, _depth + 1),
                    }
                )
                details["total_size"] += speed_string_to_bytes(
                    size[0].strip() if size else "0b"
                )
            if not details["contents"]:
                raise DirectDownloadLinkException("ERROR: No files found in pack")
            return details
        try:
            res = session.post(
                f"{host}/ajax.php?ajax=direct-download",
                data={"id": file_id},
                headers={"X-Requested-With": "XMLHttpRequest", "Referer": url},
                timeout=30,
            )
            if gd := res.json().get("data", {}).get("gd"):
                links.append(gd)
        except Exception:
            pass
        if mirror := tree.xpath("//a[contains(@href, 'hubcloud')]/@href"):
            links += _hubcloud_links(session, urljoin(url, mirror[0]))
        if durl := _first_alive(session, links, visited, _depth):
            return durl
    raise DirectDownloadLinkException("ERROR: File Not Found or Expired")


def linkshub(url, _visited=None, _depth=0):
    visited = _check_depth(url, _visited, _depth)
    host = (urlparse(url).hostname or "").lower()
    with CurlSession(impersonate="chrome") as session:
        res = session.get(url, timeout=40)
        candidates = []
        for href in _parse_html(res.text).xpath("//a/@href"):
            href = urljoin(url, href)
            parsed_href = urlparse(href)
            if parsed_href.scheme not in ("http", "https"):
                continue
            cand_host = (parsed_href.hostname or "").lower()
            if not cand_host or cand_host == host:
                continue
            if _label_matches(
                cand_host,
                ("drivehub", "hubdrive", "hubcloud", "gofile", "gdflix", "pixeldrain"),
            ) and href not in candidates:
                candidates.append(href)
        candidates.sort(key=lambda item: 1 if "drivehub" in item else 0)
        for candidate in candidates:
            try:
                if resolved := direct_link_generator(candidate, visited, _depth + 1):
                    return resolved
            except Exception:
                continue
    raise DirectDownloadLinkException("ERROR: No supported mirror found")


def drivehub(url):
    with CurlSession(impersonate="chrome") as session:
        res = session.get(url, timeout=40)
    if "cf-turnstile" in res.text or "verify you are human" in res.text:
        raise DirectDownloadLinkException(
            "ERROR: DriveHub requires human verification (Cloudflare Turnstile). "
            "Use the HubDrive/HubCloud mirror link for this file."
        )
    raise DirectDownloadLinkException("ERROR: Download link not found")


def hubcdn(url):
    with CurlSession(impersonate="chrome") as session:
        res = session.get(url, timeout=40)
        if not (match_ := search(r'var reurl\s*=\s*"([^"]+)"', res.text)):
            raise DirectDownloadLinkException("ERROR: Download link not found")
        target = match_.group(1).replace("\\/", "/")
        if token := parse_qs(urlparse(target).query).get("r"):
            try:
                target = b64decode(token[0] + "=" * (-len(token[0]) % 4)).decode()
            except Exception:
                pass
        final = (parse_qs(urlparse(target).query).get("link") or [target])[0]
        if "r2.dev" in final:
            raise DirectDownloadLinkException(
                "ERROR: HubCDN link requires a browser session "
                "(the storage URL returns 401 to download clients)."
            )
        probe = session.get(
            final,
            headers={"Range": "bytes=0-0"},
            timeout=30,
            stream=True,
        )
        status = probe.status_code
        probe.close()
        if status in (200, 206):
            return final
        raise DirectDownloadLinkException(
            "ERROR: HubCDN storage link is private or expired "
            f"(status={status})"
        )


def vikingfile(url):
    try:
        with CurlSession(impersonate="chrome") as session:
            res = session.get(url, timeout=40)
    except Exception as error:
        raise DirectDownloadLinkException(
            f"ERROR: VikingFile is unreachable from this server: {error}"
        )
    if "turnstile" in res.text.lower() or "cloudflarecallback" in res.text.lower():
        raise DirectDownloadLinkException(
            "ERROR: VikingFile requires human verification (Cloudflare Turnstile). "
            "Direct download is not available to the bot."
        )
    raise DirectDownloadLinkException("ERROR: Download link not found")


def gdflix(url, _visited=None, _depth=0):
    visited = _check_depth(url, _visited, _depth)
    with CurlSession(impersonate="chrome") as session:
        def via_reader(target, links_summary=False):
            try:
                res = session.get(
                    f"https://r.jina.ai/{target}",
                    headers=(
                        {"X-With-Links-Summary": "true"}
                        if links_summary
                        else {"X-Return-Format": "html"}
                    ),
                    timeout=90,
                )
                if res.status_code == 200 and len(res.text) > 500:
                    return res
            except Exception:
                pass
            return None

        def instant_links(tree, text):
            links = tree.xpath(
                "//a[contains(@href, 'instant') or contains(@href, 'instadl') "
                "or contains(translate(normalize-space(.), "
                "'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), "
                "'instant dl')]/@href"
            )
            if not links:
                links = [
                    href
                    for href in tree.xpath("//@href")
                    if "instadl" in href.lower() or "instant" in href.lower()
                ]
            if not links and (
                marker := search(
                    r'https?://[^"\'\s<>]*(?:instadl|instant)[^"\'\s<>]*',
                    text,
                    I,
                )
            ):
                links = [marker.group(0)]
            return links

        def usable_link(link):
            try:
                probe = session.get(
                    link,
                    headers={"Range": "bytes=0-0"},
                    timeout=30,
                    stream=True,
                )
                status = probe.status_code
                probe.close()
                return status in (200, 206)
            except Exception:
                return False

        def wfile_link():
            wfile_url = url.replace("/file/", "/wfile/", 1)
            page = session.get(wfile_url, timeout=40)
            if page.status_code != 200:
                page = via_reader(wfile_url) or page
            links = _parse_html(page.text).xpath(
                "//a[normalize-space(.)='Download']/@href"
            )
            for link in links:
                if usable_link(link):
                    return link
            return links[0] if links else None

        res = session.get(url, timeout=40)
        proxied = False
        if res.status_code != 200:
            if reader := via_reader(url):
                res = reader
                proxied = True
        tree = _parse_html(res.text)
        if "/pack/" in url:
            base = (tree.xpath("//meta[@property='og:url']/@content") or [""])[0]
            base_url = base or url
            details = {
                "contents": [],
                "title": sanitize_path_segment(
                    (tree.xpath("//title/text()") or [""])[0].split("|")[-1].strip(),
                    "gdflix",
                ),
                "total_size": 0,
            }
            for link in tree.xpath("//a[starts-with(@href, '/file/')]"):
                raw_text = " ".join(link.itertext()).strip()
                left, sep, right = raw_text.rpartition("[")
                name = left.strip() if sep else raw_text
                size_str = right.strip("] ") if sep else "0b"
                details["contents"].append(
                    {
                        "path": "",
                        "filename": sanitize_path_segment(name, "file"),
                        "url": gdflix(
                            urljoin(base_url, link.attrib["href"]),
                            visited,
                            _depth + 1,
                        ),
                    }
                )
                details["total_size"] += speed_string_to_bytes(size_str)
            if not details["contents"]:
                raise DirectDownloadLinkException("ERROR: No files found in pack")
            return details
        if wfile := wfile_link():
            return wfile
        instant = instant_links(tree, res.text)
        if not instant and not proxied:
            if reader := via_reader(url):
                res = reader
                tree = _parse_html(res.text)
                instant = instant_links(tree, res.text)
        if not instant:
            raise DirectDownloadLinkException(
                "ERROR: Instant DL link not found "
                f"(status={res.status_code}, url={url}, "
                f"len={len(res.text)}, "
                f"instadl_marker={'instadl' in res.text.lower()})"
            )
        res = session.get(instant[0], allow_redirects=False, timeout=40)
        loc = res.headers.get("location", "").strip()
        if not loc:
            if reader := via_reader(instant[0], links_summary=True):
                if match_ := search(r"Final URL:\s*(\S+)", reader.text):
                    loc = match_.group(1)
                elif match_ := search(r"https://fastdl[^\s)\]]+", reader.text):
                    loc = match_.group(1)
                elif match_ := search(
                    r"https://video-downloads\.googleusercontent\.com/[^\s)\]]+",
                    reader.text,
                ):
                    loc = match_.group(1)
        if not loc:
            raise DirectDownloadLinkException(
                f"ERROR: File Not Found or Expired (status={res.status_code})"
            )
        if durl := parse_qs(urlparse(loc).query).get("url"):
            return durl[0]
        return loc


def buzzheavier(url, _visited=None, _depth=0):
    """
    Generate a direct download link for buzzheavier URLs.
    @param link: URL from buzzheavier
    @return: Direct download link
    """
    visited = _check_depth(url, _visited, _depth)
    pattern = r"^https?://(?:buzzheavier\.com|bzzhr\.(?:co|to))/[a-zA-Z0-9]+$"
    if not match(pattern, url):
        raise DirectDownloadLinkException("ERROR: Invalid BuzzHeavier URL")

    def _bhscraper(session, target):
        if "/download" not in target:
            target += "/download"
        target = target.strip()
        try:
            response = session.get(target, allow_redirects=False, timeout=30)
            d_url = response.headers.get("location", "").strip()
            if not d_url:
                raise DirectDownloadLinkException("ERROR: No download link found")
            return d_url
        except DirectDownloadLinkException:
            raise
        except Exception as e:
            raise DirectDownloadLinkException(f"ERROR: {str(e)}") from e

    with CurlSession(impersonate="chrome") as session:
        response = session.get(url, timeout=30)
        tree = _parse_html(response.text)
        if link := tree.xpath("//a[contains(@hx-get, 'download')]"):
            hx_get = link[0].attrib.get("hx-get", "").strip()
            return _bhscraper(session, urljoin(url, hx_get))
        elif folders := tree.xpath("//tbody[@id='tbody']/tr"):
            details = {"contents": [], "title": "", "total_size": 0}
            for data in folders:
                try:
                    anchors = data.xpath(".//a")
                    if not anchors:
                        continue
                    filename = sanitize_path_segment(
                        (anchors[0].text or "").strip(), "file"
                    )
                    _id = anchors[0].attrib.get("href", "").strip()
                    size_nodes = data.xpath(".//td[@class='text-center']/text()")
                    size = size_nodes[0].strip() if size_nodes else "0b"
                    child_url = buzzheavier(urljoin(url, _id), visited, _depth + 1)
                    item = {
                        "path": "",
                        "filename": filename,
                        "url": child_url,
                    }
                    details["contents"].append(item)
                    details["total_size"] += speed_string_to_bytes(size)
                except Exception:
                    continue
            if not details["contents"]:
                raise DirectDownloadLinkException("ERROR: No download link found")
            title_nodes = tree.xpath("//span/text()")
            details["title"] = sanitize_path_segment(
                title_nodes[0].strip() if title_nodes else "buzzheavier", "buzzheavier"
            )
            return details
        else:
            raise DirectDownloadLinkException("ERROR: No download link found")


def fuckingfast_dl(url):
    """
    Generate a direct download link for fuckingfast.co URLs.
    @param url: URL from fuckingfast.co
    @return: Direct download link
    """
    url = url.strip()

    try:
        response = get(url, timeout=30)
        content = response.text
        pattern = r'window\.open\((["\'])(https://fuckingfast\.co/dl/[^"\']+)\1'
        if match := search(pattern, content):
            return match.group(2)
        else:
            raise DirectDownloadLinkException(
                "ERROR: Could not find download link in page"
            )
    except DirectDownloadLinkException:
        raise
    except Exception as e:
        raise DirectDownloadLinkException(f"ERROR: {str(e)}") from e


def lulacloud(url):
    """
    Generate a direct download link for www.lulacloud.com URLs.
    @param url: URL from www.lulacloud.com
    @return: Direct download link
    """
    try:
        res = post(url, headers={"Referer": url}, allow_redirects=False, timeout=30)
        return res.headers["location"]
    except Exception as e:
        raise DirectDownloadLinkException(f"ERROR: {str(e)}") from e


def devuploads(url):
    """
    Generate a direct download link for devuploads.com URLs.
    @param url: URL from devuploads.com
    @return: Direct download link
    """
    with Session() as session:
        res = session.get(url, timeout=30)
        html = _parse_html(res.text)
        if not html.xpath("//input[@name]"):
            raise DirectDownloadLinkException("ERROR: Unable to find link data")
        data = {i.get("name"): i.get("value") for i in html.xpath("//input[@name]")}
        res = session.post("https://gujjukhabar.in/", data=data, timeout=30)
        html = _parse_html(res.text)
        if not html.xpath("//input[@name]"):
            raise DirectDownloadLinkException("ERROR: Unable to find link data")
        data = {i.get("name"): i.get("value") for i in html.xpath("//input[@name]")}
        resp = session.get(
            "https://du2.devuploads.com/dlhash.php",
            headers={
                "Origin": "https://gujjukhabar.in",
                "Referer": "https://gujjukhabar.in/",
            },
            timeout=30,
        )
        if not resp.text:
            raise DirectDownloadLinkException("ERROR: Unable to find ipp value")
        data["ipp"] = resp.text.strip()
        if not data.get("rand"):
            raise DirectDownloadLinkException("ERROR: Unable to find rand value")
        randpost = session.post(
            "https://devuploads.com/token/token.php",
            data={"rand": data["rand"], "msg": ""},
            headers={
                "Origin": "https://gujjukhabar.in",
                "Referer": "https://gujjukhabar.in/",
            },
            timeout=30,
        )
        if not randpost or not randpost.text.strip():
            raise DirectDownloadLinkException("ERROR: Unable to find xd value")
        data["xd"] = randpost.text.strip()
        res = session.post(url, data=data, timeout=30)
        html = _parse_html(res.text)
        if not html.xpath("//input[@name='orilink']/@value"):
            raise DirectDownloadLinkException("ERROR: Unable to find Direct Link")
        direct_link = html.xpath("//input[@name='orilink']/@value")
        return direct_link[0]


def uploadhaven(url):
    """
    Generate a direct download link for uploadhaven.com URLs.
    @param url: URL from uploadhaven.com
    @return: Direct download link
    """
    try:
        res = get(url, headers={"Referer": "http://steamunlocked.net/"}, timeout=30)
        html = _parse_html(res.text)
        if not html.xpath('//form[@method="POST"]//input'):
            raise DirectDownloadLinkException("ERROR: Unable to find link data")
        data = {
            i.get("name"): i.get("value")
            for i in html.xpath('//form[@method="POST"]//input')
        }
        sleep(15)
        res = post(
            url, data=data, headers={"Referer": url}, cookies=res.cookies, timeout=30
        )
        html = _parse_html(res.text)
        if not html.xpath('//div[@class="alert alert-success mb-0"]//a'):
            raise DirectDownloadLinkException("ERROR: Unable to find link data")
        a = html.xpath('//div[@class="alert alert-success mb-0"]//a')[0]
        href = a.get("href")
        if not href:
            raise DirectDownloadLinkException("ERROR: Unable to find link data")
        return href
    except DirectDownloadLinkException:
        raise
    except Exception as e:
        raise DirectDownloadLinkException(f"ERROR: {str(e)}") from e


def mediafile(url):
    """
    Generate a direct download link for mediafile.cc URLs.
    @param url: URL from mediafile.cc
    @return: Direct download link
    """
    try:
        res = get(url, allow_redirects=True, timeout=30)
        match = search(r"href='([^']+)'", res.text)
        if not match:
            raise DirectDownloadLinkException("ERROR: Unable to find link data")
        download_url = match[1]
        sleep(60)
        res = get(download_url, headers={"Referer": url}, cookies=res.cookies, timeout=30)
        postvalue = search(r"showFileInformation\(([^;]+)\);", res.text)
        if not postvalue:
            raise DirectDownloadLinkException("ERROR: Unable to find post value")
        postid = postvalue[1].replace("(", "").replace(")", "").strip()
        response = post(
            "https://mediafile.cc/account/ajax/file_details",
            data={"u": postid, "p": "true"},
            headers={"X-Requested-With": "XMLHttpRequest"},
            timeout=30,
        )
        html = response.json()["html"]
        tokens = [
            i for i in findall(r'https://[^\s"\']+', html) if "download_token" in i
        ]
        if len(tokens) < 2:
            raise DirectDownloadLinkException("ERROR: Unable to find download token")
        return tokens[1]
    except DirectDownloadLinkException:
        raise
    except Exception as e:
        raise DirectDownloadLinkException(f"ERROR: {str(e)}") from e


def mediafire(url, session=None, _visited=None, _depth=0):
    visited = _check_depth(url, _visited, _depth)
    if "/folder/" in url:
        return mediafireFolder(url)
    url, _password = _split_password(url)
    if final_link := findall(
        r"https?:\/\/download\d+\.mediafire\.com\/\S+\/\S+\/\S+", url
    ):
        return final_link[0]

    def _repair_download(repair_url, sess):
        try:
            html = _parse_html(sess.get(repair_url, timeout=30).text)
            if new_link := html.xpath('//a[@id="continue-btn"]/@href'):
                return mediafire(
                    urljoin("https://mediafire.com/", new_link[0]),
                    _visited=visited,
                    _depth=_depth + 1,
                )
        except DirectDownloadLinkException:
            raise
        except Exception as e:
            raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}") from e
        raise DirectDownloadLinkException("ERROR: Repair download link not found")

    owns_session = session is None
    if owns_session:
        session = create_scraper()
        parsed_url = urlparse(url)
        url = f"{parsed_url.scheme}://{parsed_url.netloc}{parsed_url.path}"
    try:
        try:
            html = _parse_html(session.get(url, timeout=30).text)
        except DirectDownloadLinkException:
            raise
        except Exception as e:
            raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}") from e
        if error := html.xpath('//p[@class="notranslate"]/text()'):
            raise DirectDownloadLinkException(f"ERROR: {error[0]}")
        if html.xpath("//div[@class='passwordPrompt']"):
            if not _password:
                raise DirectDownloadLinkException(
                    f"ERROR: {PASSWORD_ERROR_MESSAGE}".format(url)
                )
            try:
                html = _parse_html(
                    session.post(url, data={"downloadp": _password}, timeout=30).text
                )
            except DirectDownloadLinkException:
                raise
            except Exception as e:
                raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}") from e
            if html.xpath("//div[@class='passwordPrompt']"):
                raise DirectDownloadLinkException("ERROR: Wrong password.")
        if not (final_link := html.xpath('//a[@aria-label="Download file"]/@href')):
            if repair_link := html.xpath("//a[@class='retry']/@href"):
                return _repair_download(urljoin(url, repair_link[0]), session)
            raise DirectDownloadLinkException(
                "ERROR: No links found in this page Try Again"
            )
        if final_link[0].startswith("//"):
            final_url = f"https://{final_link[0][2:]}"
            if _password:
                final_url += f"::{_password}"
            return mediafire(final_url, session, visited, _depth + 1)
        return final_link[0]
    finally:
        if owns_session:
            session.close()


def osdn(url):
    with create_scraper() as session:
        try:
            html = _parse_html(session.get(url, timeout=30).text)
        except DirectDownloadLinkException:
            raise
        except Exception as e:
            raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}") from e
        if not (direct_link := html.xpath('//a[@class="mirror_link"]/@href')):
            raise DirectDownloadLinkException("ERROR: Direct link not found")
        return urljoin("https://osdn.net", direct_link[0])


def yandex_disk(url: str) -> str:
    """Yandex.Disk direct link generator
    Based on https://github.com/wldhx/yadisk-direct"""
    try:
        link = findall(
            r"\b(https?://(?:yadi\.sk|disk\.yandex\.[a-z.]+)\S+)", url
        )[0][0]
    except IndexError as e:
        raise DirectDownloadLinkException("ERROR: No Yandex.Disk links found") from e
    api = "https://cloud-api.yandex.net/v1/disk/public/resources/download"
    try:
        data = get(api, params={"public_key": link}, timeout=30).json()
        return data["href"]
    except KeyError as e:
        raise DirectDownloadLinkException(
            "ERROR: File not found/Download limit reached"
        ) from e
    except Exception as e:
        raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}") from e


def github(url):
    """GitHub direct links generator"""
    try:
        findall(r"\bhttps?://.*github\.com.*releases\S+", url)[0]
    except IndexError as e:
        raise DirectDownloadLinkException("No GitHub Releases links found") from e
    with create_scraper() as session:
        _res = session.get(url, stream=True, allow_redirects=False, timeout=30)
        if "location" in _res.headers:
            return _res.headers["location"]
        raise DirectDownloadLinkException("ERROR: Can't extract the link")


def hxfile(url):
    if not ospath.isfile("hxfile.txt"):
        raise DirectDownloadLinkException("ERROR: hxfile.txt (cookies) Not Found!")
    try:
        jar = MozillaCookieJar()
        jar.load("hxfile.txt")
    except Exception as e:
        raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}") from e
    cookies = {cookie.name: cookie.value for cookie in jar}
    try:
        url = url.strip()
        if url.endswith(".html"):
            url = url[:-5]
        file_code = _extract_id(url)
        html = _parse_html(
            post(
                url,
                data={"op": "download2", "id": file_code},
                cookies=cookies,
                timeout=30,
            ).text
        )
    except DirectDownloadLinkException:
        raise
    except Exception as e:
        raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}") from e
    if direct_link := html.xpath("//a[@class='btn btn-dow']/@href"):
        header = [f"Referer: {url}"]
        return direct_link[0], header
    raise DirectDownloadLinkException("ERROR: Direct download link not found")


def onedrive(link):
    """Onedrive direct link generator
    By https://github.com/junedkh"""
    with create_scraper() as session:
        try:
            link = session.get(link, timeout=30).url
            parsed_link = urlparse(link)
            link_data = parse_qs(parsed_link.query)
        except Exception as e:
            raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}") from e
        if not link_data:
            raise DirectDownloadLinkException("ERROR: Unable to find link_data")
        folder_id = link_data.get("resid")
        if not folder_id:
            raise DirectDownloadLinkException("ERROR: folder id not found")
        folder_id = folder_id[0]
        authkey = link_data.get("authkey")
        if not authkey:
            raise DirectDownloadLinkException("ERROR: authkey not found")
        authkey = authkey[0]
        boundary = uuid4()
        headers = {"content-type": f"multipart/form-data;boundary={boundary}"}
        data = f"--{boundary}\r\nContent-Disposition: form-data;name=data\r\nPrefer: Migration=EnableRedirect;FailOnMigratedFiles\r\nX-HTTP-Method-Override: GET\r\nContent-Type: application/json\r\n\r\n--{boundary}--"
        try:
            resp = session.get(
                f"https://api.onedrive.com/v1.0/drives/{folder_id.split('!', 1)[0]}/items/{folder_id}",
                params={"$select": "id,@content.downloadUrl", "ump": "1", "authKey": authkey},
                headers=headers,
                data=data,
                timeout=30,
            ).json()
        except Exception as e:
            raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}") from e
    if "@content.downloadUrl" not in resp:
        raise DirectDownloadLinkException("ERROR: Direct link not found")
    return resp["@content.downloadUrl"]


def pixeldrain(url):
    try:
        code = _extract_id(url)
        response = get("https://cdn.pixeldrain.eu.cc/", allow_redirects=True, timeout=30)
        return response.url + code
    except Exception as e:
        raise DirectDownloadLinkException("ERROR: Direct link not found") from e


def streamtape(url):
    splitted_url = url.split("/")
    _id = splitted_url[4] if len(splitted_url) >= 6 else splitted_url[-1]
    try:
        html = _parse_html(get(url, timeout=30).text)
    except DirectDownloadLinkException:
        raise
    except Exception as e:
        raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}") from e
    script = html.xpath(
        "//script[contains(text(),'ideoooolink')]/text()"
    ) or html.xpath("//script[contains(text(),'ideoolink')]/text()")
    if not script:
        raise DirectDownloadLinkException("ERROR: requeries script not found")
    if not (link := findall(r"(&expires\S+)'", script[0])):
        raise DirectDownloadLinkException("ERROR: Download link not found")
    return f"https://streamtape.com/get_video?id={_id}{link[-1]}"


def racaty(url):
    with create_scraper() as session:
        try:
            url = session.get(url, timeout=30).url
            json_data = {"op": "download2", "id": _extract_id(url)}
            html = _parse_html(session.post(url, data=json_data, timeout=30).text)
        except DirectDownloadLinkException:
            raise
        except Exception as e:
            raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}") from e
    if direct_link := html.xpath("//a[@id='uniqueExpirylink']/@href"):
        return direct_link[0]
    else:
        raise DirectDownloadLinkException("ERROR: Direct link not found")


def fichier(link):
    """1Fichier direct link generator
    Based on https://github.com/Maujar
    """
    regex = r"^https?://(?:[\w-]+\.)?1fichier\.com/\?.+"
    gan = match(regex, link)
    if not gan:
        raise DirectDownloadLinkException("ERROR: The link you entered is wrong!")
    url, pswd = _split_password(link)
    with create_scraper() as session:
        try:
            if not pswd:
                req = session.post(url, timeout=30)
            else:
                req = session.post(url, data={"pass": pswd}, timeout=30)
        except Exception as e:
            raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}") from e
    if req.status_code == 404:
        raise DirectDownloadLinkException(
            "ERROR: File not found/The link you entered is wrong!"
        )
    html = _parse_html(req.text)
    if dl_url := html.xpath('//a[@class="ok btn-general btn-orange"]/@href'):
        return dl_url[0]
    if not (ct_warn := html.xpath('//div[@class="ct_warn"]')):
        raise DirectDownloadLinkException(
            "ERROR: Error trying to generate Direct Link from 1fichier!"
        )
    if len(ct_warn) == 3:
        str_2 = "".join(ct_warn[-1].itertext())
        if "you must wait" in str_2.lower():
            if numbers := [int(word) for word in str_2.split() if word.isdigit()]:
                raise DirectDownloadLinkException(
                    f"ERROR: 1fichier is on a limit. Please wait {numbers[0]} minute."
                )
            else:
                raise DirectDownloadLinkException(
                    "ERROR: 1fichier is on a limit. Please wait a few minutes/hour."
                )
        elif "protect access" in str_2.lower():
            raise DirectDownloadLinkException(
                f"ERROR:\n{PASSWORD_ERROR_MESSAGE.format(link)}"
            )
        else:
            raise DirectDownloadLinkException(
                "ERROR: Failed to generate Direct Link from 1fichier!"
            )
    elif len(ct_warn) == 4:
        str_1 = "".join(ct_warn[-2].itertext())
        str_3 = "".join(ct_warn[-1].itertext())
        if "you must wait" in str_1.lower():
            if numbers := [int(word) for word in str_1.split() if word.isdigit()]:
                raise DirectDownloadLinkException(
                    f"ERROR: 1fichier is on a limit. Please wait {numbers[0]} minute."
                )
            else:
                raise DirectDownloadLinkException(
                    "ERROR: 1fichier is on a limit. Please wait a few minutes/hour."
                )
        elif "bad password" in str_3.lower():
            raise DirectDownloadLinkException(
                "ERROR: The password you entered is wrong!"
            )
    raise DirectDownloadLinkException(
        "ERROR: Error trying to generate Direct Link from 1fichier!"
    )


def solidfiles(url):
    """Solidfiles direct link generator
    Based on https://github.com/Xonshiz/SolidFiles-Downloader
    By https://github.com/Jusidama18"""
    with create_scraper() as session:
        try:
            headers = {
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_9_4) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/36.0.1985.125 Safari/537.36"
            }
            pageSource = session.get(url, headers=headers, timeout=30).text
            mainOptions = str(
                search(r"viewerOptions\'\,\ (.*?)\)\;", pageSource).group(1)
            )
            return loads(mainOptions)["downloadUrl"]
        except Exception as e:
            raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}") from e


def krakenfiles(url):
    with Session() as session:
        try:
            _res = session.get(url, timeout=30)
        except Exception as e:
            raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}") from e
        html = _parse_html(_res.text)
        if post_url := html.xpath('//form[@id="dl-form"]/@action'):
            post_url = urljoin("https://krakenfiles.com", post_url[0])
        else:
            raise DirectDownloadLinkException("ERROR: Unable to find post link.")
        if token := html.xpath('//input[@id="dl-token"]/@value'):
            data = {"token": token[0]}
        else:
            raise DirectDownloadLinkException("ERROR: Unable to find token for post.")
        try:
            _json = session.post(post_url, data=data, timeout=30).json()
        except Exception as e:
            raise DirectDownloadLinkException(
                f"ERROR: {e.__class__.__name__} While send post request"
            ) from e
    if _json.get("status") != "ok" or not _json.get("url"):
        raise DirectDownloadLinkException(
            "ERROR: Unable to find download after post request"
        )
    return _json["url"]


def uploadee(url):
    with create_scraper() as session:
        try:
            html = _parse_html(session.get(url, timeout=30).text)
        except DirectDownloadLinkException:
            raise
        except Exception as e:
            raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}") from e
    if link := html.xpath("//a[@id='d_l']/@href"):
        return link[0]
    else:
        raise DirectDownloadLinkException("ERROR: Direct Link not found")


def terabox(url):
    if "/file/" in url:
        return url

    COOKIE_DOMAINS = (
        "terabox",
        "1024tera",
        "freeterabox",
        "nephobox",
        "4funbox",
        "mirrobox",
        "momerybox",
        "gibibox",
        "goaibox",
        "teraboxapp",
        "terasharelink",
        "teraboxlink",
        "teraboxshare",
        "terafileshare",
    )
    API_PARAMS = {
        "app_id": "250528",
        "web": "1",
        "channel": "dubox",
        "clienttype": "0",
    }

    def __load_cookies():
        cfile = next(
            (f for f in ("terabox.txt", "cookies.txt") if ospath.isfile(f)), None
        )
        if not cfile:
            return None
        cookies = {}
        try:
            with open(cfile) as f:
                for line in f:
                    line = line.rstrip("\r\n")
                    if line.startswith("#HttpOnly_"):
                        line = line[len("#HttpOnly_") :]
                    if not line or line.startswith("#"):
                        continue
                    parts = line.split("\t")
                    if len(parts) < 7:
                        continue
                    if any(k in parts[0].lower() for k in COOKIE_DOMAINS):
                        cookies[parts[5]] = parts[6]
        except Exception:
            return None
        if not cookies.get("BDUSS") and not cookies.get("ndus"):
            return None
        return cookies

    def __parse_share(share_url):
        parsed = urlparse(share_url)
        qs = parse_qs(parsed.query)
        password = (qs.get("pwd") or [""])[0]
        surl = ""
        if "surl" in qs:
            surl = qs["surl"][0]
        elif "/s/" in parsed.path:
            surl = parsed.path.split("/s/", 1)[1].split("/", 1)[0]
        if surl.startswith("1"):
            surl = surl[1:]
        if not surl:
            raise DirectDownloadLinkException(
                "ERROR: Could not parse Terabox share URL"
            )
        return surl, password

    def __bootstrap(session, surl, password):
        try:
            resp = session.get(
                f"https://www.terabox.com/sharing/link?surl={surl}",
                timeout=30,
                allow_redirects=True,
            )
        except Exception as e:
            raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}") from e
        html_text = resp.text
        m = search(r"fn%28%22([0-9A-F]+)%22%29", html_text) or search(
            r'fn\("([0-9A-F]+)"\)', html_text
        )
        if not m:
            raise DirectDownloadLinkException(
                "ERROR: jsToken not found (login expired?)"
            )
        js_token = m.group(1)
        pcf = search(r'pcftoken["\']?\s*[:=]\s*["\']([0-9a-f]+)', html_text)
        pcftoken = pcf[1] if pcf else "0"
        if password:
            try:
                v = session.post(
                    f"https://{resp.url.split('/')[2]}/share/verify",
                    params={**API_PARAMS, "surl": surl},
                    data={"pwd": password},
                    timeout=30,
                ).json()
                if v.get("errno") != 0:
                    raise DirectDownloadLinkException(
                        f"ERROR: Share password verification failed "
                        f"(errno={v.get('errno')})"
                    )
            except DirectDownloadLinkException:
                raise
            except Exception as e:
                raise DirectDownloadLinkException(
                    f"ERROR: {e.__class__.__name__}"
                ) from e
        return js_token, pcftoken

    def __share_list(
        session, surl, js_token, pcftoken, *, dir_path=None, root=False, page=1, num=200
    ):
        params = {
            **API_PARAMS,
            "jsToken": js_token,
            "pcftoken": pcftoken,
            "shorturl": surl,
            "page": str(page),
            "num": str(num),
            "by": "name",
            "order": "asc",
            "scene": "",
        }
        if root:
            params["root"] = "1"
        if dir_path is not None:
            params["dir"] = dir_path
        try:
            data = session.get(
                "https://dm.terabox.com/share/list",
                params=params,
                timeout=30,
            ).json()
        except Exception as e:
            raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}") from e
        if data.get("errno") not in (0, None):
            raise DirectDownloadLinkException(
                f"ERROR: share/list errno={data.get('errno')}"
            )
        return data

    def __shorturlinfo(session, surl, js_token):
        try:
            data = session.get(
                "https://www.terabox.com/api/shorturlinfo",
                params={
                    **API_PARAMS,
                    "jsToken": js_token,
                    "shorturl": f"1{surl}",
                    "root": "1",
                    "page": "1",
                    "num": "20",
                },
                timeout=30,
            ).json()
        except Exception as e:
            raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}") from e
        if data.get("errno") not in (0, None):
            raise DirectDownloadLinkException(
                f"ERROR: shorturlinfo errno={data.get('errno')}"
            )
        return data

    def __resolve_dlinks(session, js_token, meta, fs_ids):
        out = {}
        for fid in fs_ids:
            try:
                data = session.post(
                    "https://www.terabox.com/share/download",
                    params={
                        **API_PARAMS,
                        "jsToken": js_token,
                        "sign": meta["sign"],
                        "timestamp": str(meta["timestamp"]),
                    },
                    data={
                        "shareid": str(meta["shareid"]),
                        "uk": str(meta["uk"]),
                        "product": "share",
                        "fid_list": f"[{str(fid)}]",
                        "primaryid": str(meta["shareid"]),
                        "type": "nolimit",
                    },
                    timeout=30,
                ).json()
            except Exception as e:
                raise DirectDownloadLinkException(
                    f"ERROR: {e.__class__.__name__}"
                ) from e
            if data.get("errno") not in (0, None):
                raise DirectDownloadLinkException(
                    f"ERROR: share/download errno={data.get('errno')}"
                )
            if data.get("dlink"):
                out[fid] = data["dlink"]
            sleep(0.3)
        return out

    def __crawl_with_cookies(cookies):
        surl, password = __parse_share(url)
        with Session() as session:
            session.cookies.update(cookies)
            session.headers.update(
                {
                    "User-Agent": user_agent,
                    "Accept": "application/json, text/plain, */*",
                    "Accept-Language": "en-US,en;q=0.9",
                    "Referer": f"https://www.terabox.com/sharing/link?surl={surl}",
                }
            )
            js_token, pcftoken = __bootstrap(session, surl, password)
            info = __shorturlinfo(session, surl, js_token)
            meta = {
                "sign": info.get("sign", ""),
                "timestamp": info.get("timestamp", ""),
                "shareid": info.get("shareid") or info.get("share_id"),
                "uk": info.get("uk"),
            }
            details = {"contents": [], "title": "", "total_size": 0}
            pending = []
            base = {"dir": ""}

            def __walk(dir_path=None, root=False):
                page = 1
                while True:
                    data = __share_list(
                        session,
                        surl,
                        js_token,
                        pcftoken,
                        dir_path=dir_path,
                        root=root,
                        page=page,
                        num=200,
                    )
                    if root and page == 1 and not details["title"]:
                        base["dir"] = (data.get("title") or "").rstrip("/")
                        details["title"] = sanitize_path_segment(
                            ospath.basename(base["dir"]) or surl, surl
                        )
                    items = data.get("list") or []
                    if not items:
                        break
                    for it in items:
                        if int(it.get("isdir") or 0):
                            __walk(dir_path=it["path"])
                        else:
                            parent = ospath.dirname(it.get("path", "")).rstrip("/")
                            if base["dir"] and (
                                parent == base["dir"]
                                or parent.startswith(base["dir"] + "/")
                            ):
                                parent = parent[len(base["dir"]) :]
                            entry = {
                                "path": sanitize_relative_dir(parent),
                                "filename": sanitize_path_segment(
                                    it.get("server_filename"), "file"
                                ),
                                "url": it.get("dlink", ""),
                            }
                            details["contents"].append(entry)
                            details["total_size"] += int(it.get("size") or 0)
                            if not entry["url"]:
                                pending.append(
                                    (int(it["fs_id"]), len(details["contents"]) - 1)
                                )
                    if len(items) < 200:
                        break
                    page += 1
                    sleep(0.3)

            __walk(root=True)

            if pending:
                resolved = __resolve_dlinks(
                    session, js_token, meta, [fid for fid, _ in pending]
                )
                for fid, idx in pending:
                    if fid in resolved:
                        details["contents"][idx]["url"] = resolved[fid]
                missing = [
                    details["contents"][idx]["filename"]
                    for fid, idx in pending
                    if fid not in resolved
                ]
                if missing:
                    raise DirectDownloadLinkException(
                        f"ERROR: failed to resolve dlink for {len(missing)} "
                        f"file(s); first: {missing[0]}"
                    )

        if not details["contents"]:
            raise DirectDownloadLinkException("ERROR: Empty share or invalid cookies")
        if not details["title"]:
            details["title"] = details["contents"][0]["filename"]

        cookie_header = "; ".join(f"{k}={v}" for k, v in cookies.items())
        details["header"] = [
            f"Cookie: {cookie_header}",
            f"User-Agent: {user_agent}",
            "Referer: https://www.terabox.com/",
        ]
        if len(details["contents"]) == 1:
            return details["contents"][0]["url"], details["header"]
        return details

    cookies = __load_cookies()
    if not cookies:
        raise DirectDownloadLinkException(
            "ERROR: Terabox needs login cookies. Export your terabox.com "
            "cookies (netscape format, must contain ndus) into terabox.txt"
        )
    return __crawl_with_cookies(cookies)


def filepress(url):
    try:
        url = get(f"https://filebee.xyz/file/{_extract_id(url)}", timeout=30).url
        raw = urlparse(url)
        json_data = {
            "id": raw.path.split("/")[-1],
            "method": "publicDownlaod",
        }
        api = f"{raw.scheme}://{raw.hostname}/api/file/downlaod/"
        res2 = post(
            api,
            headers={"Referer": f"{raw.scheme}://{raw.hostname}"},
            json=json_data,
            timeout=30,
        ).json()
        json_data2 = {
            "id": res2["data"],
            "method": "publicDownlaod",
        }
        api2 = f"{raw.scheme}://{raw.hostname}/api/file/downlaod2/"
        res = post(
            api2,
            headers={"Referer": f"{raw.scheme}://{raw.hostname}"},
            json=json_data2,
            timeout=30,
        ).json()
    except Exception as e:
        raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}") from e

    if "data" not in res:
        raise DirectDownloadLinkException(
            f"ERROR: {res.get('statusText', 'Unknown error')}"
        )
    return f"https://drive.google.com/uc?id={res['data']}&export=download"


def sharer_scraper(url):
    with create_scraper() as session:
        try:
            url = session.get(url, timeout=30).url
            raw = urlparse(url)
            header = {
                "User-Agent": "Mozilla/5.0 (Windows; U; Windows NT 5.1; en-US) AppleWebKit/534.10 (KHTML, like Gecko) Chrome/7.0.548.0 Safari/534.10"
            }
            res = session.get(url, headers=header, timeout=30)
        except Exception as e:
            raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}") from e
        key = findall(r'"key",\s+"(.*?)"', res.text)
        if not key:
            raise DirectDownloadLinkException("ERROR: Key not found!")
        key = key[0]
        if not _parse_html(res.text).xpath("//button[@id='drc']"):
            raise DirectDownloadLinkException(
                "ERROR: This link don't have direct download button"
            )
        boundary = uuid4()
        headers = {
            "Content-Type": f"multipart/form-data; boundary=----WebKitFormBoundary{boundary}",
            "x-token": raw.hostname,
            "User-Agent": "Mozilla/5.0 (Windows; U; Windows NT 5.1; en-US) AppleWebKit/534.10 (KHTML, like Gecko) Chrome/7.0.548.0 Safari/534.10",
        }

        data = (
            f'------WebKitFormBoundary{boundary}\r\nContent-Disposition: form-data; name="action"\r\n\r\ndirect\r\n'
            f'------WebKitFormBoundary{boundary}\r\nContent-Disposition: form-data; name="key"\r\n\r\n{key}\r\n'
            f'------WebKitFormBoundary{boundary}\r\nContent-Disposition: form-data; name="action_token"\r\n\r\n\r\n'
            f"------WebKitFormBoundary{boundary}--\r\n"
        )
        try:
            res = session.post(
                url, cookies=res.cookies, headers=headers, data=data, timeout=30
            ).json()
        except Exception as e:
            raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}") from e
        if "url" not in res:
            raise DirectDownloadLinkException(
                "ERROR: Drive Link not found, Try in your browser"
            )
        if (
            "drive.google.com" in res["url"]
            or "drive.usercontent.google.com" in res["url"]
        ):
            return res["url"]
        try:
            res = session.get(res["url"], timeout=30)
        except Exception as e:
            raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}") from e
        if (
            drive_link := _parse_html(res.text).xpath(
                "//a[contains(@class,'btn')]/@href"
            )
        ) and (
            "drive.google.com" in drive_link[0]
            or "drive.usercontent.google.com" in drive_link[0]
        ):
            return drive_link[0]
        raise DirectDownloadLinkException(
            "ERROR: Drive Link not found, Try in your browser"
        )


def wetransfer(url):
    with create_scraper() as session:
        try:
            url = session.get(url, timeout=30).url
            splited_url = url.rstrip("/").split("/")
            if len(splited_url) < 2:
                raise DirectDownloadLinkException("ERROR: Invalid WeTransfer URL")
            json_data = {"security_hash": splited_url[-1], "intent": "entire_transfer"}
            res = session.post(
                f"https://wetransfer.com/api/v4/transfers/{splited_url[-2]}/download",
                json=json_data,
                timeout=30,
            ).json()
        except DirectDownloadLinkException:
            raise
        except Exception as e:
            raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}") from e
    if "direct_link" in res:
        return res["direct_link"]
    elif "message" in res:
        raise DirectDownloadLinkException(f"ERROR: {res['message']}")
    elif "error" in res:
        raise DirectDownloadLinkException(f"ERROR: {res['error']}")
    else:
        raise DirectDownloadLinkException("ERROR: cannot find direct link")


def akmfiles(url):
    with create_scraper() as session:
        try:
            html = _parse_html(
                session.post(
                    url,
                    data={"op": "download2", "id": _extract_id(url)},
                    timeout=30,
                ).text
            )
        except DirectDownloadLinkException:
            raise
        except Exception as e:
            raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}") from e
    if direct_link := html.xpath("//a[contains(@class,'btn btn-dow')]/@href"):
        return direct_link[0]
    else:
        raise DirectDownloadLinkException("ERROR: Direct link not found")


def shrdsk(url):
    with create_scraper() as session:
        try:
            _json = session.get(
                "https://us-central1-affiliate2apk.cloudfunctions.net/get_data",
                params={"shortid": _extract_id(url)},
                timeout=30,
            ).json()
        except Exception as e:
            raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}") from e
        if "download_data" not in _json:
            raise DirectDownloadLinkException("ERROR: Download data not found")
        try:
            _res = session.get(
                f"https://shrdsk.me/download/{_json['download_data']}",
                allow_redirects=False,
                timeout=30,
            )
            if "Location" in _res.headers:
                return _res.headers["Location"]
        except Exception as e:
            raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}") from e
    raise DirectDownloadLinkException("ERROR: cannot find direct link in headers")


def linkBox(url: str):
    parsed_url = urlparse(url)
    try:
        shareToken = parsed_url.path.rstrip("/").split("/")[-1]
    except Exception:
        raise DirectDownloadLinkException("ERROR: invalid URL")

    details = {"contents": [], "title": "", "total_size": 0}

    def __singleItem(session, itemId):
        try:
            _json = session.get(
                "https://www.linkbox.to/api/file/detail",
                params={"itemId": itemId},
                timeout=30,
            ).json()
        except Exception as e:
            raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}") from e
        data = _json.get("data")
        if not data:
            if "msg" in _json:
                raise DirectDownloadLinkException(f"ERROR: {_json['msg']}")
            raise DirectDownloadLinkException("ERROR: data not found")
        itemInfo = data.get("itemInfo")
        if not itemInfo:
            raise DirectDownloadLinkException("ERROR: itemInfo not found")
        filename = itemInfo["name"]
        sub_type = itemInfo.get("sub_type")
        if sub_type and not filename.strip().endswith(sub_type):
            filename += f".{sub_type}"
        filename = sanitize_path_segment(filename, "file")
        if not details["title"]:
            details["title"] = filename
        item = {
            "path": "",
            "filename": filename,
            "url": itemInfo["url"],
        }
        if "size" in itemInfo:
            size = itemInfo["size"]
            if isinstance(size, str) and size.isdigit():
                size = float(size)
            details["total_size"] += size
        details["contents"].append(item)

    def __fetch_links(session, _id=0, folderPath=""):
        params = {
            "shareToken": shareToken,
            "pageSize": 1000,
            "pid": _id,
        }
        try:
            _json = session.get(
                "https://www.linkbox.to/api/file/share_out_list",
                params=params,
                timeout=30,
            ).json()
        except Exception as e:
            raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}") from e
        data = _json.get("data")
        if not data:
            if "msg" in _json:
                raise DirectDownloadLinkException(f"ERROR: {_json['msg']}")
            raise DirectDownloadLinkException("ERROR: data not found")
        if data.get("shareType") == "singleItem":
            if "itemId" not in data:
                raise DirectDownloadLinkException("ERROR: itemId not found")
            return __singleItem(session, data["itemId"])
        if not details["title"]:
            details["title"] = sanitize_path_segment(data.get("dirName"), "linkbox")
        contents = data.get("list")
        if not contents:
            return None
        for content in contents:
            if content["type"] == "dir" and "url" not in content:
                safe_dir = sanitize_path_segment(content.get("name"), "folder")
                base = folderPath or details["title"]
                newFolderPath = sanitize_relative_dir(f"{base}/{safe_dir}")
                __fetch_links(session, content["id"], newFolderPath)
            elif "url" in content:
                if not folderPath:
                    folderPath = details["title"]
                filename = content["name"]
                if (
                    sub_type := content.get("sub_type")
                ) and not filename.strip().endswith(sub_type):
                    filename += f".{sub_type}"
                item = {
                    "path": sanitize_relative_dir(folderPath),
                    "filename": sanitize_path_segment(filename, "file"),
                    "url": content["url"],
                }
                if "size" in content:
                    size = content["size"]
                    if isinstance(size, str) and size.isdigit():
                        size = float(size)
                    details["total_size"] += size
                details["contents"].append(item)

    with Session() as session:
        __fetch_links(session)
    return details


@lru_cache(1)
def _gofile_salt(_slot):
    try:
        js = get("https://gofile.io/js/wt.obf.js", timeout=15).text
        js = sub(r"\\x([0-9a-f]{2})", lambda m: chr(int(m[1], 16)), js)
        if salt := search(r"'([0-9a-f]{14})'", js[js.index("generateWT") :]):
            return salt[1]
    except Exception:
        pass
    return "12af056dacea0b"


def gofile(url):
    try:
        url, raw_password = _split_password(url)
        _password = (
            sha256(raw_password.encode("utf-8")).hexdigest() if raw_password else ""
        )
        _id = _extract_id(url)
    except Exception as e:
        raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}")

    def __add_content_item(node, folderPath, details):
        if not folderPath:
            folderPath = details["title"]
        item = {
            "path": sanitize_relative_dir(folderPath),
            "filename": sanitize_path_segment(node.get("name"), "file"),
            "url": node["link"],
        }
        if "size" in node:
            size = node["size"]
            if isinstance(size, str) and size.isdigit():
                size = float(size)
            details["total_size"] += size
        details["contents"].append(item)
        return folderPath

    def __get_token(session):
        headers = {
            "User-Agent": user_agent,
            "Accept-Encoding": "gzip, deflate",
            "Accept": "*/*",
            "Connection": "keep-alive",
        }
        __url = "https://api.gofile.io/accounts"
        __res = session.post(__url, headers=headers, timeout=30).json()
        if __res.get("status") != "ok":
            raise DirectDownloadLinkException("ERROR: Failed to get token.")
        return __res["data"]["token"]

    def __fetch_links(session, _id, folderPath=""):
        _url = f"https://api.gofile.io/contents/{_id}?cache=true"
        time_slot = int(time()) // 14400
        raw = f"{user_agent}::en-US::{token}::{time_slot}::{_gofile_salt(time_slot)}"
        wt = sha256(raw.encode()).hexdigest()
        headers = {
            "User-Agent": user_agent,
            "Accept-Encoding": "gzip, deflate",
            "Accept": "*/*",
            "Connection": "keep-alive",
            "Authorization": f"Bearer {token}",
            "X-Website-Token": wt,
            "X-BL": "en-US",
        }
        if _password:
            _url += f"&password={_password}"
        try:
            _json = session.get(_url, headers=headers, timeout=30).json()
        except Exception as e:
            raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}")
        status = _json.get("status", "")
        if status == "error-passwordRequired":
            raise DirectDownloadLinkException(
                f"ERROR:\n{PASSWORD_ERROR_MESSAGE.format(url)}"
            )
        if status == "error-passwordWrong":
            raise DirectDownloadLinkException("ERROR: This password is wrong !")
        if status == "error-notFound":
            raise DirectDownloadLinkException(
                "ERROR: File not found on gofile's server"
            )
        if status == "error-notPublic":
            raise DirectDownloadLinkException("ERROR: This folder is not public")
        if status != "ok":
            raise DirectDownloadLinkException(
                f"ERROR: Gofile returned unexpected status: {status}"
            )

        data = _json["data"]

        if not details["title"]:
            details["title"] = sanitize_path_segment(
                data["name"] if data["type"] == "folder" else _id, _id
            )

        if "children" not in data:
            __add_content_item(data, folderPath, details)
            return

        for content in data["children"].values():
            if content["type"] == "folder":
                if not content.get("public", True):
                    continue
                base = folderPath if folderPath else details["title"]
                safe_dir = sanitize_path_segment(content.get("name"), "folder")
                newFolderPath = sanitize_relative_dir(f"{base}/{safe_dir}")
                __fetch_links(session, content["id"], newFolderPath)
            else:
                folderPath = __add_content_item(content, folderPath, details)

    details = {"contents": [], "title": "", "total_size": 0}
    with Session() as session:
        try:
            token = __get_token(session)
        except DirectDownloadLinkException:
            raise
        except Exception as e:
            raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}")
        details["header"] = [f"Cookie: accountToken={token}"]
        try:
            __fetch_links(session, _id)
        except DirectDownloadLinkException:
            raise
        except Exception as e:
            raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}: {e}")

    if len(details["contents"]) == 1:
        return (details["contents"][0]["url"], details["header"])
    return details


def mediafireFolder(url):
    url, _password = _split_password(url)
    try:
        raw = url.split("/", 4)[-1]
        folderkey = raw.split("/", 1)[0]
        folderkey = folderkey.split(",")
    except Exception:
        raise DirectDownloadLinkException("ERROR: Could not parse ")
    if len(folderkey) == 1:
        folderkey = folderkey[0]
    details = {"contents": [], "title": "", "total_size": 0, "header": ""}

    base_session = create_scraper()
    adapter = HTTPAdapter(
        max_retries=Retry(total=10, read=10, connect=10, backoff_factor=0.3)
    )
    base_session.mount("http://", adapter)
    base_session.mount("https://", adapter)
    session = create_scraper(
        browser={"browser": "firefox", "platform": "windows", "mobile": False},
        delay=10,
        sess=base_session,
    )
    folder_infos = []

    def __get_info(folderkey):
        try:
            if isinstance(folderkey, list):
                folderkey = ",".join(folderkey)
            _json = session.post(
                "https://www.mediafire.com/api/1.5/folder/get_info.php",
                data={
                    "recursive": "yes",
                    "folder_key": folderkey,
                    "response_format": "json",
                },
                timeout=30,
            ).json()
        except Exception as e:
            raise DirectDownloadLinkException(
                f"ERROR: {e.__class__.__name__} While getting info"
            )
        _res = _json["response"]
        if "folder_infos" in _res:
            folder_infos.extend(_res["folder_infos"])
        elif "folder_info" in _res:
            folder_infos.append(_res["folder_info"])
        elif "message" in _res:
            raise DirectDownloadLinkException(f"ERROR: {_res['message']}")
        else:
            raise DirectDownloadLinkException("ERROR: something went wrong!")

    def __scraper(item_url):
        parsed_url = urlparse(item_url)
        item_url = f"{parsed_url.scheme}://{parsed_url.netloc}{parsed_url.path}"
        with create_scraper() as item_session:
            try:
                html = _parse_html(item_session.get(item_url, timeout=30).text)
            except Exception:
                return None
            if html.xpath("//div[@class='passwordPrompt']"):
                if not _password:
                    raise DirectDownloadLinkException(
                        f"ERROR: {PASSWORD_ERROR_MESSAGE}".format(item_url)
                    )
                try:
                    html = _parse_html(
                        item_session.post(
                            item_url, data={"downloadp": _password}, timeout=30
                        ).text
                    )
                except Exception:
                    return None
                if html.xpath("//div[@class='passwordPrompt']"):
                    return None
        try:
            return __decode_url(html)
        except Exception:
            return None

    def __decode_url(html):
        enc_url = html.xpath('//a[@id="downloadButton"]')
        if enc_url:
            final_link = enc_url[0].attrib.get("href") or ""
            scrambled = enc_url[0].attrib.get("data-scrambled-url")
            if scrambled:
                try:
                    return b64decode(scrambled).decode("utf-8")
                except Exception:
                    return None
            elif final_link.startswith("http"):
                return final_link
            elif final_link.startswith("//"):
                return __scraper(f"https:{final_link}")
            else:
                return None
        return None

    def __get_content(folderKey, folderPath="", content_type="folders"):
        try:
            params = {
                "content_type": content_type,
                "folder_key": folderKey,
                "response_format": "json",
            }
            _json = session.get(
                "https://www.mediafire.com/api/1.5/folder/get_content.php",
                params=params,
                timeout=30,
            ).json()
        except Exception as e:
            raise DirectDownloadLinkException(
                f"ERROR: {e.__class__.__name__} While getting content"
            )
        _res = _json["response"]
        if "message" in _res:
            raise DirectDownloadLinkException(f"ERROR: {_res['message']}")
        _folder_content = _res["folder_content"]
        if content_type == "folders":
            folders = _folder_content["folders"]
            for folder in folders:
                safe_dir = sanitize_path_segment(folder.get("name"), "folder")
                newFolderPath = sanitize_relative_dir(
                    f"{folderPath}/{safe_dir}" if folderPath else safe_dir
                )
                __get_content(folder["folderkey"], newFolderPath)
            __get_content(folderKey, folderPath, "files")
        else:
            files = _folder_content["files"]
            for file in files:
                item = {}
                if not (_url := __scraper(file["links"]["normal_download"])):
                    continue
                item["filename"] = sanitize_path_segment(file.get("filename"), "file")
                if not folderPath:
                    folderPath = details["title"]
                item["path"] = sanitize_relative_dir(folderPath)
                item["url"] = _url
                if "size" in file:
                    size = file["size"]
                    if isinstance(size, str) and size.isdigit():
                        size = float(size)
                    details["total_size"] += size
                details["contents"].append(item)

    try:
        try:
            __get_info(folderkey)
        except DirectDownloadLinkException:
            raise
        except Exception as e:
            raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}: {e}")
        if not folder_infos:
            raise DirectDownloadLinkException("ERROR: Folder info not found")
        details["title"] = sanitize_path_segment(
            folder_infos[0].get("name"), "mediafire"
        )
        try:
            for folder in folder_infos:
                __get_content(
                    folder["folderkey"],
                    sanitize_path_segment(folder.get("name"), "folder"),
                )
        except DirectDownloadLinkException:
            raise
        except Exception as e:
            raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}: {e}")
    finally:
        session.close()
    if len(details["contents"]) == 1:
        headers = [details["header"]] if details["header"] else []
        return (details["contents"][0]["url"], headers)
    return details


def cf_bypass(url):
    "DO NOT ABUSE THIS"
    try:
        data = {"cmd": "request.get", "url": url, "maxTimeout": 60000}
        _json = post(
            "https://cf.jmdkh.eu.org/v1",
            headers={"Content-Type": "application/json"},
            json=data,
            timeout=65,
        ).json()
        if _json["status"] == "ok":
            return _json["solution"]["response"]
    except Exception:
        pass
    raise DirectDownloadLinkException("ERROR: Con't bypass cloudflare")


def send_cm_file(url, file_id=None):
    url, _password = _split_password(url)
    _passwordNeed = False
    with create_scraper() as session:
        if file_id is None:
            try:
                html = _parse_html(session.get(url, timeout=30).text)
            except DirectDownloadLinkException:
                raise
            except Exception as e:
                raise DirectDownloadLinkException(
                    f"ERROR: {e.__class__.__name__}"
                ) from e
            if html.xpath("//input[@name='password']"):
                _passwordNeed = True
            if not (file_ids := html.xpath("//input[@name='id']/@value")):
                raise DirectDownloadLinkException("ERROR: file_id not found")
            file_id = file_ids[0]
        try:
            data = {"op": "download2", "id": file_id}
            if _password and _passwordNeed:
                data["password"] = _password
            _res = session.post(
                "https://send.cm/", data=data, allow_redirects=False, timeout=30
            )
            if "Location" in _res.headers:
                return (_res.headers["Location"], ["Referer: https://send.cm/"])
        except Exception as e:
            raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}") from e
        if _passwordNeed:
            raise DirectDownloadLinkException(
                f"ERROR:\n{PASSWORD_ERROR_MESSAGE.format(url)}"
            )
        raise DirectDownloadLinkException("ERROR: Direct link not found")


def send_cm(url):
    if "/d/" in url:
        return send_cm_file(url)
    elif "/s/" not in url:
        base_url, _ = _split_password(url)
        file_id = _extract_id(base_url)
        return send_cm_file(url, file_id)
    splitted_url = url.split("/")
    details = {
        "contents": [],
        "title": "",
        "total_size": 0,
        "header": ["Referer: https://send.cm/"],
    }
    if len(splitted_url) == 5:
        url += "/"
        splitted_url = url.split("/")
    if len(splitted_url) >= 7:
        details["title"] = sanitize_path_segment(splitted_url[5], "send_cm")
    else:
        details["title"] = sanitize_path_segment(splitted_url[-1], "send_cm")

    def __collectFolders(html):
        folders = []
        folders_urls = html.xpath("//h6/a/@href")
        folders_names = html.xpath("//h6/a/text()")
        for folders_url, folders_name in zip(folders_urls, folders_names):
            folders.append(
                {
                    "folder_link": folders_url.strip(),
                    "folder_name": sanitize_path_segment(folders_name.strip(), "folder"),
                }
            )
        return folders

    def __getFile_link(session, file_id):
        try:
            _res = session.post(
                "https://send.cm/",
                data={"op": "download2", "id": file_id},
                allow_redirects=False,
                timeout=30,
            )
            if "Location" in _res.headers:
                return _res.headers["Location"]
        except Exception:
            pass

    def __getFiles(html):
        files = []
        hrefs = html.xpath('//tr[@class="selectable"]//a/@href')
        file_names = html.xpath('//tr[@class="selectable"]//a/text()')
        sizes = html.xpath('//tr[@class="selectable"]//span/text()')
        for href, file_name, size_text in zip(hrefs, file_names, sizes):
            files.append(
                {
                    "file_id": href.split("/")[-1],
                    "file_name": sanitize_path_segment(file_name.strip(), "file"),
                    "size": speed_string_to_bytes(size_text.strip()),
                }
            )
        return files

    def __writeContents(session, html_text, folderPath=""):
        folders = __collectFolders(html_text)
        for folder in folders:
            _html = _parse_html(cf_bypass(folder["folder_link"]))
            __writeContents(
                session,
                _html,
                sanitize_relative_dir(f"{folderPath}/{folder['folder_name']}"),
            )
        files = __getFiles(html_text)
        for file in files:
            if not (link := __getFile_link(session, file["file_id"])):
                continue
            item = {
                "url": link,
                "filename": file["file_name"],
                "path": sanitize_relative_dir(folderPath),
            }
            details["total_size"] += file["size"]
            details["contents"].append(item)

    with Session() as session:
        try:
            mainHtml = _parse_html(cf_bypass(url))
        except DirectDownloadLinkException:
            raise
        except Exception as e:
            raise DirectDownloadLinkException(
                f"ERROR: {e.__class__.__name__} While getting mainHtml"
            )

        try:
            __writeContents(session, mainHtml, details["title"])
        except DirectDownloadLinkException:
            raise
        except Exception as e:
            raise DirectDownloadLinkException(
                f"ERROR: {e.__class__.__name__} While writing Contents"
            )
    if len(details["contents"]) == 1:
        return (details["contents"][0]["url"], list(details["header"]))
    return details


def doods(url):
    if "/e/" in url:
        url = url.replace("/e/", "/d/")
    parsed_url = urlparse(url)
    with create_scraper() as session:
        try:
            html = _parse_html(session.get(url, timeout=30).text)
        except DirectDownloadLinkException:
            raise
        except Exception as e:
            raise DirectDownloadLinkException(
                f"ERROR: {e.__class__.__name__} While fetching token link"
            ) from e
        if not (link := html.xpath("//div[@class='download-content']//a/@href")):
            raise DirectDownloadLinkException(
                "ERROR: Token Link not found or maybe not allow to download! open in browser."
            )
        link = urljoin(url, link[0])
        sleep(2)
        try:
            _res = session.get(link, timeout=30)
        except Exception as e:
            raise DirectDownloadLinkException(
                f"ERROR: {e.__class__.__name__} While fetching download link"
            ) from e
    if not (link := search(r"window\.open\('(\S+)'", _res.text)):
        raise DirectDownloadLinkException("ERROR: Download link not found try again")
    return (link.group(1), [f"Referer: {parsed_url.scheme}://{parsed_url.hostname}/"])


def easyupload(url):
    url, _password = _split_password(url)
    file_id = _extract_id(url)
    with create_scraper() as session:
        try:
            _res = session.get(url, timeout=30)
        except Exception as e:
            raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}")
        first_page_html = _parse_html(_res.text)
        if (
            first_page_html.xpath("//h6[contains(text(),'Password Protected')]")
            and not _password
        ):
            raise DirectDownloadLinkException(
                f"ERROR:\n{PASSWORD_ERROR_MESSAGE.format(url)}"
            )
        if not (
            match := search(
                r"https://eu(?:[1-9][0-9]?|100)\.easyupload\.io/action\.php", _res.text
            )
        ):
            raise DirectDownloadLinkException(
                "ERROR: Failed to get server for EasyUpload Link"
            )
        action_url = match.group()
        session.headers.update({"referer": "https://easyupload.io/"})
        recaptcha_params = {
            "k": "6LfWajMdAAAAAGLXz_nxz2tHnuqa-abQqC97DIZ3",
            "ar": "1",
            "co": "aHR0cHM6Ly9lYXN5dXBsb2FkLmlvOjQ0Mw..",
            "hl": "en",
            "v": "0hCdE87LyjzAkFO5Ff-v7Hj1",
            "size": "invisible",
            "cb": "c3o1vbaxbmwe",
        }
        if not (captcha_token := get_captcha_token(session, recaptcha_params)):
            raise DirectDownloadLinkException("ERROR: Captcha token not found")
        try:
            data = {
                "type": "download-token",
                "url": file_id,
                "value": _password,
                "captchatoken": captcha_token,
                "method": "regular",
            }
            json_resp = session.post(url=action_url, data=data, timeout=30).json()
        except Exception as e:
            raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}") from e
    if "download_link" in json_resp:
        return json_resp["download_link"]
    elif "data" in json_resp:
        raise DirectDownloadLinkException(
            f"ERROR: Failed to generate direct link due to {json_resp['data']}"
        )
    raise DirectDownloadLinkException(
        "ERROR: Failed to generate direct link from EasyUpload."
    )


def filelions_and_streamwish(url):
    parsed_url = urlparse(url)
    hostname = parsed_url.hostname
    scheme = parsed_url.scheme
    apiKey = ""
    apiUrl = ""
    if _domain_matches(
        hostname,
        (
            "filelions.co",
            "filelions.live",
            "filelions.to",
            "filelions.site",
            "cabecabean.lol",
            "filelions.online",
            "mycloudz.cc",
        ),
    ):
        apiKey = Config.FILELION_API
        apiUrl = "https://vidhideapi.com"
    elif _domain_matches(
        hostname,
        (
            "embedwish.com",
            "kissmovies.net",
            "kitabmarkaz.xyz",
            "wishfast.top",
            "streamwish.to",
        ),
    ):
        apiKey = Config.STREAMWISH_API
        apiUrl = "https://api.streamwish.com"
    if not apiKey:
        raise DirectDownloadLinkException(
            f"ERROR: API is not provided get it from {scheme}://{hostname}"
        )
    file_code = _extract_id(url)
    quality = ""
    if file_code.strip().endswith(("_o", "_h", "_n", "_l")):
        spited_file_code = file_code.rsplit("_", 1)
        quality = spited_file_code[1]
        file_code = spited_file_code[0]
    url = f"{scheme}://{hostname}/{file_code}"
    try:
        _res = get(
            f"{apiUrl}/api/file/direct_link",
            params={"key": apiKey, "file_code": file_code, "hls": "1"},
            timeout=30,
        ).json()
    except Exception as e:
        raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}") from e
    if _res.get("status") != 200:
        raise DirectDownloadLinkException(
            f"ERROR: {_res.get('msg', 'Unknown error')}"
        )
    result = _res.get("result") or {}
    if not result.get("versions"):
        raise DirectDownloadLinkException("ERROR: File Not Found")
    error = "\nProvide a quality to download the video\nAvailable Quality:"
    for version in result["versions"]:
        if quality == version["name"]:
            return version["url"]
        elif version["name"] == "l":
            error += "\nLow"
        elif version["name"] == "n":
            error += "\nNormal"
        elif version["name"] == "o":
            error += "\nOriginal"
        elif version["name"] == "h":
            error += "\nHD"
        error += f" <code>{url}_{version['name']}</code>"
    raise DirectDownloadLinkException(f"ERROR: {error}")


def streamvid(url: str):
    file_code = _extract_id(url)
    parsed_url = urlparse(url)
    url = f"{parsed_url.scheme}://{parsed_url.hostname}/d/{file_code}"
    quality_defined = url.strip().endswith(("_o", "_h", "_n", "_l"))
    with create_scraper() as session:
        try:
            html = _parse_html(session.get(url, timeout=30).text)
        except DirectDownloadLinkException:
            raise
        except Exception as e:
            raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}") from e
        if quality_defined:
            data = {}
            if not (inputs := html.xpath('//form[@id="F1"]//input')):
                raise DirectDownloadLinkException("ERROR: No inputs found")
            for i in inputs:
                if key := i.get("name"):
                    data[key] = i.get("value")
            try:
                html = _parse_html(session.post(url, data=data, timeout=30).text)
            except DirectDownloadLinkException:
                raise
            except Exception as e:
                raise DirectDownloadLinkException(
                    f"ERROR: {e.__class__.__name__}"
                ) from e
            if not (
                script := html.xpath(
                    '//script[contains(text(),"document.location.href")]/text()'
                )
            ):
                if error := html.xpath(
                    '//div[@class="alert alert-danger"][1]/text()[2]'
                ):
                    raise DirectDownloadLinkException(f"ERROR: {error[0]}")
                raise DirectDownloadLinkException(
                    "ERROR: direct link script not found!"
                )
            if directLink := findall(r'document\.location\.href="([^"]+)"', script[0]):
                return directLink[0]
            raise DirectDownloadLinkException(
                "ERROR: direct link not found! in the script"
            )
        elif (qualities_urls := html.xpath('//div[@id="dl_versions"]/a/@href')) and (
            qualities := html.xpath('//div[@id="dl_versions"]/a/text()[2]')
        ):
            error = "\nProvide a quality to download the video\nAvailable Quality:"
            for quality_url, quality in zip(qualities_urls, qualities):
                error += f"\n{quality.strip()} <code>{quality_url}</code>"
            raise DirectDownloadLinkException(f"ERROR: {error}")
        elif error := html.xpath('//div[@class="not-found-text"]/text()'):
            raise DirectDownloadLinkException(f"ERROR: {error[0]}")
        raise DirectDownloadLinkException("ERROR: Something went wrong")


def streamhub(url):
    file_code = _extract_id(url)
    parsed_url = urlparse(url)
    url = f"{parsed_url.scheme}://{parsed_url.hostname}/d/{file_code}"
    with create_scraper() as session:
        try:
            html = _parse_html(session.get(url, timeout=30).text)
        except DirectDownloadLinkException:
            raise
        except Exception as e:
            raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}") from e
        if not (inputs := html.xpath('//form[@name="F1"]//input')):
            raise DirectDownloadLinkException("ERROR: No inputs found")
        data = {}
        for i in inputs:
            if key := i.get("name"):
                data[key] = i.get("value")
        session.headers.update({"referer": url})
        sleep(1)
        try:
            html = _parse_html(session.post(url, data=data, timeout=30).text)
        except DirectDownloadLinkException:
            raise
        except Exception as e:
            raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}") from e
        if directLink := html.xpath(
            '//a[@class="btn btn-primary btn-go downloadbtn"]/@href'
        ):
            return directLink[0]
        if error := html.xpath('//div[@class="alert alert-danger"]/text()[2]'):
            raise DirectDownloadLinkException(f"ERROR: {error[0]}")
        raise DirectDownloadLinkException("ERROR: direct link not found!")


def pcloud(url):
    with create_scraper() as session:
        try:
            res = session.get(url, timeout=30)
        except Exception as e:
            raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}") from e
    if link := findall(r'"downloadlink"\s*:\s*"(https:[^"]+)"', res.text):
        return link[0].replace(r"\/", "/")
    raise DirectDownloadLinkException("ERROR: Direct link not found")


def tmpsend(url):
    parsed_url = urlparse(url)
    file_id = ""
    if any(x in parsed_url.path for x in ["thank-you", "download"]):
        query_params = parse_qs(parsed_url.query)
        if ids := query_params.get("d"):
            file_id = ids[0]
        else:
            raise DirectDownloadLinkException("ERROR: Invalid URL format")
    elif not (file_id := parsed_url.path.strip("/")):
        raise DirectDownloadLinkException("ERROR: Invalid URL format")
    referer_url = f"https://tmpsend.com/thank-you?d={file_id}"
    header = [f"Referer: {referer_url}"]
    download_link = f"https://tmpsend.com/download?d={file_id}"
    return download_link, header


def qiwi(url):
    """qiwi.gg link generator
    based on https://github.com/aenulrofik"""
    file_id = _extract_id(url)
    try:
        res = get(url, timeout=30).text
    except Exception as e:
        raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}") from e
    tree = _parse_html(res)
    if name := tree.xpath('//h1[@class="page_TextHeading__VsM7r"]/text()'):
        ext = name[0].split(".")[-1]
        return f"https://spyderrock.com/{file_id}.{ext}"
    else:
        raise DirectDownloadLinkException("ERROR: File not found")


def mp4upload(url):
    with Session() as session:
        try:
            url = url.replace("embed-", "")
            req = session.get(url, timeout=30).text
            tree = _parse_html(req)
            inputs = tree.xpath("//input")
            header = ["Referer: https://www.mp4upload.com/"]
            data = {inp.get("name"): inp.get("value") for inp in inputs if inp.get("name")}
            if not data:
                raise DirectDownloadLinkException("ERROR: File Not Found!")
            post_html = session.post(
                url,
                data=data,
                headers={
                    "User-Agent": user_agent,
                    "Referer": "https://www.mp4upload.com/",
                },
                timeout=30,
            ).text
            tree = _parse_html(post_html)
            inputs = tree.xpath('//form[@name="F1"]//input')
            data = {
                inp.get("name"): (inp.get("value") or "").replace(" ", "")
                for inp in inputs
                if inp.get("name")
            }
            if not data:
                raise DirectDownloadLinkException("ERROR: File Not Found!")
            data["referer"] = url
            direct_link = session.post(url, data=data, timeout=30).url
            return direct_link, header
        except DirectDownloadLinkException:
            raise
        except Exception:
            raise DirectDownloadLinkException("ERROR: File Not Found!")


def berkasdrive(url):
    """berkasdrive.com link generator
    by https://github.com/aenulrofik"""
    try:
        sesi = get(url, timeout=30).text
        html = _parse_html(sesi)
        scripts = html.xpath("//script")
        if not scripts or not scripts[0].text:
            raise DirectDownloadLinkException("ERROR: File Not Found!")
        parts = scripts[0].text.split('"')
        if len(parts) < 2 or not parts[1]:
            raise DirectDownloadLinkException("ERROR: File Not Found!")
        return b64decode(parts[1]).decode("utf-8")
    except DirectDownloadLinkException:
        raise
    except Exception as e:
        raise DirectDownloadLinkException(f"ERROR: {e.__class__.__name__}") from e


def swisstransfer(link):
    matched_link = match(
        r"^https://www\.swisstransfer\.com/d/([\w-]+)(?:::(.+))?$", link
    )
    if not matched_link:
        raise DirectDownloadLinkException(
            f"ERROR: Invalid SwissTransfer link format {link}"
        )

    transfer_id, password = matched_link.groups()
    password = password or ""

    def encode_password(password):
        return b64encode(password.encode("utf-8")).decode("utf-8") if password else ""

    def getfile(transfer_id, password):
        url = f"https://www.swisstransfer.com/api/links/{transfer_id}"
        headers = {
            "User-Agent": "Mozilla/5.0",
            "Authorization": encode_password(password) if password else "",
            "Content-Type": "" if password else "application/json",
        }
        response = get(url, headers=headers, timeout=30)

        if response.status_code == 200:
            try:
                return response.json(), [f"{k}: {v}" for k, v in headers.items() if v]
            except ValueError:
                raise DirectDownloadLinkException(
                    f"ERROR: Error parsing JSON response {response.text}"
                )
        raise DirectDownloadLinkException(
            f"ERROR: Error fetching file details {response.status_code}, {response.text}"
        )

    def gettoken(password, containerUUID, fileUUID):
        url = "https://www.swisstransfer.com/api/generateDownloadToken"
        headers = {
            "User-Agent": "Mozilla/5.0",
            "Content-Type": "application/json",
        }
        body = {
            "password": password,
            "containerUUID": containerUUID,
            "fileUUID": fileUUID,
        }

        response = post(url, headers=headers, json=body, timeout=30)

        if response.status_code == 200:
            return response.text.strip().replace('"', "")
        raise DirectDownloadLinkException(
            f"ERROR: Error generating download token {response.status_code}, {response.text}"
        )

    try:
        data, _ = getfile(transfer_id, password)
        if not data:
            raise DirectDownloadLinkException("ERROR: Empty response from SwissTransfer")
        container_uuid = data["data"]["containerUUID"]
        download_host = data["data"]["downloadHost"]
        files = data["data"]["container"]["files"]
        folder_name = sanitize_path_segment(
            data["data"]["container"]["message"] or "unknown", "unknown"
        )
    except DirectDownloadLinkException:
        raise
    except Exception as e:
        raise DirectDownloadLinkException(f"ERROR: Error parsing file details {e}")

    total_size = sum(file["fileSizeInBytes"] for file in files)

    try:
        if len(files) == 1:
            file = files[0]
            file_uuid = file["UUID"]
            token = gettoken(password, container_uuid, file_uuid)
            download_url = f"https://{download_host}/api/download/{transfer_id}/{file_uuid}?token={token}"
            return download_url, ["User-Agent:Mozilla/5.0"]

        contents = []
        for file in files:
            file_uuid = file["UUID"]
            file_name = sanitize_path_segment(file["fileName"], "file")
            token = gettoken(password, container_uuid, file_uuid)
            if not token:
                continue
            download_url = f"https://{download_host}/api/download/{transfer_id}/{file_uuid}?token={token}"
            contents.append({"filename": file_name, "path": "", "url": download_url})
    except DirectDownloadLinkException:
        raise
    except Exception as e:
        raise DirectDownloadLinkException(f"ERROR: Error generating download token {e}")

    return {
        "contents": contents,
        "title": folder_name,
        "total_size": total_size,
        "header": ["User-Agent:Mozilla/5.0"],
    }


def instagram(link: str) -> str:
    """
    Fetches the direct video download URL from an Instagram post.

    Args:
        link (str): The Instagram post URL.

    Returns:
        str: The direct video URL.

    Raises:
        DirectDownloadLinkException: If any error occurs during the process.
    """
    api_url = Config.INSTADL_API or "https://instagramcdn.vercel.app"

    try:
        response = get(f"{api_url}/api/video", params={"postUrl": link}, timeout=30)
        response.raise_for_status()
        data = response.json()

        if (
            data.get("status") == "success"
            and "data" in data
            and "videoUrl" in data["data"]
        ):
            return data["data"]["videoUrl"]

        raise DirectDownloadLinkException("ERROR: Failed to retrieve video URL.")
    except DirectDownloadLinkException:
        raise
    except Exception as e:
        raise DirectDownloadLinkException(f"ERROR: {e}")
