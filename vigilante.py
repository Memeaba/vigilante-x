import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

MADRID_TZ = ZoneInfo("Europe/Madrid")
STATE_FILE = Path("estado.json")

CUENTAS = [
    h.strip().lower().lstrip("@")
    for h in os.getenv("TARGET_ACCOUNTS", "").split(",")
    if h.strip()
]
LOOP_SECONDS = max(0, int(os.getenv("LOOP_SECONDS", "0") or "0"))
TEST_MODE = os.getenv("TEST_MODE", "false").strip().lower() == "true"
TG_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TG_CHAT = os.getenv("TELEGRAM_CHAT_ID", "").strip()
GMAIL_USER = os.getenv("GMAIL_USER", "").strip()
BREVO_API_KEY = os.getenv("BREVO_API_KEY", "").strip()
CERT_DEST = os.getenv("CERT_RECIPIENT", "websigned@egarante.com").strip()

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
}

NITTER_MIRRORS = [
    "https://xcancel.com",
    "https://nitter.poast.org",
    "https://nitter.privacyredirect.com",
    "https://lightbrd.com",
]


def load_state():
    if STATE_FILE.is_file():
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {
        "vistos": [],
        "inicializado": False,
        "latido_diario": "",
        "fallos_consecutivos": 0,
    }


def save_state(state):
    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def send_telegram_text(text):
    if not TG_TOKEN or not TG_CHAT:
        return
    url = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
    try:
        requests.post(
            url,
            json={
                "chat_id": TG_CHAT,
                "text": text[:4000],
                "disable_web_page_preview": False,
            },
            timeout=20,
        )
    except Exception as exc:
        print(f"[TG-TEXT-ERR] {exc}", flush=True)


def send_telegram_file(file_path, caption):
    if not TG_TOKEN or not TG_CHAT or not file_path.is_file():
        return False
    size_mb = file_path.stat().st_size / (1024 * 1024)
    if size_mb > 49.5:
        send_telegram_text(
            f"{caption}\n\nEl archivo pesa {size_mb:.1f} MB y supera el límite directo de Telegram."
        )
        return False
    url = f"https://api.telegram.org/bot{TG_TOKEN}/sendDocument"
    try:
        with file_path.open("rb") as fh:
            res = requests.post(
                url,
                data={"chat_id": TG_CHAT, "caption": caption[:1000]},
                files={"document": (file_path.name, fh)},
                timeout=90,
            )
        return res.ok
    except Exception as exc:
        print(f"[TG-FILE-ERR] {exc}", flush=True)
        return False


def send_egarante_email(handle, sid, tweet_url, fecha_madrid, text, resolved_urls, is_test=False):
    if not BREVO_API_KEY or not GMAIL_USER or not CERT_DEST:
        return False, "Falta BREVO_API_KEY o GMAIL_USER en Secrets"

    prefix = "[ENSAYO] " if is_test else ""
    links_block = "\n".join(f"- {u}" for u in resolved_urls) or "- Sin enlaces externos"
    body_text = (
        f"Fecha de detección (Madrid): {fecha_madrid}\n"
        f"Cuenta observada: @{handle}\n"
        f"Identificador de publicación: {sid}\n"
        f"Enlace directo en X: {tweet_url}\n"
        f"Enlaces de destino resueltos:\n{links_block}\n\n"
        f"Texto publicado:\n{text}\n"
    )

    payload = {
        "sender": {"name": "Centinela Vigilante", "email": GMAIL_USER},
        "to": [{"email": CERT_DEST}],
        "subject": f"{prefix}Solicitud urgente de certificación de publicación [{sid}]",
        "textContent": body_text,
    }
    try:
        res = requests.post(
            "https://api.brevo.com/v3/smtp/email",
            headers={
                "accept": "application/json",
                "api-key": BREVO_API_KEY,
                "content-type": "application/json",
            },
            json=payload,
            timeout=25,
        )
        if res.status_code in (200, 201, 202):
            return True, "OK (Brevo API)"
        return False, f"Brevo HTTP {res.status_code}: {res.text[:180]}"
    except Exception as exc:
        print(f"[BREVO-ERR] {exc}", flush=True)
        return False, str(exc)


def resolve_url(raw_url):
    try:
        res = requests.get(
            raw_url,
            headers=HEADERS,
            allow_redirects=True,
            timeout=15,
        )
        final_u = res.url or raw_url
        if "t.co/" in final_u and res.text:
            m = re.search(r'URL=([^"\'>\s]+)', res.text, re.IGNORECASE)
            if not m:
                m = re.search(r'location\.replace\(["\']([^"\']+)["\']\)', res.text)
            if m:
                final_u = m.group(1)
        return final_u
    except Exception:
        return raw_url


def fetch_syndication(handle, diag=None):
    url = f"https://syndication.twitter.com/srv/timeline-profile/screen-name/{handle}"
    syn_headers = {
        **HEADERS,
        "Referer": "https://platform.twitter.com/",
        "Origin": "https://platform.twitter.com",
    }
    try:
        res = requests.get(url, headers=syn_headers, timeout=18)
    except Exception as exc:
        if diag is not None:
            diag.append(f"Syndication({handle}): error red ({exc.__class__.__name__})")
        return []
    if res.status_code != 200:
        if diag is not None:
            diag.append(f"Syndication({handle}): HTTP {res.status_code}")
        return []
    soup = BeautifulSoup(res.text, "html.parser")
    script = soup.find("script", id="__NEXT_DATA__")
    if not script or not script.string:
        if diag is not None:
            diag.append(f"Syndication({handle}): respuesta sin datos")
        return []
    data = json.loads(script.string)
    entries = (
        data.get("props", {})
        .get("pageProps", {})
        .get("timeline", {})
        .get("entries", [])
    )
    posts = []
    for entry in entries:
        tweet = (entry.get("content") or {}).get("tweet") or {}
        sid = str(tweet.get("id_str") or "").strip()
        if not sid.isdigit():
            continue
        author = ((tweet.get("user") or {}).get("screen_name") or handle).lower()
        if author != handle:
            continue
        text = tweet.get("full_text") or tweet.get("text") or ""
        created_raw = tweet.get("created_at") or ""
        try:
            dt_utc = datetime.strptime(
                created_raw, "%a %b %d %H:%M:%S %z %Y"
            ).astimezone(timezone.utc)
        except Exception:
            ts_ms = (int(sid) >> 22) + 1288834974657
            dt_utc = datetime.fromtimestamp(ts_ms / 1000, timezone.utc)

        urls = []
        for u in (tweet.get("entities") or {}).get("urls", []):
            exp = u.get("unwound_url") or u.get("expanded_url") or u.get("url")
            if exp and exp not in urls:
                urls.append(exp)

        media_videos = []
        ext_media = (tweet.get("extended_entities") or {}).get("media") or []
        for m in ext_media:
            variants = (m.get("video_info") or {}).get("variants") or []
            mp4s = [
                v for v in variants if v.get("content_type") == "video/mp4" and v.get("url")
            ]
            if mp4s:
                mp4s.sort(key=lambda x: int(x.get("bitrate") or 0), reverse=True)
                media_videos.append(mp4s[0]["url"])

        posts.append(
            {
                "status_id": sid,
                "handle": handle,
                "url": f"https://x.com/{handle}/status/{sid}",
                "dt_utc": dt_utc,
                "texto": text,
                "urls": urls,
                "media_videos": media_videos,
            }
        )
    if diag is not None:
        diag.append(f"Syndication({handle}): {len(posts)} publicaciones")
    return posts


def fetch_nitter_rss(handle, diag=None):
    for mirror in NITTER_MIRRORS:
        try:
            res = requests.get(f"{mirror}/{handle}/rss", headers=HEADERS, timeout=14)
            if res.status_code != 200 or "<rss" not in res.text:
                continue
            root = ET.fromstring(res.text)
            posts = []
            for item in root.findall("./channel/item"):
                link = (item.findtext("link") or "").strip()
                m = re.search(r"/status/(\d+)", link)
                if not m:
                    continue
                sid = m.group(1)
                desc = item.findtext("description") or ""
                soup = BeautifulSoup(desc, "html.parser")
                text = soup.get_text(" ", strip=True)
                urls = [
                    a["href"]
                    for a in soup.find_all("a", href=True)
                    if a["href"].startswith("http")
                ]
                ts_ms = (int(sid) >> 22) + 1288834974657
                dt_utc = datetime.fromtimestamp(ts_ms / 1000, timezone.utc)
                posts.append(
                    {
                        "status_id": sid,
                        "handle": handle,
                        "url": f"https://x.com/{handle}/status/{sid}",
                        "dt_utc": dt_utc,
                        "texto": text,
                        "urls": urls,
                        "media_videos": [],
                    }
                )
            if posts:
                if diag is not None:
                    diag.append(f"RSS({mirror}): {len(posts)} publicaciones")
                return posts
        except Exception:
            continue
    if diag is not None:
        diag.append(f"RSS({handle}): sin respuesta")
    return []


def fetch_jina_fallback(handle, diag=None):
    proxy_url = f"https://r.jina.ai/https://x.com/{handle}"
    try:
        res = requests.get(
            proxy_url,
            headers={"User-Agent": HEADERS["User-Agent"], "Accept": "text/plain"},
            timeout=22,
        )
    except Exception as exc:
        if diag is not None:
            diag.append(f"Jina({handle}): error ({exc.__class__.__name__})")
        return []
    if res.status_code != 200 or not res.text:
        if diag is not None:
            diag.append(f"Jina({handle}): HTTP {res.status_code}")
        return []

    pattern = re.compile(
        rf"https?://(?:x|twitter)\.com/{re.escape(handle)}/status/(\d+)",
        re.IGNORECASE,
    )
    seen_ids = []
    for match in pattern.finditer(res.text):
        sid = match.group(1)
        if sid not in seen_ids:
            seen_ids.append(sid)

    posts = []
    lines = res.text.splitlines()
    for sid in seen_ids[:15]:
        ts_ms = (int(sid) >> 22) + 1288834974657
        dt_utc = datetime.fromtimestamp(ts_ms / 1000, timezone.utc)
        snippet = ""
        for idx, line in enumerate(lines):
            if sid in line:
                window = " ".join(lines[max(0, idx - 2) : min(len(lines), idx + 4)])
                snippet = re.sub(r"\s+", " ", window).strip()[:500]
                break
        urls = [
            u
            for u in re.findall(r"https?://[^\s\)\]>\"']+", snippet)
            if f"/status/{sid}" not in u and "r.jina.ai" not in u
        ]
        posts.append(
            {
                "status_id": sid,
                "handle": handle,
                "url": f"https://x.com/{handle}/status/{sid}",
                "dt_utc": dt_utc,
                "texto": snippet or f"Publicación {sid} detectada en @{handle}",
                "urls": urls,
                "media_videos": [],
            }
        )
    if diag is not None:
        diag.append(f"Jina({handle}): {len(posts)} publicaciones")
    return posts


def fetch_account_posts(handle, diag=None):
    return (
        fetch_syndication(handle, diag)
        or fetch_nitter_rss(handle, diag)
        or fetch_jina_fallback(handle, diag)
    )


def download_binary_url(file_url, dest_dir, prefix="video"):
    try:
        with requests.get(file_url, headers=HEADERS, stream=True, timeout=45) as res:
            if res.status_code >= 400:
                return None
            ctype = (res.headers.get("Content-Type") or "").lower()
            if "text/html" in ctype:
                return None
            ext = ".mp4"
            for candidate in (".mp4", ".mov", ".webm", ".mkv", ".m4v"):
                if candidate in file_url.lower():
                    ext = candidate
                    break
            out_path = dest_dir / f"{prefix}_{int(time.time())}{ext}"
            total = 0
            with out_path.open("wb") as fh:
                for chunk in res.iter_content(chunk_size=65536):
                    if chunk:
                        fh.write(chunk)
                        total += len(chunk)
                        if total > 200 * 1024 * 1024:
                            break
            if total > 10000:
                return out_path
            out_path.unlink(missing_ok=True)
    except Exception:
        pass
    return None


def harvest_videos(post, resolved_urls, dest_dir):
    downloaded = []
    for idx, vurl in enumerate(post.get("media_videos") or [], 1):
        p = download_binary_url(vurl, dest_dir, prefix=f"x_media_{idx}")
        if p:
            downloaded.append(p)

    targets = [post["url"]] + resolved_urls
    for idx, target in enumerate(targets, 1):
        out_tpl = str(dest_dir / f"captura_{idx}_%(id)s.%(ext)s")
        cmd = [
            "yt-dlp",
            "--no-playlist",
            "--max-filesize",
            "200M",
            "-f",
            "best[ext=mp4]/best",
            "-o",
            out_tpl,
            target,
        ]
        try:
            subprocess.run(cmd, timeout=75, check=False, capture_output=True)
        except Exception:
            pass

    for f in sorted(dest_dir.iterdir()):
        if f.is_file() and f.suffix.lower() in (".mp4", ".mov", ".webm", ".mkv", ".m4v"):
            if f not in downloaded:
                downloaded.append(f)

    if not downloaded:
        for idx, target in enumerate(resolved_urls, 1):
            p = download_binary_url(target, dest_dir, prefix=f"directo_{idx}")
            if p:
                downloaded.append(p)
                continue
            try:
                res = requests.get(target, headers=HEADERS, timeout=18)
                if res.status_code == 200 and "text/html" in (res.headers.get("Content-Type") or ""):
                    soup = BeautifulSoup(res.text, "html.parser")
                    candidates = []
                    for meta in soup.find_all("meta", attrs={"property": re.compile(r"og:video", re.I)}):
                        if meta.get("content"):
                            candidates.append(urljoin(target, meta["content"]))
                    for tag in soup.find_all(["video", "source"]):
                        src = tag.get("src")
                        if src:
                            candidates.append(urljoin(target, src))
                    for c_url in candidates:
                        p2 = download_binary_url(c_url, dest_dir, prefix=f"html_vid_{idx}")
                        if p2:
                            downloaded.append(p2)
                            break
            except Exception:
                pass

    return downloaded


def process_new_post(post, is_test=False):
    sid = post["status_id"]
    handle = post["handle"]
    tweet_url = post["url"]
    dt_madrid = post["dt_utc"].astimezone(MADRID_TZ).strftime("%d/%m/%Y %H:%M:%S")
    text = post["texto"]

    raw_urls = list(post.get("urls") or [])
    for m in re.findall(r"https?://[^\s<>\"']+", text):
        if m not in raw_urls:
            raw_urls.append(m)

    resolved_urls = []
    for u in raw_urls:
        r = resolve_url(u)
        if r not in resolved_urls:
            resolved_urls.append(r)

    cert_ok, cert_detail = send_egarante_email(
        handle, sid, tweet_url, dt_madrid, text, resolved_urls, is_test=is_test
    )

    links_txt = "\n".join(resolved_urls) if resolved_urls else "Ninguno"
    header_title = (
        "ENSAYO DE VERIFICACIÓN · SIMULACRO COMPLETO"
        if is_test
        else "ALERTA URGENTE · NUEVA PUBLICACIÓN DETECTADA"
    )
    cert_line = (
        "ENVIADA AL INSTANTE"
        if cert_ok
        else f"Error correo ({cert_detail})"
    )
    alert_msg = (
        f"{header_title}\n"
        f"Cuenta: @{handle}\n"
        f"Hora (Madrid): {dt_madrid}\n"
        f"Certificación eGarante: {cert_line}\n\n"
        f"Enlace del tuit:\n{tweet_url}\n\n"
        f"Enlaces resueltos:\n{links_txt}\n\n"
        f"Texto:\n{text[:900]}\n\n"
        f"Retirada prioritaria en X (Contenido íntimo no consentido):\n"
        f"https://help.x.com/en/forms/safety-and-sensitive-content/private-information"
    )
    send_telegram_text(alert_msg)

    dest_dir = Path(tempfile.mkdtemp(prefix=f"ev_{sid}_"))
    try:
        videos = harvest_videos(post, resolved_urls, dest_dir)
        if videos:
            for vpath in videos:
                digest = hashlib.sha256(vpath.read_bytes()).hexdigest()
                cap = (
                    f"{'[ENSAYO] ' if is_test else ''}VÍDEO DESCARGADO DE @{handle} (tuit {sid})\n"
                    f"SHA-256: {digest}\n"
                    f"Guárdalo y genera su huella protectora en: https://stopncii.org/"
                )
                send_telegram_file(vpath, cap)
        elif resolved_urls:
            send_telegram_text(
                f"Aviso sobre tuit {sid} de @{handle}: se detectaron enlaces externos "
                f"({', '.join(resolved_urls)}), pero no se extrajo archivo de vídeo directo."
            )
    finally:
        shutil.rmtree(dest_dir, ignore_errors=True)


def run_test_mode():
    diag = []
    sample_posts = fetch_account_posts("nasa", diag)
    video_post = next((p for p in sample_posts if p.get("media_videos")), None)
    if not video_post and sample_posts:
        video_post = sample_posts[0]

    if not video_post:
        sample_mp4 = "https://commondatastorage.googleapis.com/gtv-videos-bucket/sample/ForBiggerBlazes.mp4"
        video_post = {
            "status_id": str(int(time.time())),
            "handle": "ensayo_verificacion",
            "url": "https://x.com/NASA",
            "dt_utc": datetime.now(timezone.utc),
            "texto": "Simulacro técnico de certificación eGarante y descarga multimedia.",
            "urls": [sample_mp4],
            "media_videos": [sample_mp4],
        }

    send_telegram_text(
        "Diagnóstico de capas de lectura en GitHub Actions:\n- "
        + "\n- ".join(diag)
    )
    process_new_post(video_post, is_test=True)


def run_cycle(state):
    known = set(state.get("vistos") or [])
    first_boot = not state.get("inicializado", False)
    now_utc = datetime.now(timezone.utc)
    today_madrid = datetime.now(MADRID_TZ).strftime("%Y-%m-%d")

    if first_boot and CUENTAS:
        send_telegram_text(
            "Vigilante 24/7 activo en GitHub Actions sobre: "
            + ", ".join(f"@{c}" for c in CUENTAS)
        )

    any_posts = False
    diag = []
    for handle in CUENTAS:
        posts = fetch_account_posts(handle, diag)
        if posts:
            any_posts = True
        for post in sorted(posts, key=lambda x: x["status_id"]):
            sid = post["status_id"]
            if sid in known:
                continue
            known.add(sid)
            is_recent = (now_utc - post["dt_utc"]) <= timedelta(minutes=30)
            if not first_boot or is_recent:
                process_new_post(post, is_test=False)

    if any_posts:
        state["fallos_consecutivos"] = 0
    else:
        fails = int(state.get("fallos_consecutivos", 0)) + 1
        state["fallos_consecutivos"] = fails
        if fails == 3:
            send_telegram_text(
                "AVISO TÉCNICO: Las tres capas de lectura devolvieron vacío en 3 ciclos seguidos.\n- "
                + "\n- ".join(diag[:12])
            )

    state["vistos"] = sorted(known)[-1200:]
    state["inicializado"] = True
    state["latido_diario"] = today_madrid


if __name__ == "__main__":
    if TEST_MODE:
        run_test_mode()
        raise SystemExit(0)

    if not CUENTAS:
        print("Sin cuentas configuradas en TARGET_ACCOUNTS.", flush=True)
        raise SystemExit(0)

    state = load_state()
    deadline = time.monotonic() + LOOP_SECONDS

    while True:
        run_cycle(state)
        save_state(state)
        if time.monotonic() + 45 >= deadline:
            break
        time.sleep(45)
