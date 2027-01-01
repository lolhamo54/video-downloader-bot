import os
import re
import asyncio
import urllib.parse
import glob
import json
import time
import html
import shutil
import hashlib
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


PROBE_HOSTS = ("tikwm.com", "r.jina.ai", "api.allorigins.win", "api.codetabs.com",
               "corsproxy.io", "api.tiklydown.eu.org", "api.douyin.wtf", "api.tikmate.app",
               "snaptik.app", "www.tiktok.com", "tiktok.com", "tikdown.org", "dlpanda.com")

BASE_URL = os.environ.get("RENDER_EXTERNAL_URL", "https://video-downloader-bot-lb9d.onrender.com").rstrip("/")
AR = "مش قادر أنزّل اللينك ده، جرب لينك تاني."

PAGE = """<!doctype html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>لقطة | نزّل أي فيديو - تحميل فيديوهات تيك توك وانستجرام وفيسبوك بدون علامة مائية</title>
<meta name="description" content="لقطة: نزّل فيديوهات تيك توك وانستجرام وفيسبوك بجودات مختلفة أو صوت MP3 بدون علامة مائية. مجاني وبدون تسجيل دخول ومن الموبايل.">
<meta name="robots" content="index, follow">
<link rel="canonical" href="__URL__/">
<meta property="og:site_name" content="لقطة">
<meta property="og:title" content="لقطة | نزّل أي فيديو">
<meta property="og:description" content="حط لينك الفيديو، اختار الجودة أو MP3، ونزّله على جهازك مباشرة.">
<meta property="og:type" content="website">
<meta property="og:url" content="__URL__/">
<meta property="og:locale" content="ar_AR">
<style>
*{box-sizing:border-box}
body{margin:0;font-family:system-ui,-apple-system,"Segoe UI",Tahoma,Arial,sans-serif;background:#0f1220;color:#eef0ff;line-height:1.7}
.wrap{max-width:640px;margin:0 auto;padding:24px 16px 48px}
.brand{display:flex;align-items:center;gap:8px;margin:4px 0 6px}
.brand .name{font-size:1.35rem;font-weight:800;letter-spacing:.5px;color:#fff}
h1{font-size:1.5rem;line-height:1.45;margin:8px 0 12px}
h2{font-size:1.1rem;margin:28px 0 8px;color:#c9d2ff}
p{color:#c3c9e6;margin:0 0 12px}
.lead{font-size:1rem}
form{display:flex;gap:8px;flex-wrap:wrap;margin:18px 0}
input{flex:1 1 220px;min-width:0;padding:14px;border-radius:12px;border:1px solid #2b3157;background:#171c33;color:#fff;font-size:1rem;direction:ltr;text-align:left}
button{padding:14px 22px;border-radius:12px;border:0;background:#4f6bff;color:#fff;font-size:1rem;font-weight:600;cursor:pointer}
button:disabled{opacity:.6}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(120px,1fr));gap:10px;margin:10px 0 14px}
a.btn{display:block;text-align:center;padding:13px;border-radius:12px;background:#232a4d;color:#fff;text-decoration:none;font-weight:600;border:1px solid #333c6b}
a.audio{background:#1f7a4d;border-color:#2a9c63}
.msg{margin:14px 0;padding:12px 14px;border-radius:12px;background:#3a1f2a;border:1px solid #6b2f42;color:#ffd9e1}
.card{background:#151a2e;border:1px solid #232a4d;border-radius:14px;padding:16px;margin-top:18px}
ol,ul{padding-inline-start:20px;color:#c3c9e6}
footer{margin-top:32px;color:#7d86ad;font-size:.85rem;text-align:center}
.hidden{display:none}
</style>
</head>
<body>
<div class="wrap">
<div class="brand"><svg width="34" height="34" viewBox="0 0 24 24" fill="none" aria-hidden="true"><rect x="2.5" y="5.5" width="19" height="13" rx="3.5" stroke="#7d8cff" stroke-width="1.8"/><circle cx="12" cy="12" r="3.4" fill="#7d8cff"/><path d="M17.6 8.6h1.6" stroke="#7d8cff" stroke-width="1.8" stroke-linecap="round"/></svg><span class="name">لقطة</span></div>
<h1>لقطة | نزّل أي فيديو</h1>
<p class="lead">حط لينك الفيديو، اختار الجودة أو MP3، والملف ينزل على جهازك مباشرة. مجاني، بدون تسجيل دخول، ومن الموبايل.</p>
<form id="f">
<input id="u" type="url" inputmode="url" autocomplete="off" placeholder="https://www.tiktok.com/@user/video/123" required>
<button id="b" type="submit">نزّل</button>
</form>
<div id="msg" class="msg hidden"></div>
<div id="res" class="card hidden">
<h2>اختار الجودة</h2>
<div id="q" class="grid"></div>
<a id="mp3" class="btn audio" href="#">تحميل MP3 (صوت فقط)</a>
</div>
<div class="card">
<h2>إزاي تستخدم الموقع</h2>
<ol>
<li>افتح الفيديو في تيك توك أو انستجرام أو فيسبوك وانسخ اللينك.</li>
<li>الصق اللينك في الخانة فوق واضغط "نزّل".</li>
<li>اختار الجودة اللي تناسبك أو اضغط تحميل MP3، والملف هينزل على جهازك.</li>
</ol>
<h2>أسئلة شائعة</h2>
<p><strong>هل التحميل مجاني؟</strong> أيوه، بدون حساب وبدون تسجيل.</p>
<p><strong>هل بيشتغل من الموبايل؟</strong> أيوه، الصفحة متظبطة للموبايل والكمبيوتر.</p>
<p><strong>هل بينزل بدون علامة مائية؟</strong> بيحاول يجيب أفضل نسخة متاحة من الفيديو.</p>
</div>
<footer>لقطة — نزّل أي فيديو. خدمة تحميل فيديوهات مجانية.</footer>
</div>
<script>
var f=document.getElementById('f'),u=document.getElementById('u'),b=document.getElementById('b'),
m=document.getElementById('msg'),r=document.getElementById('res'),q=document.getElementById('q'),
mp3=document.getElementById('mp3');
function show(t){m.textContent=t;m.classList.remove('hidden');}
function hide(){m.classList.add('hidden');m.textContent='';}
f.addEventListener('submit',function(e){
  e.preventDefault();
  var url=u.value.trim();
  if(!url){return;}
  hide();r.classList.add('hidden');q.innerHTML='';b.disabled=true;b.textContent='جاري الفحص...';
  fetch('/api/info?url='+encodeURIComponent(url)).then(function(x){return x.json();}).then(function(d){
    b.disabled=false;b.textContent='نزّل';
    if(!d.ok){show(d.error||'مش قادر أنزّل اللينك ده، جرب لينك تاني.');return;}
    (d.qualities||[]).forEach(function(it){
      var a=document.createElement('a');a.className='btn';a.textContent=it.label;
      a.href='/api/download?url='+encodeURIComponent(url)+'&h='+it.h+'&fmt=video';
      q.appendChild(a);
    });
    mp3.href='/api/download?url='+encodeURIComponent(url)+'&fmt=audio';
    r.classList.remove('hidden');
  }).catch(function(){b.disabled=false;b.textContent='نزّل';show('مش قادر أنزّل اللينك ده، جرب لينك تاني.');});
});
</script>
</body>
</html>
"""


def tiktok_candidates(url):
    out = []
    for name, fn in (("tikwm", resolver_tikwm), ("jina", resolver_jina),
                     ("tikwm-proxy", resolver_tikwm_proxy),
                     ("tiklydown", resolver_tiklydown), ("aweme", resolver_aweme)):
        try:
            cands = fn(url)
        except Exception as e:
            log.warning("[%s] raised %r", name, e)
            cands = []
        for hd, sd in cands:
            if hd:
                out.append((hd, sd))
    return out


YTDLP_FLAGS = ["--no-playlist", "--no-warnings", "--socket-timeout", "20",
               "--retries", "2", "--extractor-retries", "1"]

APP_VERSION = "2027-01-01a"
_YTDLP_VER = {"v": None}


def ytdlp_version():
    if _YTDLP_VER["v"] is None:
        try:
            rc, txt = sh(["yt-dlp", "--version"], timeout=30)
            _YTDLP_VER["v"] = (txt or "").strip().splitlines()[-1][:24] or "?"
        except Exception:
            _YTDLP_VER["v"] = "?"
    return _YTDLP_VER["v"]
INFO_TTL = 1800
INFO_CACHE = {}
INFO_LOCK = threading.Lock()


def norm_url(url):
    """Drop tracking params that break extraction and make cache keys stable."""
    u = (url or "").strip()
    try:
        p = urllib.parse.urlsplit(u)
    except Exception:
        return u
    host = (p.netloc or "").lower()
    if "instagram.com" in host:
        path = p.path.rstrip("/") + "/"
        return urllib.parse.urlunsplit((p.scheme or "https", p.netloc, path, "", ""))
    if "facebook.com" in host or host.endswith("fb.watch"):
        keep = [(k, v) for k, v in urllib.parse.parse_qsl(p.query) if k in ("v", "story_fbid", "id")]
        return urllib.parse.urlunsplit((p.scheme or "https", p.netloc, p.path,
                                        urllib.parse.urlencode(keep), ""))
    return u


def is_instagram(url):
    return "instagram.com" in (url or "").lower()


def is_tiktok(url):
    return bool(re.search(r"tiktok\.com|douyin\.com", url or "", re.I))


def _cache_get(url):
    now = time.time()
    with INFO_LOCK:
        e = INFO_CACHE.get(url)
        if not e:
            return None
        if now - e["ts"] > INFO_TTL:
            INFO_CACHE.pop(url, None)
            return None
        jp = e.get("json_path")
        if jp and not os.path.isfile(jp):
            return None
        return e


def _cache_put(url, resp, json_path, direct=None):
    with INFO_LOCK:
        INFO_CACHE[url] = {"ts": time.time(), "resp": resp, "json_path": json_path,
                           "direct": direct}
        if len(INFO_CACHE) > 200:
            oldest = sorted(INFO_CACHE.items(), key=lambda kv: kv[1]["ts"])[:50]
            for k, _ in oldest:
                INFO_CACHE.pop(k, None)


def ytdlp_json(url, save_to=None, extra=()):
    cmd = ["yt-dlp"] + YTDLP_FLAGS + ["-J", "-f", "bv*+ba/b"] + list(extra) + [url]
    rc, txt = sh(cmd, timeout=120)
    i = txt.find("{")
    if i < 0:
        tail = " | ".join([l for l in txt.strip().splitlines() if l.strip()][-2:])
        raise RuntimeError("no json from yt-dlp rc=%s: %s" % (rc, tail[:280]))
    d, _ = json.JSONDecoder().raw_decode(txt[i:])
    if save_to:
        try:
            with open(save_to, "w") as f:
                json.dump(d, f)
        except Exception as e:
            log.warning("[web-info] could not save info json: %s", e)
            save_to = None
    return d, save_to


IG_API = "https://weirddl.sbs/api/info?url="


def resolver_instagram_api(url):
    """Fallback for when Instagram rate-limits anonymous access from our IP."""
    try:
        d = _jget(IG_API + urllib.parse.quote(url, safe=""),
                  headers={"User-Agent": UA, "Accept": "application/json"}, timeout=40)
    except Exception as e:
        log.warning("[ig-api] %s", e)
        return None
    if not isinstance(d, dict) or not d.get("ok"):
        log.warning("[ig-api] bad payload: %s", str(d)[:120])
        return None
    media = [m for m in (d.get("media") or []) if m.get("type") == "video" and m.get("url")]
    if not media:
        log.warning("[ig-api] no video media")
        return None
    m = media[0]
    return {"title": (d.get("title") or "")[:120], "url": m["url"],
            "height": m.get("height") or 0}


def web_info(raw_url):
    if not re.match(r"^https?://", raw_url or ""):
        return {"ok": False, "error": AR}
    url = norm_url(raw_url)
    hit = _cache_get(url)
    if hit:
        log.info("[web-info] cache hit")
        return hit["resp"]

    title = ""
    qualities = []
    json_path = None
    attempts = 2 if is_instagram(url) else 1
    info = None
    for attempt in range(attempts):
        dest = os.path.join(WORK, "info-%s.json" % hashlib.sha1(url.encode()).hexdigest()[:16])
        try:
            info, json_path = ytdlp_json(url, save_to=dest)
            break
        except Exception as e:
            log.warning("[web-info] yt-dlp json failed (try %d/%d): %s", attempt + 1, attempts, e)
            info = None
            json_path = None
            if "rate-limit" in str(e) or "login page" in str(e):
                break
            if attempt + 1 < attempts:
                time.sleep(2)

    if info:
        title = (info.get("title") or "")[:120]
        heights = set()
        for f in info.get("formats") or []:
            if f.get("vcodec") and f.get("vcodec") != "none" and f.get("height"):
                heights.add(int(f["height"]))
        for h in sorted(heights, reverse=True)[:4]:
            qualities.append({"h": h, "label": "%dp" % h})

    direct = None
    if not qualities and is_instagram(url):
        r = resolver_instagram_api(url)
        if r:
            direct = r["url"]
            title = title or r["title"]
            qualities.append({"h": 0, "label": "أفضل جودة"})
            log.info("[web-info] instagram fallback ok")

    if not qualities and is_tiktok(url):
        try:
            cands = tiktok_candidates(url)
        except Exception as e:
            log.warning("[web-info] candidates failed: %s", e)
            cands = []
        if cands:
            qualities.append({"h": 0, "label": "أفضل جودة"})

    if not qualities:
        return {"ok": False, "error": AR}
    resp = {"ok": True, "title": title, "qualities": qualities, "audio": True}
    _cache_put(url, resp, json_path, direct)
    return resp


def make_file(raw_url, fmt, height):
    url = norm_url(raw_url)
    hit = _cache_get(url)
    info_path = (hit or {}).get("json_path")

    if fmt == "audio":
        sel = "ba/b"
    elif height:
        sel = "bv*[height<=%d]+ba/b[height<=%d]/b" % (height, height)
    else:
        sel = "bv*+ba/b"

    # First try reusing the extraction from /api/info (no second hit on the source
    # site, which is what triggers their rate limiting). Fall back to a fresh run.
    plan = []
    if info_path:
        plan.append(True)
    plan.append(False)

    for use_info in plan:
        d = tempfile.mkdtemp(dir=WORK)
        out = os.path.join(d, "%(title).60s.%(ext)s")
        cmd = ["yt-dlp"] + YTDLP_FLAGS
        if use_info:
            cmd += ["--load-info-json", info_path]
        else:
            cmd += [url]
        cmd += ["-f", sel, "-o", out, "--merge-output-format", "mp4"]
        try:
            sh(cmd, timeout=300)
        except subprocess.TimeoutExpired:
            log.warning("[web] yt-dlp timeout (cached=%s)", use_info)
        f = pick(d)
        if f:
            log.info("[web] yt-dlp delivered %s (%d bytes, cached=%s)",
                     os.path.basename(f), os.path.getsize(f), use_info)
            if fmt == "audio":
                mp3 = to_mp3(f)
                if mp3:
                    return mp3
                return f
            return f
        log.info("[web] yt-dlp gave nothing (cached=%s)", use_info)

    direct = (hit or {}).get("direct")
    if not direct and is_instagram(url):
        r = resolver_instagram_api(url)
        direct = r["url"] if r else None
    if direct:
        d = tempfile.mkdtemp(dir=WORK)
        dest = os.path.join(d, "video.mp4")
        try:
            size = http_file(direct, {"User-Agent": UA, "Accept": "*/*"}, dest, timeout=180)
        except Exception as e:
            log.warning("[web] direct media failed: %s", e)
            size = 0
        if size > 20000:
            log.info("[web] direct media ok (%d bytes)", size)
            if fmt == "audio":
                mp3 = to_mp3(dest)
                if mp3:
                    return mp3
            return dest
        log.warning("[web] direct media too small (%d)", size)

    p = pipeline(url)
    if not p:
        return None
    return to_mp3(p) if fmt == "audio" else p


class Handler(BaseHTTPRequestHandler):
    server_version = "nazzil/1.0"
    protocol_version = "HTTP/1.1"

    def _send(self, code, ctype, body, extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_HEAD(self):
        self._send(200, "text/plain; charset=utf-8", b"")

    def do_GET(self):
        p = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(p.query)
        try:
            if p.path in ("/", "/index.html"):
                self._send(200, "text/html; charset=utf-8", PAGE.replace("__URL__", BASE_URL))
            elif p.path == "/robots.txt":
                self._send(200, "text/plain; charset=utf-8",
                           "User-agent: *\nAllow: /\nSitemap: %s/sitemap.xml\n" % BASE_URL)
            elif p.path == "/sitemap.xml":
                self._send(200, "application/xml; charset=utf-8",
                           '<?xml version="1.0" encoding="UTF-8"?>'
                           '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                           '<url><loc>%s/</loc><changefreq>weekly</changefreq>'
                           '<priority>1.0</priority></url></urlset>' % BASE_URL)
            elif p.path == "/healthz":
                self._send(200, "text/plain; charset=utf-8",
                           "ok pings=%d last=%s err=%s v=%s ytdlp=%s" % (
                               PING_STATE["count"], PING_STATE["last"], PING_STATE["error"],
                               APP_VERSION, ytdlp_version()))
            elif p.path == "/api/info":
                url = (qs.get("url") or [""])[0]
                log.info("[web] info %s", url)
                try:
                    d = web_info(url)
                except Exception:
                    log.exception("[web] info crashed")
                    d = {"ok": False, "error": AR}
                self._send(200, "application/json; charset=utf-8", json.dumps(d, ensure_ascii=False))
            elif p.path == "/api/download":
                url = (qs.get("url") or [""])[0]
                fmt = (qs.get("fmt") or ["video"])[0]
                try:
                    h = int((qs.get("h") or ["0"])[0] or 0)
                except ValueError:
                    h = 0
                log.info("[web] download %s fmt=%s h=%s", url, fmt, h)
                path = None
                try:
                    path = make_file(url, fmt, h)
                except Exception:
                    log.exception("[web] download crashed")
                if not path:
                    self._send(200, "text/html; charset=utf-8",
                               "<html lang='ar' dir='rtl'><body style='font-family:sans-serif;"
                               "text-align:center;padding:40px'>%s</body></html>" % AR)
                    return
                size = os.path.getsize(path)
                name = "audio.mp3" if path.endswith(".mp3") else "video.mp4"
                self.send_response(200)
                self.send_header("Content-Type", "audio/mpeg" if name.endswith(".mp3") else "video/mp4")
                self.send_header("Content-Disposition", 'attachment; filename="%s"' % name)
                self.send_header("Content-Length", str(size))
                self.end_headers()
                with open(path, "rb") as f:
                    shutil.copyfileobj(f, self.wfile)
                log.info("[web] sent %s (%d bytes)", name, size)
            elif p.path == "/probe":
                target = (qs.get("u") or [""])[0]
                host = urllib.parse.urlparse(target).hostname or ""
                if not any(host == h or host.endswith("." + h) for h in PROBE_HOSTS):
                    self._send(403, "text/plain; charset=utf-8", "host not allowed")
                    return
                log.info("[probe] %s", target[:160])
                try:
                    body = http_get(target, {"User-Agent": UA, "Accept": "*/*",
                                             "Accept-Language": "en-US,en;q=0.9"}, timeout=40)
                    self._send(200, "text/plain; charset=utf-8",
                               "OK %d bytes\n%s" % (len(body), body.decode("utf-8", "ignore")[:400]))
                except Exception as e:
                    self._send(200, "text/plain; charset=utf-8", "ERR %r" % (e,))
            elif p.path.startswith("/selftest"):
                threading.Thread(target=selftest, daemon=True).start()
                self._send(200, "text/plain; charset=utf-8", "selftest started")
            else:
                self._send(404, "text/plain; charset=utf-8", "not found")
        except BrokenPipeError:
            pass
        except Exception:
            log.exception("[web] handler error")

    def log_message(self, fmt, *args):
        pass


PING_STATE = {"count": 0, "last": "", "error": ""}


def self_ping():
    target = BASE_URL + "/healthz"
    time.sleep(120)
    while True:
        try:
            http_get(target, {"User-Agent": "laqta-selfping"}, timeout=30)
            PING_STATE["count"] += 1
            PING_STATE["last"] = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
            PING_STATE["error"] = ""
        except Exception as e:
            PING_STATE["error"] = str(e)[:120]
            log.warning("[selfping] %s", e)
        time.sleep(600)


def start_server():
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


def main():
    if not BOT_TOKEN:
        log.error("BOT_TOKEN missing")
        return
    threading.Thread(target=start_server, daemon=True).start()
    threading.Thread(target=self_ping, daemon=True).start()
    log.info("Application started")
    app = ApplicationBuilder().token(BOT_TOKEN).build()
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_message))
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
