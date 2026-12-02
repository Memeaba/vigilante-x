import base64
import hashlib
import json
import os
import re
import smtplib
import ssl
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup
from cryptography.fernet import Fernet

MADRID_TZ = ZoneInfo("Europe/Madrid")
STATE_FILE = Path("estado.json")
MAX_TG_BYTES = 48 * 1024 * 1024  # Límite seguro bajo los 50 MB de Telegram Bot API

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


def expand_url(url):
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return url
    if host not in ("t.co", "bit.ly", "tinyurl.com", "ow.ly"):
        return url
    try:
        res = requests.get(url, headers=HEADERS, timeout=10, allow_redirects=True)
        final = res.url or url
        if (urlsplit(final).hostname or "").lower() == "t.co" and res.text:
            m = re.search(r'(?:URL=|location\.replace\(["\'])(https?://[^"\'>\s]+)', res.text, re.I)
            if m:
                return m.group(1)
        return final
    except requests.RequestException:
        return url


def _extract_best_mp4(tweet):
    media_list = (tweet.get("extended_entities") or {}).get("media") or (tweet.get("entities") or {}).get("media") or []
    best_url = None
    best_bitrate = -1
    has_video = False
    for item in media_list:
        mtype = (item.get("type") or "").lower()
        if mtype in ("video", "animated_gif"):
            has_video = True
            variants = (item.get("video_info") or {}).get("variants") or []
            for v in variants:
                if (v.get("content_type") or "").lower() == "video/mp4" and v.get("url"):
                    br = int(v.get("bitrate") or 0)
                    if br >= best_bitrate:
                        best_bitrate = br
                        best_url = v["url"]
    return has_video, best_url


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
        return [], None
    if res.status_code != 200:
        if diag is not None:
            diag.append(f"Syndication({handle}): HTTP {res.status_code}")
        return [], None
    soup = BeautifulSoup(res.text, "html.parser")
    script = soup.find("script", id="__NEXT_DATA__")
    if not script or not script.string:
        if diag is not None:
            diag.append(f"Syndication({handle}): respuesta sin datos")
        return [], None
    try:
        data = json.loads(script.string)
    except ValueError:
        return [], None
    entries = (
        data.get("props", {})
        .get("pageProps", {})
        .get("timeline", {})
        .get("entries", [])
    )
    posts = []
    detected_uid = None
    for entry in entries:
        tweet = (entry.get("content") or {}).get("tweet") or {}
        sid = str(tweet.get("id_str") or "").strip()
        if not sid.isdigit():
            continue
        user_obj = tweet.get("user") or {}
        author = (user_obj.get("screen_name") or "").lower()
        if author != handle:
            continue
        uid_str = str(user_obj.get("id_str") or "").strip()
        if uid_str.isdigit():
            detected_uid = uid_str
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
            if exp:
                exp = expand_url(exp)
                if exp not in urls:
                    urls.append(exp)

        has_video, mp4_url = _extract_best_mp4(tweet)
        posts.append(
            {
                "status_id": sid,
                "handle": handle,
                "user_id": detected_uid,
                "url": f"https://x.com/{handle}/status/{sid}",
                "dt_utc": dt_utc,
                "texto": text,
                "urls": urls,
                "has_video": has_video,
                "media_mp4": mp4_url,
            }
        )
    if diag is not None:
        diag.append(f"Syndication({handle}): {len(posts)} publicaciones")
    return posts, detected_uid


def resolve_handle_by_uid(uid):
    if not uid or not str(uid).isdigit():
        return None
    syn_headers = {
        **HEADERS,
        "Referer": "https://platform.twitter.com/",
        "Origin": "https://platform.twitter.com",
    }
    try:
        res = requests.get(
            f"https://syndication.twitter.com/srv/timeline-profile/user-id/{uid}",
            headers=syn_headers,
            timeout=15,
        )
        if res.status_code == 200:
            soup = BeautifulSoup(res.text, "html.parser")
            script = soup.find("script", id="__NEXT_DATA__")
            if script and script.string:
                data = json.loads(script.string)
                entries = (
                    data.get("props", {})
                    .get("pageProps", {})
                    .get("timeline", {})
                    .get("entries", [])
                )
                for entry in entries:
                    user_obj = ((entry.get("content") or {}).get("tweet") or {}).get("user") or {}
                    if str(user_obj.get("id_str") or "") == str(uid):
                        sn = (user_obj.get("screen_name") or "").strip().lower()
                        if re.fullmatch(r"[a-z0-9_]{1,15}", sn):
                            return sn
    except Exception:
        pass
    try:
        res = requests.get(
            f"https://r.jina.ai/https://x.com/i/user/{uid}",
            headers={"User-Agent": HEADERS["User-Agent"], "Accept": "text/plain"},
            timeout=15,
        )
        if res.status_code == 200 and res.text:
            m = re.search(r"https?://(?:x|twitter)\.com/([a-zA-Z0-9_]{1,15})/status/\d+", res.text)
            if m:
                sn = m.group(1).lower()
                if sn not in ("i", "home", "explore", "search", "settings"):
                    return sn
    except Exception:
        pass
    return None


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
                m = re.fullmatch(rf"/{re.escape(handle)}/status/([1-9][0-9]{{0,19}})/?", urlsplit(link).path, re.I)
                if not m:
                    continue
                sid = m.group(1)
                desc = item.findtext("description") or ""
                soup = BeautifulSoup(desc, "html.parser")
                text = soup.get_text(" ", strip=True)
                urls = [
                    expand_url(a["href"])
                    for a in soup.find_all("a", href=True)
                    if a["href"].startswith("http")
                ]
                has_video = bool(soup.find("video") or "video" in desc.lower())
                ts_ms = (int(sid) >> 22) + 1288834974657
                dt_utc = datetime.fromtimestamp(ts_ms / 1000, timezone.utc)
                posts.append(
                    {
                        "status_id": sid,
                        "handle": handle,
                        "user_id": None,
                        "url": f"https://x.com/{handle}/status/{sid}",
                        "dt_utc": dt_utc,
                        "texto": text,
                        "urls": urls,
                        "has_video": has_video,
                        "media_mp4": None,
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
            expand_url(u)
            for u in re.findall(r"https?://[^\s\)\]>\"']+", snippet)
            if f"/status/{sid}" not in u and "r.jina.ai" not in u
        ]
        posts.append(
            {
                "status_id": sid,
                "handle": handle,
                "user_id": None,
                "url": f"https://x.com/{handle}/status/{sid}",
                "dt_utc": dt_utc,
                "texto": snippet or f"Publicación {sid} detectada en @{handle}",
                "urls": urls,
                "has_video": "/video/" in snippet.lower(),
                "media_mp4": None,
            }
        )
    if diag is not None:
        diag.append(f"Jina({handle}): {len(posts)} publicaciones")
    return posts


def fetch_account_posts(handle, state=None, diag=None):
    posts, uid = fetch_syndication(handle, diag)
    if state is not None and uid:
        uid_map = state.setdefault("user_ids", {})
        uid_map[uid] = handle
    if posts:
        return posts
    fallback = fetch_nitter_rss(handle, diag) or fetch_jina_fallback(handle, diag)
    if fallback:
        return fallback
    # Si no hubo resultados y conocemos el user_id histórico, comprobamos si cambió de @alias
    if state is not None:
        uid_map = state.get("user_ids", {})
        matched_uid = next((k for k, v in uid_map.items() if v == handle), None)
        if matched_uid:
            nuevo_handle = resolve_handle_by_uid(matched_uid)
            if nuevo_handle and nuevo_handle != handle:
                uid_map[matched_uid] = nuevo_handle
                altas = set(state.get("altas", []))
                bajas = set(state.get("bajas", []))
                altas.add(nuevo_handle)
                bajas.discard(nuevo_handle)
                bajas.add(handle)
                altas.discard(handle)
                state["altas"] = sorted(altas)
                state["bajas"] = sorted(bajas)
                avisar(f"Cambio de alias detectado (ID permanente {matched_uid}): @{handle} -> @{nuevo_handle}. Vigilancia actualizada automáticamente.")
                posts_new, _ = fetch_syndication(nuevo_handle, diag)
                return posts_new or fetch_nitter_rss(nuevo_handle, diag) or fetch_jina_fallback(nuevo_handle, diag)
    return []


def compute_sha256(file_path):
    h = hashlib.sha256()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def download_video_and_hash(post, tmp_dir):
    sid = post["status_id"]
    out_file = Path(tmp_dir) / f"evidencia_{sid}.mp4"

    # 1. Descarga directa del MP4 nativo extraído de syndication
    mp4_url = post.get("media_mp4")
    if mp4_url:
        try:
            with requests.get(mp4_url, headers=HEADERS, stream=True, timeout=30) as r:
                if r.status_code == 200:
                    total = 0
                    h = hashlib.sha256()
                    with open(out_file, "wb") as f:
                        for chunk in r.iter_content(chunk_size=65536):
                            if not chunk:
                                continue
                            total += len(chunk)
                            if total > MAX_TG_BYTES:
                                break
                            h.update(chunk)
                            f.write(chunk)
                    if 0 < total <= MAX_TG_BYTES and out_file.exists():
                        return out_file, h.hexdigest()
                    if out_file.exists():
                        out_file.unlink()
        except Exception:
            if out_file.exists():
                out_file.unlink()

    # 2. Respaldo con yt-dlp sobre el enlace del tuit o enlaces externos multimedia
    candidates = []
    if post.get("has_video") or any(
        d in post.get("url", "") for d in ("x.com", "twitter.com")
    ):
        candidates.append(post["url"])
    for ext_url in post.get("urls", []):
        if ext_url not in candidates:
            candidates.append(ext_url)

    for target in candidates[:3]:
        out_tpl = str(Path(tmp_dir) / f"yt_{sid}_%(id)s.%(ext)s")
        cmd = [
            "yt-dlp",
            "--no-playlist",
            "--quiet",
            "--no-warnings",
            "--max-filesize",
            "48M",
            "-f",
            "mp4/best[ext=mp4]/best",
            "-o",
            out_tpl,
            target,
        ]
        try:
            subprocess.run(cmd, timeout=45, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            continue
        for produced in Path(tmp_dir).glob(f"yt_{sid}_*"):
            if produced.is_file() and 0 < produced.stat().st_size <= MAX_TG_BYTES:
                return produced, compute_sha256(produced)
            if produced.exists():
                produced.unlink()
    return None, None


def load_state():
    if not STATE_FILE.exists():
        return {}
    stored = json.loads(STATE_FILE.read_text(encoding="utf-8-sig"))
    if "cifrado" in stored:
        return json.loads(cipher().decrypt(stored["cifrado"].encode()))
    return {k: stored[k] for k in ("vistos", "inicializado", "latido_diario", "fallos_consecutivos") if k in stored}


def cipher():
    return Fernet(os.environ["VIGILANTE_STATE_KEY"].encode("ascii"))


def save_state(state):
    data = json.dumps(state, ensure_ascii=False).encode()
    envelope = {"version": 2, "cifrado": cipher().encrypt(data).decode()}
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(envelope) + "\n", encoding="utf-8")
    tmp.replace(STATE_FILE)


def telegram(method, payload, files=None):
    if not TG_TOKEN or not TG_CHAT:
        raise RuntimeError("Falta configurar Telegram")
    try:
        res = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/{method}", data=payload, files=files, timeout=45)
        if res.ok and res.json().get("ok"):
            return res.json()["result"]
    except (requests.RequestException, ValueError):
        pass
    raise RuntimeError("Telegram no confirmó la operación")


def avisar(texto):
    telegram("sendMessage", {"chat_id": TG_CHAT, "text": texto[:4000], "disable_web_page_preview": "true"})


def enviar_video_telegram(video_path, caption):
    mime = "video/mp4" if video_path.suffix.lower() == ".mp4" else "application/octet-stream"
    method = "sendVideo" if mime == "video/mp4" else "sendDocument"
    field = "video" if method == "sendVideo" else "document"
    with open(video_path, "rb") as f:
        telegram(
            method,
            {"chat_id": TG_CHAT, "caption": caption[:1000]},
            {field: (video_path.name, f, mime)},
        )


def send_egarante_email(url, sid, is_test=False):
    sender = GMAIL_USER
    if not sender:
        return "fallido: falta GMAIL_USER"
    recipient = sender if is_test else CERT_DEST
    subject = ("Ensayo privado de correo" if is_test else "Solicitud de certificación") + f" [{sid}]"
    body = "Ensayo técnico con datos ficticios." if is_test else url
    if BREVO_API_KEY:
        try:
            res = requests.post("https://api.brevo.com/v3/smtp/email", timeout=20,
                                headers={"api-key": BREVO_API_KEY},
                                json={"sender": {"email": sender}, "to": [{"email": recipient}],
                                      "subject": subject, "textContent": body})
        except requests.RequestException:
            return "incierto: Brevo no confirmó la entrega"
        if res.ok:
            return "aceptado por Brevo"
        if res.status_code >= 500:
            return "incierto: error temporal de Brevo"
    password = os.getenv("GMAIL_APP_PASSWORD")
    if not password:
        return "fallido: SMTP sin configurar"
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = sender, recipient, subject
    msg.set_content(body)
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context(), timeout=20) as mail:
            mail.login(sender, password)
            mail.send_message(msg)
    except (OSError, smtplib.SMTPException):
        return "incierto: SMTP no confirmó la entrega"
    return "aceptado por SMTP"


def canales(urls):
    proveedores = {"mega.nz": "MEGA", "mega.co.nz": "MEGA", "gofile.io": "Gofile",
                   "mediafire.com": "MediaFire", "pixeldrain.com": "Pixeldrain", "catbox.moe": "Catbox",
                   "streamable.com": "Streamable", "cyberdrop.me": "Cyberdrop", "bunkr.cr": "Bunkr"}
    hallados = set()
    for url in urls:
        try:
            host = (urlsplit(url).hostname or "").lower().rstrip(".")
        except ValueError:
            continue
        for dominio, nombre in proveedores.items():
            if host == dominio or host.endswith("." + dominio):
                hallados.add(nombre)
    contactos = {"Pixeldrain": "abuse@pixeldrain.com (https://pixeldrain.com/abuse)",
                 "Catbox": "admin@catbox.moe (contacto general, https://catbox.moe/contact.php)",
                 "Gofile": "https://gofile.io/contact (Report abuse)"}
    lineas = [nombre + (": " + contactos[nombre] if nombre in contactos else "") for nombre in sorted(hallados)]
    if "MediaFire" in hallados:
        lineas.append("Contacto MediaFire: https://www.mediafire.com/help/submit_a_ticket.php?type=abuse")
    return lineas


def cuentas_activas(state):
    return sorted((set(CUENTAS) | set(state.get("altas", []))) - set(state.get("bajas", [])))


def aplicar_orden(state, orden, cuenta):
    if not re.fullmatch(r"[a-z0-9_]{1,15}", cuenta):
        return "Introduce un usuario de X válido."
    altas, bajas = set(state.get("altas", [])), set(state.get("bajas", []))
    if orden == "/vigilar":
        if len(cuentas_activas(state)) >= 40 and cuenta not in cuentas_activas(state):
            return "Se ha alcanzado el límite por ejecución."
        altas.add(cuenta)
        bajas.discard(cuenta)
    else:
        altas.discard(cuenta)
        bajas.add(cuenta)
    state["altas"], state["bajas"] = sorted(altas), sorted(bajas)
    return f"@{cuenta}: " + ("activada" if orden == "/vigilar" else "retirada")


def probar():
    muestra, _ = fetch_syndication("nasa")
    resultado = send_egarante_email("", "PRUEBA", True)
    gif = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw==")
    telegram(
        "sendDocument",
        {
            "chat_id": TG_CHAT,
            "caption": f"Ensayo completo (vídeo/yt-dlp + user_id activos). Lectura pública: {len(muestra)} resultados. Correo: {resultado}.",
        },
        {"document": ("ensayo.gif", gif, "image/gif")},
    )


def ordenes(state):
    updates = telegram("getUpdates", {"offset": state.get("last_update_id", -1) + 1,
                                      "allowed_updates": '["message"]', "timeout": 0, "limit": 50})
    for update in updates:
        msg = update.get("message", {})
        chat = msg.get("chat", {})
        if (chat.get("type") == "private" and str(chat.get("id")) == TG_CHAT
                and str(msg.get("from", {}).get("id")) == TG_CHAT):
            parts = (msg.get("text") or "").strip().split()
            orden = parts[0].lower() if parts else ""
            if orden in ("/vigilar", "/quitar") and len(parts) == 2:
                avisar(aplicar_orden(state, orden, parts[1].lower().lstrip("@")))
            elif orden == "/estado":
                cuentas = ", ".join("@" + h for h in cuentas_activas(state)) or "ninguna"
                uids = state.get("user_ids", {})
                uid_txt = ", ".join(f"@{v} ({k})" for k, v in sorted(uids.items(), key=lambda x: x[1])) or "pendiente de captura"
                vistos = state.get("vistos", [])
                avisar(
                    f"Último ciclo UTC: {state.get('ultimo_ciclo', 'sin registrar')}\n"
                    f"Cuentas: {cuentas}\n"
                    f"IDs permanentes: {uid_txt}\n"
                    f"Publicaciones vistas: {len(vistos)}. Últimas: {', '.join(vistos[-5:]) or 'ninguna'}"
                )
            elif orden == "/probar":
                probar()
        state["last_update_id"] = update["update_id"]
        save_state(state)


def run_cycle(state):
    now = datetime.now(timezone.utc)
    known = set(state.get("vistos", []))
    historial = state.setdefault("referencias", {})
    inicializadas = set(state.get("cuentas_inicializadas", CUENTAS if state.get("inicializado") else []))
    activos = cuentas_activas(state)
    leidas = 0
    for handle in activos:
        posts = fetch_account_posts(handle, state=state)
        if not posts:
            continue
        leidas += 1
        actual_handle = posts[0].get("handle") or handle
        for post in sorted(posts, key=lambda x: int(x["status_id"])):
            sid = post["status_id"]
            if sid in known:
                continue
            edad = now - post["dt_utc"]
            if actual_handle in inicializadas or handle in inicializadas or timedelta(0) <= edad <= timedelta(minutes=30):
                url = f"https://x.com/{actual_handle}/status/{sid}"
                existente = historial.get(sid, {})
                receipt = existente.get("correo")
                if not receipt:
                    historial[sid] = {"url": url, "detectado_utc": now.isoformat(), "correo": "incierto: envío iniciado"}
                    save_state(state)
                    receipt = send_egarante_email(url, sid)

                video_sha256 = None
                with tempfile.TemporaryDirectory() as tmp_dir:
                    vid_path, vid_hash = download_video_and_hash(post, tmp_dir)
                    if vid_path and vid_hash:
                        video_sha256 = vid_hash
                        try:
                            enviar_video_telegram(
                                vid_path,
                                f"Copia forense @{actual_handle} [{sid}]\nSHA-256 (StopNCII.org):\n{video_sha256}",
                            )
                        except Exception:
                            pass

                info = canales(post.get("urls", []))
                ref_entry = {
                    "url": url,
                    "detectado_utc": now.isoformat(),
                    "correo": receipt,
                }
                if video_sha256:
                    ref_entry["sha256"] = video_sha256
                if post.get("user_id"):
                    ref_entry["user_id"] = post["user_id"]
                historial[sid] = ref_entry
                save_state(state)

                lineas_aviso = [
                    f"Publicación en @{actual_handle}",
                    url,
                    "Certificación: " + receipt,
                ]
                if video_sha256:
                    lineas_aviso.append(f"SHA-256 vídeo (StopNCII.org): {video_sha256}")
                lineas_aviso.extend(info)
                lineas_aviso.extend([
                    "Formulario de X: https://help.x.com/en/forms/safety-and-sensitive-content/private-information",
                    "Borrador para revisar: Solicito que revisen el contenido señalado en esta URL y que lo retiren si vulnera mi intimidad.",
                ])
                avisar("\n".join(lineas_aviso))
            known.add(sid)
            if sid in historial:
                state["vistos"] = sorted(known, key=int)[-2500:]
                save_state(state)
        inicializadas.add(actual_handle)
    activos_final = cuentas_activas(state)
    state["activas"] = activos_final
    state["cuentas_inicializadas"] = sorted(inicializadas & set(activos_final))
    state["vistos"] = sorted(known, key=int)[-2500:]
    state["referencias"] = dict(list(historial.items())[-1500:])
    state["ultimo_ciclo"] = now.isoformat()
    state["latido_diario"] = now.astimezone(MADRID_TZ).date().isoformat()
    state["inicializado"] = bool(inicializadas)
    state["fallos_consecutivos"] = 0 if leidas or not activos_final else state.get("fallos_consecutivos", 0) + 1
    if state["fallos_consecutivos"] == 3:
        avisar("Las fuentes públicas no devolvieron publicaciones en tres ciclos seguidos.")
    save_state(state)


def main():
    cipher()
    state = load_state()
    if TEST_MODE:
        probar()
        return
    ordenes(state)
    sellado = os.getenv("PANEL_ORDEN", "")
    comando = json.loads(cipher().decrypt(sellado.encode(), ttl=86400)) if sellado else {}
    orden = comando.get("orden", "")
    if orden in ("/vigilar", "/quitar"):
        cuenta = comando.get("cuenta", "").strip().lower().lstrip("@")
        avisar(aplicar_orden(state, orden, cuenta))
        save_state(state)
    deadline = time.monotonic() + min(LOOP_SECONDS, 180)
    while True:
        run_cycle(state)
        if time.monotonic() + 45 >= deadline:
            break
        time.sleep(45)


if __name__ == "__main__":
    main()
