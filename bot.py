import os
import re
import asyncio
import urllib.parse
import glob
import json
import time
import html
import shutil
import logging
import tempfile
import threading
import subprocess
import urllib.request

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from telegram import Update
from telegram.ext import ApplicationBuilder, MessageHandler, filters, ContextTypes

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
for noisy in ("httpx", "httpcore", "telegram", "telegram.ext", "urllib3"):
    logging.getLogger(noisy).setLevel(logging.WARNING)
log = logging.getLogger("bot")

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
PORT = int(os.environ.get("PORT", "8080"))
WORK = "/tmp/dl"
os.makedirs(WORK, exist_ok=True)

# Only message a user ever sees when every path fails.
USER_ERR = "مش قادر أنزّل اللينك ده، جرب لينك تاني."

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
BHEAD = {
    "User-Agent": UA,
    "Referer": "https://www.tikwm.com/",
    "Origin": "https://www.tikwm.com/",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
}
MHEAD = {
    "User-Agent": UA,
    "Referer": "https://www.tiktok.com/",
    "Accept": "*/*",
    "Accept-Language": "en-US,en;q=0.9",
}
MAX_TG = 49 * 1024 * 1024
SELFTEST_URL = "https://www.tiktok.com/@koraplus/video/7712738941824175381"


def cookies_file():
    for p in (os.environ.get("COOKIES_FILE"), "/etc/secrets/cookies.txt", "/app/cookies.txt"):
        if p and os.path.isfile(p):
            log.info("cookies file: %s", p)
            return p
    log.info("cookies file: None")
    return None


def sh(cmd, timeout=420):
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return p.returncode, ((p.stdout or "") + (p.stderr or ""))


def http_get(url, headers, timeout=30, limit=None):
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(limit) if limit else r.read()


def http_file(url, headers, dest, timeout=180):
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r, open(dest, "wb") as f:
        shutil.copyfileobj(r, f)
    return os.path.getsize(dest)


def pick(d):
    files = []
    for f in glob.glob(os.path.join(d, "*")):
        if os.path.isfile(f) and not f.endswith((".part", ".ytdl")):
            try:
                if os.path.getsize(f) > 20000:
                    files.append(f)
            except OSError:
                pass
    if not files:
        return None
    files.sort(key=os.path.getsize, reverse=True)
    return files[0]


# ---------- path 1: yt-dlp ----------

def try_ytdlp(url, tag, extra=()):
    d = tempfile.mkdtemp(dir=WORK)
    out = os.path.join(d, "%(title).80s.%(ext)s")
    cmd = ["yt-dlp", "--no-playlist", "--no-warnings", "--no-progress",
           "-o", out, "-f", "bv*+ba/b", "--merge-output-format", "mp4"]
    cf = cookies_file()
    if cf:
        cmd += ["--cookies", cf]
    cmd += list(extra)
    cmd.append(url)
    try:
        rc, txt = sh(cmd)
    except subprocess.TimeoutExpired:
        log.warning("[%s] timeout", tag)
        return None
    f = pick(d)
    if not f:
        tail = [l for l in txt.strip().splitlines() if l.strip()][-2:]
        log.warning("[%s] failed rc=%s: %s", tag, rc, " | ".join(tail))
        return None
    log.info("[%s] ok: %s (%d bytes)", tag, os.path.basename(f), os.path.getsize(f))
    return f


# ---------- path 2: tikwm (tiktok) ----------

def tikwm_get(url):
    q = "https://www.tikwm.com/api/?url=" + urllib.parse.quote(url, safe="")
    last = None
    for host in (q, q.replace("www.tikwm.com", "tikwm.com")):
        for attempt in range(3):
            try:
                raw = http_get(host, BHEAD, timeout=30)
                data = json.loads(raw.decode("utf-8", "ignore"))
                if data.get("code") == 0 and data.get("data"):
                    return data["data"]
                last = "code=%s msg=%s" % (data.get("code"), data.get("msg"))
            except Exception as e:
                last = repr(e)
            time.sleep(1 + attempt)
    log.warning("[tikwm] api failed: %s", last)
    return None


def try_tikwm(url):
    data = tikwm_get(url)
    if not data:
        return None
    hd = data.get("hdplay") or data.get("play")
    sd = data.get("play")
    if not hd:
        log.warning("[tikwm] no play url in response")
        return None
    if not str(hd).startswith("http"):
        hd = "https://www.tikwm.com" + hd
    if sd and not str(sd).startswith("http"):
        sd = "https://www.tikwm.com" + sd
    d = tempfile.mkdtemp(dir=WORK)
    dest = os.path.join(d, "tiktok.mp4")
    try:
        size = http_file(hd, MHEAD, dest)
    except Exception as e:
        log.warning("[tikwm] hd download failed: %s", e)
        return None
    if size > MAX_TG and sd and sd != hd:
        try:
            size = http_file(sd, MHEAD, dest)
            log.info("[tikwm] hd too big, used sd (%d bytes)", size)
        except Exception as e:
            log.warning("[tikwm] sd download failed: %s", e)
    if size < 50000:
        log.warning("[tikwm] file too small (%d bytes)", size)
        return None
    log.info("[tikwm] ok: %d bytes", size)
    return dest


# ---------- tiktok resolvers (multiple providers) ----------

def _jget(url, headers=None, timeout=35):
    return json.loads(http_get(url, headers or BHEAD, timeout=timeout).decode("utf-8", "ignore"))


def _fix(u):
    if not u:
        return None
    u = str(u).replace("\\/", "/")
    if u.startswith("//"):
        u = "https:" + u
    if not u.startswith("http"):
        u = "https://www.tikwm.com" + u
    return u


def resolver_tikwm(url):
    q = "https://www.tikwm.com/api/?url=" + urllib.parse.quote(url, safe="")
    for host in (q, q.replace("www.tikwm.com", "tikwm.com")):
        try:
            d = _jget(host)
        except Exception as e:
            log.warning("[tikwm] %s", e)
            continue
        if d.get("code") == 0 and d.get("data"):
            dd = d["data"]
            return [(_fix(dd.get("hdplay") or dd.get("play")), _fix(dd.get("play")))]
        log.warning("[tikwm] code=%s msg=%s", d.get("code"), d.get("msg"))
    return []


def resolver_tikwm_proxy(url):
    inner = "https://www.tikwm.com/api/?url=" + urllib.parse.quote(url, safe="")
    wraps = [
        "https://api.allorigins.win/raw?url=" + urllib.parse.quote(inner, safe=""),
        "https://api.codetabs.com/v1/proxy?quest=" + urllib.parse.quote(inner, safe=""),
        "https://corsproxy.io/?" + urllib.parse.quote(inner, safe=""),
    ]
    for w in wraps:
        try:
            d = _jget(w, headers={"User-Agent": UA, "Accept": "application/json,*/*"}, timeout=45)
        except Exception as e:
            log.warning("[tikwm-proxy] %s -> %s", w[:40], e)
            continue
        if isinstance(d, dict) and d.get("code") == 0 and d.get("data"):
            dd = d["data"]
            return [(_fix(dd.get("hdplay") or dd.get("play")), _fix(dd.get("play")))]
        log.warning("[tikwm-proxy] %s bad payload", w[:40])
    return []


def resolver_jina(url):
    inner = "https://www.tikwm.com/api/?url=" + urllib.parse.quote(url, safe="")
    try:
        txt = http_get("https://r.jina.ai/" + inner,
                       {"User-Agent": UA, "Accept": "text/plain,*/*"}, timeout=60).decode("utf-8", "ignore")
    except Exception as e:
        log.warning("[jina] %s", e)
        return []
    i = txt.find('{"code"')
    if i < 0:
        log.warning("[jina] no json in body")
        return []
    try:
        d, _ = json.JSONDecoder().raw_decode(txt[i:])
    except Exception as e:
        log.warning("[jina] parse: %s", e)
        return []
    if d.get("code") == 0 and d.get("data"):
        dd = d["data"]
        return [(_fix(dd.get("hdplay") or dd.get("play")), _fix(dd.get("play")))]
    log.warning("[jina] code=%s msg=%s", d.get("code"), d.get("msg"))
    return []


def resolver_tiklydown(url):
    try:
        d = _jget("https://api.tiklydown.eu.org/api/download?url=" + urllib.parse.quote(url, safe=""))
    except Exception as e:
        log.warning("[tiklydown] %s", e)
        return []
    v = d.get("video") or {}
    u = v.get("noWatermark") or v.get("watermark") or v.get("url")
    return [(_fix(u), None)] if u else []


def resolver_aweme(url):
    m = re.search(r"/video/(\d+)", url)
    if not m:
        return []
    api = ("https://api16-normal-c-useast1a.tiktokv.com/aweme/v1/feed/?aweme_id=" + m.group(1) +
           "&version_code=170400&app_name=musical_ly&channel=googleplay&device_platform=android"
           "&device_type=Pixel&os_version=10&aid=1128")
    try:
        d = _jget(api, headers={"User-Agent": "com.zhiliaoapp.musically/2021704000 (Linux; U; Android 10; en; Pixel; Build/QQ3A.200805.001; Cronet/58.0.2991.0)"})
    except Exception as e:
        log.warning("[aweme] %s", e)
        return []
    out = []
    for item in (d.get("aweme_list") or []):
        v = item.get("video") or {}
        pa = v.get("play_addr") or {}
        urls = pa.get("url_list") or []
        if urls:
            out.append((_fix(urls[0]), _fix(urls[-1])))
    return out


def try_tiktok(url):
    for name, fn in (("tikwm", resolver_tikwm), ("jina", resolver_jina),
                     ("tikwm-proxy", resolver_tikwm_proxy),
                     ("tiklydown", resolver_tiklydown), ("aweme", resolver_aweme)):
        try:
            cands = fn(url)
        except Exception as e:
            log.warning("[%s] raised %r", name, e)
            cands = []
        for hd, sd in cands:
            if not hd:
                continue
            d = tempfile.mkdtemp(dir=WORK)
            dest = os.path.join(d, "tiktok.mp4")
            try:
                size = http_file(hd, MHEAD, dest)
            except Exception as e:
                log.warning("[%s] media failed: %s", name, e)
                continue
            if size > MAX_TG and sd and sd != hd:
                try:
                    size = http_file(sd, MHEAD, dest)
                    log.info("[%s] used sd (%d bytes)", name, size)
                except Exception as e:
                    log.warning("[%s] sd failed: %s", name, e)
            if size >= 50000:
                log.info("[%s] ok: %d bytes", name, size)
                return dest
            log.warning("[%s] too small %d", name, size)
    return None


# ---------- path 3: generic page scrape ----------

CAND_PATTERNS = (
    r'<meta[^>]+property=["\']og:video(?::secure_url|:url)?["\'][^>]+content=["\']([^"\']+)',
    r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:video',
    r'<meta[^>]+property=["\']og:video:url["\'][^>]+content=["\']([^"\']+)',
    r'"playAddr"\s*:\s*"([^"]+)"',
    r'"contentUrl"\s*:\s*"([^"]+)"',
    r'<video[^>]+src=["\']([^"\']+)',
    r'<source[^>]+src=["\']([^"\']+)',
)


def try_generic(url):
    try:
        page = http_get(url, {"User-Agent": UA, "Accept": "text/html,application/xhtml+xml,*/*",
                              "Accept-Language": "en-US,en;q=0.9"},
                        timeout=30, limit=3000000).decode("utf-8", "ignore")
    except Exception as e:
        log.warning("[generic] page fetch failed: %s", e)
        return None
    cands = []
    for pat in CAND_PATTERNS:
        cands += re.findall(pat, page)
    cands += re.findall(r'https?://[^"\'<>\s\\]+\.mp4[^"\'<>\s\\]*', page)
    urls = []
    for c in cands:
        u = c
        if "\\u" in u:
            try:
                u = u.encode().decode("unicode_escape")
            except Exception:
                pass
        u = html.unescape(u).replace("\\/", "/").strip()
        if u.startswith("//"):
            u = "https:" + u
        try:
            u = urllib.parse.urljoin(url, u)
        except Exception:
            pass
        if u.startswith("http") and u not in urls:
            urls.append(u)
    if not urls:
        log.warning("[generic] no media candidate found")
        return None
    for u in urls[:6]:
        d = tempfile.mkdtemp(dir=WORK)
        dest = os.path.join(d, "media.mp4")
        try:
            size = http_file(u, {"User-Agent": UA, "Referer": url, "Accept": "*/*"}, dest, timeout=180)
        except Exception as e:
            log.warning("[generic] candidate failed: %s", e)
            continue
        if size < 100000:
            log.warning("[generic] candidate too small (%d bytes)", size)
            continue
        log.info("[generic] ok: %s (%d bytes)", u[:120], size)
        return dest
    log.warning("[generic] every candidate failed")
    return None


# ---------- pipeline ----------

def pipeline(url):
    steps = [("yt-dlp", lambda: try_ytdlp(url, "yt-dlp"))]
    if re.search(r"tiktok\.com|douyin\.com", url, re.I):
        steps.append(("tiktok", lambda: try_tiktok(url)))
    steps.append(("yt-dlp-android", lambda: try_ytdlp(
        url, "yt-dlp-android", ["--extractor-args", "youtube:player_client=android"])))
    steps.append(("generic", lambda: try_generic(url)))
    for name, fn in steps:
        try:
            r = fn()
        except Exception as e:
            log.warning("[%s] raised: %r", name, e)
            r = None
        if r:
            log.info("pipeline: %s succeeded", name)
            return r
        log.info("pipeline: %s failed", name)
    log.warning("pipeline: all paths failed for %s", url)
    return None


def to_mp3(src):
    d = os.path.dirname(src)
    dest = os.path.join(d, "audio.mp3")
    try:
        rc, txt = sh(["ffmpeg", "-y", "-i", src, "-vn", "-ar", "44100",
                      "-ac", "2", "-b:a", "192k", dest], timeout=300)
    except subprocess.TimeoutExpired:
        log.warning("[mp3] timeout")
        return None
    if os.path.isfile(dest) and os.path.getsize(dest) > 10000:
        log.info("[mp3] ok: %d bytes", os.path.getsize(dest))
        return dest
    log.warning("[mp3] failed: %s", txt.strip().splitlines()[-1:] if txt else "")
    return None


async def send_media(msg, path):
    size = os.path.getsize(path)
    name = os.path.basename(path)
    if size <= MAX_TG:
        with open(path, "rb") as f:
            await msg.reply_video(video=f, filename=name, supports_streaming=True)
        log.info("sent ok: %s size=%d as video", name, size)
        return
    mp3 = to_mp3(path)
    if mp3 and os.path.getsize(mp3) <= MAX_TG:
        with open(mp3, "rb") as f:
            await msg.reply_audio(audio=f, filename="audio.mp3")
        log.info("sent ok: %s size=%d as audio", name, size)
        return
    raise RuntimeError("file too large to deliver (%d bytes)" % size)


async def on_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg or not msg.text:
        return
    m = re.search(r"https?://\S+", msg.text)
    if not m:
        await msg.reply_text(USER_ERR)
        return
    url = m.group(0)
    log.info("request: %s", url)
    try:
        path = await asyncio.get_event_loop().run_in_executor(None, pipeline, url)
    except Exception:
        log.exception("pipeline crashed")
        path = None
    if not path:
        await msg.reply_text(USER_ERR)
        return
    try:
        await send_media(msg, path)
    except Exception:
        log.exception("send failed")
        try:
            await msg.reply_text(USER_ERR)
        except Exception:
            log.exception("could not send fallback notice")


def selftest():
    log.info("selftest: start %s", SELFTEST_URL)
    try:
        p = pipeline(SELFTEST_URL)
    except Exception:
        log.exception("selftest crashed")
        p = None
    if p:
        log.info("selftest: ok %s (%d bytes)", os.path.basename(p), os.path.getsize(p))
    else:
        log.warning("selftest: failed")


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/selftest"):
            threading.Thread(target=selftest, daemon=True).start()
            body = b"selftest started"
        else:
            body = b"ok"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass


def start_server():
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


def main():
    if not BOT_TOKEN:
        log.error("BOT_TOKEN missing")
        return
    threading.Thread(target=start_server, daemon=True).start()
    log.info("Application started")
    app = ApplicationBuilder().token(BOT_TOKEN).build()
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_message))
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
