"""Poll Emby for newly added movies/episodes and announce them in a Telegram channel.

Requires access to Telegram and Emby.
Items are announced once they are SETTLE_MINUTES old so metadata scraping has
finished; episodes of the same series found in one poll are merged.

The bot also answers OWNER_ID in a private chat: /random, /search, /latest,
/next, /now, /stats (watched state is EMBY_USER's). Magnet links and .torrent
files sent to it become 115 offline downloads; /ag and /nyaa
search Anime Garden / Nyaa and offer each result for download.
"""
import base64
import hashlib
import http.client
import socket
import ssl
from concurrent.futures import ThreadPoolExecutor
import json
import logging
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from datetime import datetime, timedelta, timezone
from html import escape

from downloads import Downloads, btih
from drive115 import Drive, Rejected
from organizer_ui import Organizer
from history_ui import History
from library import Library
from tmdb import credential_path

TG_TOKEN = os.environ["TG_TOKEN"]
TG_CHAT_ID = os.environ["TG_CHAT_ID"]
EMBY_URL = os.environ["EMBY_URL"].rstrip("/")
EMBY_API_URL = (os.getenv("EMBY_API_URL") or EMBY_URL).rstrip("/")
EMBY_API_KEY = os.environ["EMBY_API_KEY"]
DATA_DIR = os.environ.get("DATA_DIR", "/data")
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "300"))
SETTLE_MINUTES = int(os.environ.get("SETTLE_MINUTES", "10"))
OWNER_ID = int(os.environ.get("OWNER_ID", "0"))
EMBY_USER = os.environ.get("EMBY_USER", "")
downloads: Downloads
organizer: Organizer | None = None
history_ui: History | None = None
# OpenList account limited to the 115 offline-download folder
OPENLIST_URL = os.environ.get("OPENLIST_URL", "").rstrip("/")
OPENLIST_CONNECT_IP = os.environ.get("OPENLIST_CONNECT_IP") or None
OPENLIST_USER = os.environ.get("OPENLIST_USER", "")
OPENLIST_PASS = os.environ.get("OPENLIST_PASS", "")
OPENLIST_DIR = os.environ.get("OPENLIST_DIR", "/")
OPENLIST_TOOL = os.environ.get("OPENLIST_TOOL", "115 Open")
OPENLIST_BROWSE = os.environ.get("OPENLIST_BROWSE", "")  # folder link in the "done" message
OFFLINE_FILE = os.path.join(DATA_DIR, "offline.json")

STATE_FILE = os.path.join(DATA_DIR, "state.json")
FIELDS = "DateCreated,ProductionYear,CommunityRating,Genres,ProviderIds,Overview,PremiereDate"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("HongyuBot")


# ---------- state ----------

def load_state() -> dict | None:
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except FileNotFoundError:
        return None


def save_state(state: dict) -> None:
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_FILE)


# ---------- Emby ----------

# Requests for different API hosts must never share a socket or credentials.
_TLS = ssl.create_default_context()
_POOL = {}
_POOL_LOCK = threading.Lock()
_IO = ThreadPoolExecutor(max_workers=6, thread_name_prefix="library")
_FEEDBACK = ThreadPoolExecutor(max_workers=3, thread_name_prefix="feedback")
_cache = {}
_refresh_locks = {k: threading.Lock() for k in ("stats", "latest", "identity", "openlist", "downloads")}


def cached(key, seconds, producer):
    with _refresh_locks[key]:
        expiry, value = _cache.get(key, (0, None))
        if time.monotonic() < expiry:
            return value
        value = producer()
        _cache[key] = (time.monotonic() + seconds, value)
        return value


def api_request(url, *, data=None, headers=None, timeout=8, route=None, retry=False, fresh=False):
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.fragment:
        raise ValueError("API requires HTTPS")
    host, port = parts.hostname, parts.port or 443
    key = host, port, route
    path = parts.path + ("?" + parts.query if parts.query else "")
    method = "POST" if data is not None else "GET"
    for attempt in range(2 if retry else 1):
        c = None
        with _POOL_LOCK:
            pool = _POOL.setdefault(key, [])
            while pool and not fresh:
                saved, conn = pool.pop()
                if time.monotonic() - saved < 24 and conn.sock:
                    c = conn
                    break
                conn.close()
        try:
            if c is None:
                c = http.client.HTTPSConnection(host, port, context=_TLS, timeout=min(4, timeout))
                if route:
                    # Use the private route for transport, but validate the original public IP certificate.
                    raw = socket.create_connection((route, port), timeout=min(4, timeout))
                    try:
                        c.sock = _TLS.wrap_socket(raw, server_hostname=host)
                    except Exception:
                        raw.close()
                        raise
                else:
                    c.connect()
            c.sock.settimeout(timeout)
            c.request(method, path, data, headers or {})
            response = c.getresponse()
            body = response.read()
            status = response.status
            if not fresh and c.sock and not response.will_close:
                with _POOL_LOCK:
                    if len(pool) < 7:
                        pool.append((time.monotonic(), c))
                        c = None
            if status in (502, 503, 504) and retry and not attempt:
                time.sleep(.2)
                continue
            return status, body
        except (OSError, http.client.HTTPException) as e:
            if not retry or attempt or isinstance(e, ssl.SSLCertVerificationError):
                raise urllib.error.URLError(type(e).__name__) from None
        finally:
            if c is not None:
                c.close()


drive = Drive.from_env(transport=api_request)
if not drive.configured:
    drive = None


def emby(path: str, **params) -> dict:
    url = f"{EMBY_API_URL}/emby{path}?{urllib.parse.urlencode(params)}"
    status, body = api_request(url, headers={"X-Emby-Token": EMBY_API_KEY}, retry=True)
    if status != 200:
        raise urllib.error.HTTPError(EMBY_API_URL, status, "Emby API", {}, None)
    return json.loads(body)


def emby_post(path, payload):
    status, _ = api_request(EMBY_API_URL + '/emby' + path, data=json.dumps(payload).encode(),
                            headers={'X-Emby-Token': EMBY_API_KEY, 'Content-Type': 'application/json'},
                            timeout=25, fresh=True)
    if status not in (200, 202, 204):
        raise RuntimeError('Emby scan rejected')


def emby_image(item_id: str) -> bytes | None:
    url = f"{EMBY_API_URL}/emby/Items/{item_id}/Images/Primary?maxWidth=720&quality=85"
    try:
        status, data = api_request(url, headers={"X-Emby-Token": EMBY_API_KEY}, timeout=5)
        return data if status == 200 else None
    except urllib.error.URLError:
        return None


def recent_items(limit: int = 200) -> list[dict]:
    r = emby("/Items", Recursive="true", IncludeItemTypes="Movie,Episode,Series",
             SortBy="DateCreated", SortOrder="Descending", Limit=limit, Fields=FIELDS)
    return r["Items"]


def parse_time(s: str) -> datetime:
    # Emby uses 7 fractional digits; trim to what fromisoformat accepts
    s = s.rstrip("Z")
    if "." in s:
        head, frac = s.split(".", 1)
        s = f"{head}.{frac[:6]}"
    return datetime.fromisoformat(s).replace(tzinfo=timezone.utc)


# ---------- Telegram ----------

def telegram(method: str, fields: dict, photo: bytes | None = None) -> dict:
    url = f"https://api.telegram.org/bot{TG_TOKEN}/{method}"
    for _ in range(3):
        if photo is None:
            req = urllib.request.Request(url, data=json.dumps(fields, ensure_ascii=False).encode(),
                                         headers={"Content-Type": "application/json"})
        else:
            boundary = uuid.uuid4().hex
            body = b""
            for k, v in fields.items():
                if isinstance(v, (dict, list)):
                    v = json.dumps(v, ensure_ascii=False)
                body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n"
                         f"{v}\r\n").encode()
            body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; "
                     f"filename=\"poster.jpg\"\r\nContent-Type: image/jpeg\r\n\r\n").encode()
            body += photo + f"\r\n--{boundary}--\r\n".encode()
            req = urllib.request.Request(url, data=body,
                                         headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        status, raw = api_request(url, data=req.data, headers=dict(req.header_items()),
                                  timeout=65 if method == "getUpdates" else (25 if photo else 9),
                                  retry=method in ("getMe", "getUpdates", "getFile"))
        r = json.loads(raw)
        if status == 200 and r.get("ok"):
            return r["result"]
        retry = r.get("parameters", {}).get("retry_after")
        if status == 429 and retry and method not in ("sendChatAction", "answerCallbackQuery"):
            time.sleep(retry + 1)
            continue
        raise RuntimeError(f"telegram {method}: {r.get('description')}")
    raise RuntimeError(f"telegram {method}: retries exhausted")


def post(caption: str, image_item_id: str | None) -> None:
    photo = emby_image(image_item_id) if image_item_id else None
    if photo:
        telegram("sendPhoto", {"chat_id": TG_CHAT_ID, "caption": caption, "parse_mode": "HTML"}, photo)
    else:
        telegram("sendMessage", {"chat_id": TG_CHAT_ID, "text": caption, "parse_mode": "HTML",
                                 "link_preview_options": {"is_disabled": True}})


# ---------- formatting ----------

def clip(text: str, n: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


def rating(item: dict) -> str:
    r = item.get("CommunityRating")
    return f"⭐ {r:.1f}" if r else ""


def tmdb_link(item: dict, kind: str) -> str:
    tid = (item.get("ProviderIds") or {}).get("Tmdb")
    return f'<a href="https://www.themoviedb.org/{kind}/{tid}">TMDB</a>' if tid else ""


def tags(*words: str) -> str:
    return " ".join("#" + "".join(ch for ch in w if ch.isalnum() or ch == "_") for w in words if w)


def ep_code(e: dict) -> str:
    s, n = e.get("ParentIndexNumber"), e.get("IndexNumber")
    if n is None:
        return ""
    return f"S{s:02d}E{n:02d}" if s is not None else f"E{n:02d}"


def format_movie(m: dict) -> str:
    title = escape(m["Name"]) + (f" ({m['ProductionYear']})" if m.get("ProductionYear") else "")
    meta = " · ".join(x for x in [rating(m), " / ".join(m.get("Genres", [])[:3])] if x)
    lines = [f"🎬 <b>{title}</b>"]
    if meta:
        lines.append(escape(meta))
    if m.get("Overview"):
        lines += ["", escape(clip(m["Overview"], 400))]
    lines += ["", " ".join(x for x in [tags("电影入库"), tmdb_link(m, "movie")] if x)]
    return "\n".join(lines)


def format_series(series: dict | None, eps: list[dict], is_new: bool) -> str:
    eps = sorted(eps, key=lambda e: (e.get("ParentIndexNumber") or 0, e.get("IndexNumber") or 0))
    name = (series or {}).get("Name") or eps[0].get("SeriesName", "未知剧集")
    head = "🆕 新番入库" if is_new else "📺 剧集更新"
    codes = [ep_code(e) for e in eps if ep_code(e)]
    span = codes[0] if len(codes) == 1 else (f"{codes[0]}–{codes[-1]}" if codes else "")
    lines = [f"{head}｜<b>{escape(name)}</b>" + (f"  {span}" if span else "")]
    meta = " · ".join(x for x in [rating(series or {}), " / ".join((series or {}).get("Genres", [])[:3])] if x)
    if meta:
        lines.append(escape(meta))
    lines.append("")
    if is_new and series and series.get("Overview"):
        lines += [escape(clip(series["Overview"], 300)), ""]
    shown = eps[:8]
    for e in shown:
        line = f"• {ep_code(e)} {escape(e['Name'])}".rstrip()
        lines.append(line)
    if len(eps) > len(shown):
        lines.append(f"…共 {len(eps)} 集")
    if len(eps) == 1 and not is_new and eps[0].get("Overview"):
        lines += ["", escape(clip(eps[0]["Overview"], 250))]
    lines += ["", " ".join(x for x in [tags("新番入库" if is_new else "剧集更新", name), tmdb_link(series or {}, "tv")] if x)]
    caption = "\n".join(lines)
    return caption if len(caption) <= 1024 else caption[:1020] + "…"


# ---------- bot commands ----------

HELP = """💾 发磁力链接或 .torrent 文件 — 存到 115
📥 /dl — 当前下载
📜 /history — 最近下载
☁️ /115 — 容量及离线配额
🌸 /ag [关键词] — Anime Garden 最新 / 搜索
🐱 /nyaa [关键词] — Nyaa 最新 / 搜索
🎲 /random — 随机一部没看完的（/random 番 或 /random 影）
🔍 /search 关键词 — 搜片库
🆕 /latest — 最近入库
⏭ /next — 接着看
👀 /now — 谁在看什么
📊 /stats — 片库统计"""

KINDS = {"番": "Series", "剧": "Series", "anime": "Series", "影": "Movie", "电影": "Movie", "film": "Movie"}
_ids: dict[str, str] = {}


def user_id() -> str:
    with _refresh_locks["identity"]:
        if "user" not in _ids:
            user = next(u["Id"] for u in emby("/Users") if u["Name"] == EMBY_USER)
            _ids["server"] = emby("/System/Info")["Id"]
            _ids["user"] = user
        return _ids["user"]


def item_url(item_id: str) -> str:
    user_id()
    return f"{EMBY_URL}/web/index.html#!/item?id={item_id}&serverId={_ids['server']}"


def say(chat_id: int, text: str, buttons: list | None = None, image_item_id: str | None = None) -> None:
    fields = {"chat_id": chat_id, "parse_mode": "HTML"}
    if buttons:
        fields["reply_markup"] = {"inline_keyboard": buttons}
    photo = emby_image(image_item_id) if image_item_id else None
    if photo:
        telegram("sendPhoto", {**fields, "caption": text[:1024]}, photo)
    else:
        telegram("sendMessage", {**fields, "text": text, "link_preview_options": {"is_disabled": True}})


def user_items(**params) -> dict:
    params.setdefault("Recursive", "true")
    params.setdefault("Fields", FIELDS)
    return emby(f"/Users/{user_id()}/Items", **params)


def card(chat_id: int, item: dict, extra_buttons: list | None = None) -> None:
    if item["Type"] == "Movie":
        text = format_movie(item)
    else:
        title = escape(item["Name"]) + (f" ({item['ProductionYear']})" if item.get("ProductionYear") else "")
        meta = " · ".join(x for x in [rating(item), " / ".join(item.get("Genres", [])[:3])] if x)
        ud = item.get("UserData") or {}
        progress = f"未看 {ud['UnplayedItemCount']} 集" if ud.get("UnplayedItemCount") else ("已看完" if ud.get("Played") else "")
        lines = [f"📺 <b>{title}</b>"] + [escape(x) for x in (meta, progress) if x]
        if item.get("Overview"):
            lines += ["", escape(clip(item["Overview"], 400))]
        link = tmdb_link(item, "tv")
        if link:
            lines += ["", link]
        text = "\n".join(lines)
    buttons = [[{"text": "▶️ 在 Emby 打开", "url": item_url(item["Id"])}]] + (extra_buttons or [])
    say(chat_id, text, buttons, item["Id"])


def cmd_random(chat_id: int, kind: str) -> None:
    types = KINDS.get(kind.lower(), "Movie,Series") if kind else "Movie,Series"
    items = user_items(IncludeItemTypes=types, IsPlayed="false", SortBy="Random", Limit=1)["Items"]
    if not items:
        say(chat_id, "全都看过了？厉害。")
        return
    card(chat_id, items[0], [[{"text": "🎲 再来一个", "callback_data": f"rand:{kind}"}]])


def cmd_search(chat_id: int, term: str) -> None:
    items = user_items(SearchTerm=term, IncludeItemTypes="Movie,Series", Limit=10)["Items"]
    if not items:
        say(chat_id, f"没找到「{escape(term)}」。")
    elif len(items) == 1:
        card(chat_id, items[0])
    else:
        say(chat_id, f"「{escape(term)}」找到 {len(items)} 个：", [[{
            "text": ("🎬 " if i["Type"] == "Movie" else "📺 ") + i["Name"] + (f" ({i['ProductionYear']})" if i.get("ProductionYear") else ""),
            "callback_data": f"item:{i['Id']}"}] for i in items])


def cmd_latest(chat_id: int) -> None:
    lines, seen = [], set()
    def list_new():
        return emby("/Items", Recursive="true", IncludeItemTypes="Movie,Episode",
                    Fields="DateCreated", EnableImages="false", EnableUserData="false",
                    SortBy="DateCreated", SortOrder="Descending", Limit=60)["Items"]
    for i in cached("latest", 45, list_new):
        key = i.get("SeriesId") or i["Id"]
        if i["Type"] == "Series" or key in seen:
            continue
        seen.add(key)
        day = parse_time(i["DateCreated"]).astimezone().strftime("%m-%d")
        name = i.get("SeriesName") or i["Name"]
        lines.append(f"<code>{day}</code> {'🎬' if i['Type'] == 'Movie' else '📺'} {escape(name)}"
                     + (f" {ep_code(i)}" if i["Type"] == "Episode" else ""))
        if len(lines) == 12:
            break
    say(chat_id, "🆕 <b>最近入库</b>\n" + "\n".join(lines or ["（空）"]))


def cmd_next(chat_id: int) -> None:
    items = emby("/Shows/NextUp", UserId=user_id(), Limit=10)["Items"]
    resume = user_items(Filters="IsResumable", SortBy="DatePlayed", SortOrder="Descending",
                        IncludeItemTypes="Movie", Limit=5)["Items"]
    buttons = [[{"text": f"📺 {e.get('SeriesName')} {ep_code(e)}", "url": item_url(e["Id"])}] for e in items]
    buttons += [[{"text": f"🎬 {m['Name']}", "url": item_url(m["Id"])}] for m in resume]
    say(chat_id, "⏭ <b>接着看</b>" if buttons else "没有在追的东西。", buttons)


def cmd_now(chat_id: int) -> None:
    lines = []
    for s in emby("/Sessions"):
        np = s.get("NowPlayingItem")
        if not np:
            continue
        name = f"{np.get('SeriesName')} {ep_code(np)}" if np.get("SeriesName") else np["Name"]
        ps = s.get("PlayState") or {}
        pct = f" {100 * ps.get('PositionTicks', 0) // np['RunTimeTicks']}%" if np.get("RunTimeTicks") else ""
        state = "⏸" if ps.get("IsPaused") else "▶️"
        lines.append(f"{state} <b>{escape(s.get('UserName', '?'))}</b>：{escape(name)}{pct}\n    <i>{escape(s.get('DeviceName', ''))} · {escape(s.get('Client', ''))}</i>")
    say(chat_id, "👀 <b>正在播放</b>\n" + "\n".join(lines) if lines else "现在没人在看。")


def stats_text() -> str:
    week = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
    counts = _IO.submit(emby, "/Items/Counts")
    recent = {t: _IO.submit(emby, "/Items", Recursive="true", IncludeItemTypes=t,
                            MinDateCreated=week, Limit=0) for t in ("Movie", "Episode")}
    watched = {t: _IO.submit(user_items, IncludeItemTypes=t, IsPlayed="true", Limit=0, Fields="")
               for t in ("Episode", "Movie")}
    c = counts.result()
    added = {t: f.result()["TotalRecordCount"] for t, f in recent.items()}
    watched_eps = watched["Episode"].result()["TotalRecordCount"]
    watched_mov = watched["Movie"].result()["TotalRecordCount"]
    pct = lambda a, b: f"{100 * a / b:.0f}%" if b else "-"
    return "\n".join([
        "📊 <b>紅玉片库</b>",
        f"🎬 电影 {c['MovieCount']}　📺 剧集 {c['SeriesCount']}　🎞 单集 {c['EpisodeCount']}",
        f"🆕 近 7 天入库：{added['Movie']} 部电影、{added['Episode']} 集",
        f"✅ {escape(EMBY_USER)} 已看：电影 {watched_mov}（{pct(watched_mov, c['MovieCount'])}）、"
        f"单集 {watched_eps}（{pct(watched_eps, c['EpisodeCount'])}）",
    ])


def cmd_stats(chat_id: int) -> None:
    say(chat_id, cached("stats", 120, stats_text))


# ---------- 115 offline download (via OpenList) ----------

MAGNET_RE = re.compile(r"magnet:\?xt=urn:btih:[0-9A-Za-z]{32,40}[^\s]*")


class OfflineError(RuntimeError):
    pass


_cooldown_until = 0.0


def openlist(path: str, payload: dict, token: str | None = None) -> dict:
    global _cooldown_until
    create = path == "/api/fs/add_offline_download"
    read = path.startswith("/api/task/offline_download/info?") or path == "/api/fs/list"
    if (create or path == "/api/fs/list") and time.monotonic() < _cooldown_until:
        raise OfflineError("115 授权失效或刷新受限，已暂停请求，请稍后再试。")
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = token
    try:
        status, body = api_request(OPENLIST_URL + path, data=json.dumps(payload).encode(), headers=headers,
                                   route=OPENLIST_CONNECT_IP, timeout=12 if create else 6,
                                   retry=read, fresh=create)
        result = json.loads(body)
        if not isinstance(result, dict) or not isinstance(result.get("code"), int):
            raise ValueError("invalid response")
        if status >= 500 or (status != 200 and result["code"] != status):
            raise ValueError("upstream proxy error")
    except (urllib.error.URLError, ValueError):
        if create:
            raise OfflineError("没有收到 115 的提交确认。请先检查云下载列表，避免重复提交。") from None
        raise OfflineError("OpenList 暂时无法连接，请稍后再试。") from None
    message = str(result.get("message", ""))
    if "40140120" in message or "refresh_token 无效" in message:
        _cooldown_until = time.monotonic() + 300
        raise OfflineError("OpenList 的 115 授权已失效，请重新授权 115 Open 后再试。")
    if result["code"] == 429 or "40140117" in message or "刷新过于频繁" in message:
        _cooldown_until = time.monotonic() + 300
        raise OfflineError("115 提示刷新过于频繁，已暂停提交和目录刷新 5 分钟。请稍后查看云下载。")
    return result


def openlist_token(refresh: bool = False) -> str:
    with _refresh_locks["openlist"]:
        if refresh or "openlist" not in _ids:
            r = openlist("/api/auth/login", {"username": OPENLIST_USER, "password": OPENLIST_PASS})
            if r.get("code") != 200:
                raise OfflineError("OpenList 登录失败，本次请求未发送。")
            _ids["openlist"] = r["data"]["token"]
        return _ids["openlist"]


def add_offline(urls: list[str]) -> list[dict]:
    payload = {"urls": urls, "path": OPENLIST_DIR, "tool": OPENLIST_TOOL, "delete_policy": "delete_never"}
    r = openlist("/api/fs/add_offline_download", payload, openlist_token())
    if r.get("code") == 401:  # Only an explicit auth rejection is safe to resubmit.
        r = openlist("/api/fs/add_offline_download", payload, openlist_token(refresh=True))
    if r.get("code") != 200:
        raise OfflineError(f"OpenList 拒绝了提交（{r.get('code')}），请检查 115 授权或配额。")
    tasks = (r.get("data") or {}).get("tasks") or []
    if len(tasks) != len(urls) or any(not isinstance(t, dict) or not t.get("id") for t in tasks):
        raise OfflineError("115 未返回全部任务编号，请先检查云下载，避免重复提交。")
    return tasks


def _bdecode(data: bytes, i: int = 0):
    """Decode one bencoded value at i; returns (value, end). Dict values keep their raw span."""
    c = data[i:i + 1]
    if c == b"i":
        end = data.index(b"e", i)
        return int(data[i + 1:end]), end + 1
    if c == b"l":
        i, out = i + 1, []
        while data[i:i + 1] != b"e":
            v, i = _bdecode(data, i)
            out.append(v)
        return out, i + 1
    if c == b"d":
        i, out = i + 1, {}
        while data[i:i + 1] != b"e":
            k, i = _bdecode(data, i)
            start = i
            v, i = _bdecode(data, i)
            out[k] = (v, data[start:i])
        return out, i + 1
    colon = data.index(b":", i)
    n = int(data[i:colon])
    return data[colon + 1:colon + 1 + n], colon + 1 + n


def torrent_to_magnet(data: bytes) -> str:
    meta, _ = _bdecode(data)
    info, raw = meta[b"info"]
    name = info.get(b"name", (b"", b""))[0].decode("utf-8", "replace")
    return f"magnet:?xt=urn:btih:{hashlib.sha1(raw).hexdigest()}&dn={urllib.parse.quote(name)}"


def tg_file(file_id: str) -> bytes:
    path = telegram("getFile", {"file_id": file_id})["file_path"]
    with urllib.request.urlopen(f"https://api.telegram.org/file/bot{TG_TOKEN}/{path}", timeout=60) as resp:
        return resp.read()


def magnet_name(url: str) -> str:
    """dn from the link, else the title seen in /ag or /nyaa results, else a placeholder."""
    q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    if q.get("dn"):
        return q["dn"][0]
    key = btih(url)
    if not key:
        return "未识别的磁力链接"
    return _titles.get(key) or f"（名字等 115 解析，{key[:8]}）"


offline_lock = threading.Lock()


def load_offline() -> dict:
    try:
        with open(OFFLINE_FILE) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def save_offline(tasks: dict) -> None:
    tmp = OFFLINE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(tasks, f, ensure_ascii=False)
    os.replace(tmp, OFFLINE_FILE)


def progress(chat_id: int):
    try:
        return telegram("sendMessage", {"chat_id": chat_id, "text": "正在提交到 115，请勿重复发送…"})["message_id"]
    except Exception:
        return None  # feedback is optional


def cmd_offline(chat_id: int, urls: list[str]) -> None:
    if drive:
        for url in urls:
            key = btih(url)
            if not key:
                say(chat_id, "无效的 BTIH，请检查磁力链接。")
                continue
            note = downloads.submit(chat_id, url, magnet_name(url))
            if note:
                say(chat_id, note)
        return
    if not (OPENLIST_URL and OPENLIST_USER and OPENLIST_PASS):
        say(chat_id, "还没配置 OpenList 账号，存不了 115。")
        return
    ack = _FEEDBACK.submit(progress, chat_id)
    try:
        tasks = add_offline(urls)
        with offline_lock:
            tracked = load_offline()
            for task, url in zip(tasks, urls):
                tracked[task["id"]] = {"name": magnet_name(url), "chat_id": chat_id, "added": time.time()}
            save_offline(tracked)
            downloads.legacy(tracked)
        names = "\n".join(f"• {escape(magnet_name(u))}" for u in urls)
        message = f"💾 已提交 115 离线下载（{len(urls)} 个），完成后通知你：\n{names}"
    except OfflineError as exc:
        message = "⚠️ " + escape(str(exc))
    except Exception as exc:
        log.warning("offline result uncertain: %s", type(exc).__name__)
        message = "⚠️ 未能确认任务状态，请先检查 115 云下载列表，避免重复提交。"
    message_id = ack.result()
    if message_id:
        try:
            telegram("editMessageText", {"chat_id": chat_id, "message_id": message_id,
                                         "text": message, "parse_mode": "HTML"})
            return
        except Exception:
            pass
    say(chat_id, message)


_reported: set[str] = set()  # 云下载 entries already announced, so two tasks never claim one file


def new_downloads(since: float) -> list[dict]:
    """Entries in the download folder created after the task was submitted, newest first."""
    def fetch():
        payload = {"path": OPENLIST_DIR, "refresh": True, "per_page": 0}
        result = openlist("/api/fs/list", payload, openlist_token())
        if result.get("code") == 401:
            result = openlist("/api/fs/list", payload, openlist_token(refresh=True))
        if result.get("code") != 200:
            raise OfflineError("无法读取 115 云下载目录。")
        return result
    r = cached("downloads", 55, fetch)
    out = []
    for f in (r.get("data") or {}).get("content") or []:
        created = datetime.fromisoformat(f.get("created") or f["modified"]).timestamp()
        if created >= since - 120 and f["name"] not in _reported:
            out.append(f)
    return sorted(out, key=lambda f: f.get("created") or f["modified"], reverse=True)


def pick_files(t: dict) -> list[dict]:
    files = new_downloads(t["added"])
    name = t["name"].lower()
    # prefer the entry whose name overlaps the submitted name; otherwise the newest one
    same = [f for f in files if f["name"].lower() in name or name in f["name"].lower()]
    return same[:1] or files[:1]


# tache task states
SUCCEEDED, CANCELED, FAILED = 2, 4, 7
STALL_SECONDS = 2 * 3600  # warn once when a task is still at 0% after this long
# errors meaning OpenList lost the task while 115 may still be downloading it
LOST_ERRORS = ("已经存在", "重复", "already exist", "failed to get status")


def task_info(tid: str) -> dict:
    r = openlist(f"/api/task/offline_download/info?tid={urllib.parse.quote(tid)}", {}, openlist_token())
    if r.get("code") == 401:
        r = openlist(f"/api/task/offline_download/info?tid={urllib.parse.quote(tid)}", {}, openlist_token(refresh=True))
    return r


def check_offline() -> None:
    with offline_lock:
        tracked = load_offline()
    for tid, t in list(tracked.items()):
        if t.get("watch"):
            check_watched(tid, t)
            continue
        r = task_info(tid)
        info = r.get("data") or {}
        # only OpenList's own answer means the task is gone; a proxy/network 404 is retried next round
        if r.get("message") == "task not found" or time.time() - t["added"] > 7 * 86400:
            msg = f"⚠️ 找不到这个下载任务了（OpenList 可能重启过），去 115 看一眼吧：\n{escape(t['name'])}"
        elif r.get("code") != 200:
            continue
        elif info.get("state") not in (SUCCEEDED, CANCELED, FAILED):
            if not info.get("progress") and not t.get("stalled") and time.time() - t["added"] > STALL_SECONDS:
                say(t["chat_id"], f"⏳ 下载 {STALL_SECONDS // 3600} 小时了还是 0%，可能没人做种：\n<b>{escape(t['name'])}</b>\n"
                                  "任务会继续挂着，有进展了再通知你；不想等就去 115 删掉。")
                with offline_lock:
                    tracked = load_offline()
                    if tid in tracked:
                        tracked[tid]["stalled"] = True
                        save_offline(tracked)
            continue
        elif info["state"] == SUCCEEDED:
            took = ""
            try:  # Go timestamps carry nanoseconds; keep what fromisoformat understands
                start, end = (datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", info[k]))
                              for k in ("start_time", "end_time"))
                secs = (end - start).total_seconds()
                took = f" · 用时 {int(secs // 60)} 分 {int(secs % 60)} 秒"
            except (TypeError, ValueError, KeyError):
                pass
            size = f"{_human(info['total_bytes'])}" if info.get("total_bytes") else ""
            try:
                files = pick_files(t)
            except Exception:
                log.exception("listing downloads failed")
                files = []
            _reported.update(f["name"] for f in files)
            name = files[0]["name"] + ("/" if files[0]["is_dir"] else "") if files else t["name"]
            msg = f"✅ 115 下载完成：\n<b>{escape(name)}</b>\n{size}{took}".rstrip()
        elif any(k in (info.get("error") or "") for k in LOST_ERRORS):
            # OpenList stopped tracking (status lookups failed, then its retry re-added the
            # link and 115 refused the duplicate) but the 115 task itself keeps going
            watch = not t["name"].startswith("（")
            if watch:
                msg = (f"👀 OpenList 跟丢了这个任务，115 那边应该还在下（也可能是死种）：\n<b>{escape(t['name'])}</b>\n"
                       "我改成盯着云下载文件夹，文件出现了就通知你，7 天还没有就告诉你。")
            else:
                msg = (f"⚠️ OpenList 跟丢了这个任务，而且不知道它的名字，没法帮你盯：\n<b>{escape(t['name'])}</b>\n"
                       "进度去 115 的云下载列表看。")
            say(t["chat_id"], msg)
            with offline_lock:
                tracked = load_offline()
                if watch and tid in tracked:
                    tracked[tid]["watch"] = True
                    downloads.legacy({tid: tracked[tid]})
                else:
                    tracked.pop(tid, None)
                    downloads.legacy_end(tid, "unknown")
                save_offline(tracked)
            continue
        else:
            msg = f"❌ 115 下载失败：\n<b>{escape(t['name'])}</b>\n{escape(info.get('error') or '已取消')}"
        buttons = [[{"text": "📂 打开 115", "url": OPENLIST_BROWSE}]] if OPENLIST_BROWSE and "✅" in msg else None
        say(t["chat_id"], msg, buttons)
        downloads.legacy_end(tid, "done" if msg.startswith("✅") else "failed" if msg.startswith("❌") else "unknown")
        with offline_lock:
            tracked = load_offline()
            tracked.pop(tid, None)
            save_offline(tracked)


def check_watched(tid: str, t: dict) -> None:
    """A task OpenList lost: done once a matching entry shows up in the download folder."""
    name = t["name"].lower()
    files = [f for f in new_downloads(t["added"]) if f["name"].lower() in name or name in f["name"].lower()]
    if files:
        f = files[0]
        _reported.add(f["name"])
        msg = f"✅ 115 下载完成：\n<b>{escape(f['name'] + ('/' if f['is_dir'] else ''))}</b>"
        buttons = [[{"text": "📂 打开 115", "url": OPENLIST_BROWSE}]] if OPENLIST_BROWSE else None
    elif time.time() - t["added"] > 7 * 86400:
        msg, buttons = f"💀 7 天了还没下好，多半是死种，去 115 删掉吧：\n<b>{escape(t['name'])}</b>", None
    else:
        return
    say(t["chat_id"], msg, buttons)
    downloads.legacy_end(tid, "done" if files else "unknown")
    with offline_lock:
        tracked = load_offline()
        tracked.pop(tid, None)
        save_offline(tracked)


def offline_loop() -> None:
    while True:
        try:
            check_offline()
        except Exception:
            log.exception("offline check failed")
        time.sleep(60)


# ---------- torrent search (Anime Garden / Nyaa) ----------

PAGE_SIZE = 8
SOURCES = {"ag": "🌸 Anime Garden", "nyaa": "🐱 Nyaa"}
_queries: dict[str, str] = {}      # short key -> search text (callback_data is limited to 64 bytes)
_nyaa_cache: dict[str, list] = {}  # Nyaa RSS has no paging; one fetch serves every page
_titles: dict[str, str] = {}       # info hash -> title, for naming offline tasks


def _get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.read()


def _hex_hash(btih: str) -> str:
    return base64.b32decode(btih.upper()).hex() if len(btih) == 32 else btih.lower()


def _magnet(btih: str, title: str) -> str:
    base = f"magnet:?xt=urn:btih:{btih}"
    full = f"{base}&dn={urllib.parse.quote(title)}"
    return full if len(full) <= 256 else base


def _human(n: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TiB"


def search_ag(query: str, page: int) -> tuple[list[dict], bool]:
    url = f"https://api.animes.garden/resources?page={page}&pageSize={PAGE_SIZE}"
    if query:
        url += "&search=" + urllib.parse.quote(query)
    d = json.loads(_get(url))
    out = []
    for r in d["resources"]:
        key = btih(r["magnet"])
        if not key:
            continue
        out.append({
            "title": r["title"],
            "hash": key,
            "meta": " · ".join(x for x in [(r.get("fansub") or r.get("publisher") or {}).get("name"),
                                           _human(r.get("size") or 0), r.get("type")] if x),
            "time": datetime.fromisoformat(r["createdAt"].replace("Z", "+00:00")),
        })
    return out, not d["pagination"].get("complete", True)


def search_nyaa(query: str, page: int) -> tuple[list[dict], bool]:
    if query not in _nyaa_cache or page == 1:
        ns = {"nyaa": "https://nyaa.si/xmlns/nyaa"}
        root = ET.fromstring(_get("https://nyaa.si/?page=rss&c=1_0&f=0&q=" + urllib.parse.quote(query)))
        _nyaa_cache[query] = [{
            "title": it.findtext("title"),
            "hash": it.findtext("nyaa:infoHash", namespaces=ns).lower(),
            "meta": f"{it.findtext('nyaa:size', namespaces=ns)} · 🌱{it.findtext('nyaa:seeders', namespaces=ns)}"
                    + (" · ✅" if it.findtext("nyaa:trusted", namespaces=ns) == "Yes" else ""),
            # Nyaa dates end in "-0000", which parses as naive; they are UTC
            "time": parsedate_to_datetime(it.findtext("pubDate")).replace(tzinfo=timezone.utc),
        } for it in root.iter("item")]
    items = _nyaa_cache[query]
    start = (page - 1) * PAGE_SIZE
    return items[start:start + PAGE_SIZE], len(items) > start + PAGE_SIZE


def torrent_page(source: str, query: str, page: int) -> tuple[str, list]:
    items, more = (search_ag if source == "ag" else search_nyaa)(query, page)
    head = f"<b>{SOURCES[source]}</b>「{escape(query) if query else '最新'}」第 {page} 页"
    if not items:
        return head + "\n\n没有结果。", []
    lines = [head]
    for i, it in enumerate(items, 1):
        _titles[it["hash"]] = it["title"]
        lines += ["", f"<b>{i}.</b> {escape(clip(it['title'], 110))}",
                  f"    {escape(it['meta'])} · {it['time'].astimezone().strftime('%m-%d %H:%M')}",
                  f"    <code>magnet:?xt=urn:btih:{it['hash']}</code>"]
    while len(_titles) > 2000:
        _titles.pop(next(iter(_titles)))
    key = hashlib.sha1(query.encode()).hexdigest()[:10]
    _queries[key] = query
    pairs = []
    for i, it in enumerate(items, 1):
        pairs += [{"text": f"💾 {i}", "callback_data": f"dl:{it['hash']}"},
                  {"text": f"📋 {i}", "copy_text": {"text": _magnet(it["hash"], it["title"])}}]
    buttons = [pairs[i:i + 4] for i in range(0, len(pairs), 4)]
    nav = []
    if page > 1:
        nav.append({"text": "⬅️ 上一页", "callback_data": f"pg:{source}:{page - 1}:{key}"})
    if more:
        nav.append({"text": "下一页 ➡️", "callback_data": f"pg:{source}:{page + 1}:{key}"})
    if nav:
        buttons.append(nav)
    return "\n".join(lines), buttons


def cmd_torrents(chat_id: int, source: str, query: str, page: int = 1, edit_msg: int | None = None) -> None:
    text, buttons = torrent_page(source, query, page)
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
               "link_preview_options": {"is_disabled": True}, "reply_markup": {"inline_keyboard": buttons}}
    if edit_msg:
        telegram("editMessageText", {**payload, "message_id": edit_msg})
    else:
        telegram("sendMessage", payload)


def on_update(u: dict) -> None:
    if "callback_query" in u:
        cq = u["callback_query"]
        _FEEDBACK.submit(telegram, "answerCallbackQuery", {"callback_query_id": cq["id"]})
        chat_id = cq["message"]["chat"]["id"]
        action, _, arg = cq["data"].partition(":")
        if action in ('remove', 'rm'):
            if history_ui and chat_id == OWNER_ID == cq.get('from', {}).get('id'):
                history_ui.click(cq['message']['message_id'], action, arg)
        elif action in ('org', 'sort'):
            if organizer and chat_id == OWNER_ID == cq.get('from', {}).get('id'):
                organizer.click(cq['message']['message_id'], action, arg)
        elif action == "rand":
            cmd_random(chat_id, arg)
        elif action == "dl":
            cmd_offline(chat_id, [f"magnet:?xt=urn:btih:{arg}"])
        elif action == "pg":
            source, page, key = arg.split(":")
            if key not in _queries:
                say(chat_id, "搜索过期了，重新搜一次吧。")
            else:
                cmd_torrents(chat_id, source, _queries[key], int(page), cq["message"]["message_id"])
        elif action == "item":
            card(chat_id, user_items(Ids=arg)["Items"][0])
        return
    msg = u["message"]
    chat_id, text = msg["chat"]["id"], (msg.get("text") or msg.get("caption") or "").strip()
    _FEEDBACK.submit(telegram, "sendChatAction", {"chat_id": chat_id, "action": "typing"})
    if organizer and chat_id == OWNER_ID and text and organizer.reply(msg, text):
        return
    doc = msg.get("document") or {}
    if doc.get("file_name", "").lower().endswith(".torrent"):
        cmd_offline(chat_id, [torrent_to_magnet(tg_file(doc["file_id"]))])
        return
    magnets = MAGNET_RE.findall(text)
    if magnets:
        cmd_offline(chat_id, magnets)
        return
    cmd, _, arg = text.partition(" ")
    cmd, arg = cmd.split("@")[0].lower(), arg.strip()
    if cmd in ("/dl", "/history"):
        prefix = ""
        if drive and cmd == "/dl":
            try:
                downloads.poll()
            except Rejected as exc:
                prefix = escape(str(exc)) + "，以下为上次状态。\n"
            except Exception:
                prefix = "115 查询失败，以下为上次状态。\n"
        buttons = history_ui.buttons() if history_ui and chat_id == OWNER_ID and cmd == '/history' else None
        say(chat_id, prefix + downloads.listing(chat_id, history=cmd == "/history"), buttons)
    elif cmd == "/115":
        if not drive:
            say(chat_id, "请先配置 115 独立授权。")
            return
        try:
            usage = drive.usage()
        except Rejected as exc:
            usage = str(exc)
        except Exception:
            usage = "115 容量及配额暂时不可用，请稍后再试。"
        say(chat_id, escape(usage))
    elif cmd == "/random":
        cmd_random(chat_id, arg)
    elif cmd in ("/ag", "/nyaa"):
        cmd_torrents(chat_id, cmd[1:], arg)
    elif cmd == "/search" and arg:
        cmd_search(chat_id, arg)
    elif cmd == "/latest":
        cmd_latest(chat_id)
    elif cmd == "/next":
        cmd_next(chat_id)
    elif cmd == "/now":
        cmd_now(chat_id)
    elif cmd == "/stats":
        cmd_stats(chat_id)
    elif text and not text.startswith("/"):
        cmd_search(chat_id, text)
    else:
        say(chat_id, HELP)


def register_commands() -> None:
    telegram("setMyCommands", {"scope": {"type": "chat", "chat_id": OWNER_ID}, "commands": [
        {"command": "dl", "description": "当前下载"},
        {"command": "history", "description": "最近下载"},
        {"command": "115", "description": "容量及离线配额"},
        {"command": "ag", "description": "Anime Garden 最新 / 搜索"},
        {"command": "nyaa", "description": "Nyaa 最新 / 搜索"},
        {"command": "random", "description": "随机一部没看完的"},
        {"command": "search", "description": "搜片库"},
        {"command": "latest", "description": "最近入库"},
        {"command": "next", "description": "接着看"},
        {"command": "now", "description": "谁在看什么"},
        {"command": "stats", "description": "片库统计"},
    ]})
    log.info("bot commands enabled")


def bot_loop() -> None:
    _FEEDBACK.submit(register_commands)
    offset = None
    # Long polling runs independently of the command and feedback workers.
    while True:
        try:
            updates = telegram("getUpdates", {"offset": offset, "timeout": 50,
                                              "allowed_updates": ["message", "callback_query"]})
        except Exception:
            log.exception("getUpdates failed")
            time.sleep(2)
            continue
        for u in updates:
            offset = u["update_id"] + 1
            src = u.get("message") or u.get("callback_query") or {}
            if src.get("from", {}).get("id") != OWNER_ID:
                continue
            # Emby is a slow round trip away; don't make later commands wait
            threading.Thread(target=run_update, args=(u,), daemon=True).start()


def run_update(u: dict) -> None:
    start = time.monotonic()
    try:
        on_update(u)
    except Exception as e:
        log.warning("command failed: %s", type(e).__name__)
        try:
            say(OWNER_ID, "请求失败，请稍后再试。")
        except Exception:
            pass
    finally:
        log.info("command elapsed=%.2fs", time.monotonic() - start)


# ---------- main loop ----------

def announce(items: list[dict]) -> None:
    movies = [i for i in items if i["Type"] == "Movie"]
    new_series = {i["Id"]: i for i in items if i["Type"] == "Series"}
    episodes: dict[str, list[dict]] = {}
    for i in items:
        if i["Type"] == "Episode" and i.get("SeriesId"):
            episodes.setdefault(i["SeriesId"], []).append(i)

    for m in movies:
        post(format_movie(m), m["Id"])
        log.info("announced movie %s", m["Name"])
        time.sleep(2)

    for sid in set(episodes) | set(new_series):
        series = new_series.get(sid)
        if series is None:
            try:
                series = emby("/Items", Ids=sid, Fields=FIELDS)["Items"][0]
            except (IndexError, urllib.error.URLError):
                series = None
        eps = episodes.get(sid, [])
        if not eps and series is None:
            continue
        post(format_series(series, eps, sid in new_series), sid)
        log.info("announced series %s (%d eps, new=%s)", (series or {}).get("Name"), len(eps), sid in new_series)
        time.sleep(2)


def poll(state: dict) -> None:
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=SETTLE_MINUTES)
    watermark = datetime.fromisoformat(state["watermark"])
    seen = set(state["seen"])
    fresh = []
    for i in recent_items():
        created = parse_time(i["DateCreated"])
        if created <= watermark:
            break
        if created <= cutoff and i["Id"] not in seen:
            fresh.append(i)
    if not fresh:
        return
    with _refresh_locks["latest"]:
        _cache.pop("latest", None)
    with _refresh_locks["stats"]:
        _cache.pop("stats", None)
    announce(fresh)
    state["watermark"] = max(parse_time(i["DateCreated"]) for i in fresh).isoformat()
    # items created at the same instant as the watermark could still be pending
    state["seen"] = (state["seen"] + [i["Id"] for i in fresh])[-5000:]
    save_state(state)


def main() -> None:
    global downloads, organizer, history_ui
    os.makedirs(DATA_DIR, exist_ok=True)
    enable_sort = bool(drive and OWNER_ID and credential_path().is_file())
    downloads = Downloads(DATA_DIR, drive, telegram, organize=enable_sort)
    library = Library.configured(api_request, emby, emby_post, item_url) if enable_sort else None
    organizer = Organizer(downloads, OWNER_ID, telegram, library) if enable_sort else None
    history_ui = History(downloads, OWNER_ID, telegram, organizer) if OWNER_ID else None
    downloads.legacy(load_offline())
    state = load_state()
    if state is None:
        latest = recent_items(1)
        mark = parse_time(latest[0]["DateCreated"]) if latest else datetime.now(timezone.utc)
        state = {"watermark": mark.isoformat(), "seen": []}
        save_state(state)
        log.info("first run: starting from %s, existing items are not announced", mark.isoformat())

    if len(sys.argv) > 1 and sys.argv[1] == "--test":
        # announce the most recent episode batch + movie once, without touching state
        items = recent_items(60)
        latest_ep = next((i for i in items if i["Type"] == "Episode"), None)
        sample = [i for i in items if latest_ep and i.get("SeriesId") == latest_ep["SeriesId"]][:3]
        announce(sample)
        return

    if OWNER_ID:
        threading.Thread(target=bot_loop, daemon=True).start()
        _FEEDBACK.submit(user_id)
    if drive:
        threading.Thread(target=downloads.monitor, daemon=True).start()
    if OPENLIST_URL:
        threading.Thread(target=offline_loop, daemon=True).start()
    log.info("polling %s every %ds, settle %d min", EMBY_API_URL, POLL_SECONDS, SETTLE_MINUTES)
    while True:
        try:
            poll(state)
        except Exception:
            log.exception("poll failed")
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
