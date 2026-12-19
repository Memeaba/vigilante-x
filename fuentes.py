"""Lectura de publicaciones públicas. Nunca importa sesiones de un navegador."""
import json
import re
from datetime import datetime, timezone
from html.parser import HTMLParser
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, Request

HANDLE = re.compile(r"[a-z0-9_]{1,15}")
NUMBER = re.compile(r"[1-9][0-9]{0,19}")
LIMIT = 4 * 1024 * 1024


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class NextData(HTMLParser):
    def __init__(self):
        super().__init__()
        self.collect = False
        self.payload = ""

    def handle_starttag(self, tag, attrs):
        self.collect = tag == "script" and dict(attrs).get("id") == "__NEXT_DATA__"

    def handle_endtag(self, tag):
        if tag == "script":
            self.collect = False

    def handle_data(self, data):
        if self.collect:
            self.payload += data


def read_url(url, headers):
    request = Request(url, headers={"User-Agent": "Centinela/4.1", **headers})
    with build_opener(NoRedirect()).open(request, timeout=12) as res:
        data = res.read(LIMIT + 1)
        if len(data) > LIMIT:
            raise ValueError("Respuesta demasiado grande")
        return data


def parse_page(provider, data):
    if provider == "FxEmbed":
        payload = json.loads(data)
        if payload.get("code", 200) != 200:
            raise ValueError("Error del proveedor")
        rows = payload["results"]
    else:
        page = NextData()
        page.feed(data.decode("utf-8"))
        entries = json.loads(page.payload)["props"]["pageProps"]["timeline"]["entries"]
        rows = [(e.get("content") or {}).get("tweet") for e in entries if isinstance(e, dict)]
    if not isinstance(rows, list):
        raise ValueError("Cronología inválida")
    return rows[:100]


def normalize(row, handle, provider):
    author = row.get("author") or row.get("user") or {}
    if (author.get("screen_name") or "").lower() != handle or author.get("protected"):
        return None
    sid = str(row.get("id_str") or row.get("id") or "")
    uid = str(author.get("id_str") or author.get("id") or "")
    if not NUMBER.fullmatch(sid) or row.get("reposted_by") or row.get("retweeted_status"):
        return None
    dt = datetime.fromtimestamp(((int(sid) >> 22) + 1288834974657) / 1000, timezone.utc)
    if dt.timestamp() > datetime.now(timezone.utc).timestamp() + 300:
        return None
    body = str(row.get("full_text") or row.get("text") or "")
    entities = row.get("entities") or {}
    links = [u.get("unwound_url") or u.get("expanded_url") or u.get("url") for u in entities.get("urls", [])]
    links.extend(re.findall(r'https?://[^\s<>"]+', body))
    media = (row.get("extended_entities") or entities).get("media") or []
    videos = (row.get("media") or {}).get("videos") or []
    variants = [v for item in media for v in (item.get("video_info") or {}).get("variants", [])]
    variants.extend(videos)
    candidates = []
    for v in variants:
        url = v.get("url") or ""
        parts = urlsplit(url)
        if parts.scheme == "https" and parts.netloc == "video.twimg.com" and parts.path.endswith(".mp4"):
            candidates.append((int(v.get("bitrate") or 0), url))
    return dict(status_id=sid, handle=handle, user_id=uid if NUMBER.fullmatch(uid) else None,
                url=f"https://x.com/{handle}/status/{sid}", dt_utc=dt, texto=body,
                urls=list(dict.fromkeys(u for u in links if isinstance(u, str) and u.startswith("https://")))[:30],
                has_video=bool(videos or variants or any(m.get("type") in ("video", "animated_gif") for m in media)),
                media_mp4=max(candidates)[1] if candidates else None, fuente=provider)


def timeline(handle, read=read_url):
    handle = handle.lower().removeprefix("@")
    if not HANDLE.fullmatch(handle):
        raise ValueError("Usuario de X inválido")
    attempts = []
    sources = [
        ("FxEmbed", f"https://api.fxtwitter.com/2/profile/{handle}/statuses?count=20&with_replies=1",
         {"Accept": "application/json"}),
        ("Sindicación", f"https://syndication.twitter.com/srv/timeline-profile/screen-name/{handle}",
         {"Referer": "https://platform.twitter.com/", "Accept": "text/html"}),
    ]
    for name, url, headers in sources:
        try:
            rows = parse_page(name, read(url, headers))
            posts = {}
            for row in rows:
                try:
                    post = normalize(row, handle, name)
                    if post:
                        posts[post["status_id"]] = post
                except (KeyError, AttributeError, ValueError, TypeError, OverflowError, OSError):
                    continue
            if posts:
                attempts.append(f"{name} · {len(posts)}")
                return sorted(posts.values(), key=lambda p: int(p["status_id"]), reverse=True)[:20], attempts
            reason = "sin publicaciones verificables" if rows else "respuesta vacía"
        except HTTPError as exc:
            reason = f"HTTP {exc.code}"
            exc.close()
        except (OSError, HTTPException, TimeoutError):
            reason = "sin conexión"
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            reason = "formato inesperado"
        attempts.append(f"{name} · {reason}")
    return [], attempts
