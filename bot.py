import os,re,tempfile,shutil,threading,json,subprocess,time
import urllib.request,urllib.parse
from http.server import BaseHTTPRequestHandler,HTTPServer
from telegram import Update,InlineKeyboardButton,InlineKeyboardMarkup
from telegram.ext import Application,CommandHandler,MessageHandler,CallbackQueryHandler,filters
import yt_dlp
import logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
for _n in ("httpx","httpcore","telegram.ext.Application"):
    logging.getLogger(_n).setLevel(logging.WARNING)
T=os.environ["BOT_TOKEN"]
UA="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
def cookies_file():
    for p in (os.environ.get("COOKIES_FILE"),"/etc/secrets/cookies.txt","/app/cookies.txt"):
        try:
            if p and os.path.exists(p) and os.path.getsize(p)>0: return p
        except Exception: pass
    return None
def opts(**k):
    o={"quiet":True,"no_warnings":True,"noplaylist":True,"http_headers":{"User-Agent":UA},"socket_timeout":30}
    ck=cookies_file()
    if ck: o["cookiefile"]=ck
    o.update(k); return o
FALLBACK={}
BHEAD={"User-Agent":UA,"Accept":"application/json, text/plain, */*","Accept-Language":"en-US,en;q=0.9","Referer":"https://www.tikwm.com/","Origin":"https://www.tikwm.com"}
MHEAD={"User-Agent":UA,"Accept":"*/*","Accept-Language":"en-US,en;q=0.9","Referer":"https://www.tiktok.com/"}
def tikwm(u):
    q=urllib.parse.urlencode({"url":u,"hd":"1"})
    last=None
    for host in ("https://www.tikwm.com/api/?","https://tikwm.com/api/?"):
        for attempt in range(3):
            try:
                req=urllib.request.Request(host+q,headers=BHEAD)
                with urllib.request.urlopen(req,timeout=40) as r:
                    j=json.loads(r.read().decode("utf-8","ignore"))
                if j.get("code")!=0: raise RuntimeError(j.get("msg") or "tikwm error")
                logging.info("tikwm ok via %s attempt %s", host, attempt+1)
                return j["data"]
            except Exception as e:
                last=e
                logging.info("tikwm fail via %s attempt %s: %s", host, attempt+1, str(e)[:120])
                time.sleep(1+attempt)
    raise RuntimeError("tikwm unavailable: %s" % str(last)[:120])
def tikwm_get(u,h=None,audio=False):
    d=FALLBACK.get(u) or tikwm(u)
    FALLBACK[u]=d
    src=d.get("hdplay") or d.get("play")
    if not src: raise RuntimeError("no play url")
    if src.startswith("/"): src="https://www.tikwm.com"+src
    dp=tempfile.mkdtemp(); vid=os.path.join(dp,"v.mp4")
    req=urllib.request.Request(src,headers=MHEAD)
    with urllib.request.urlopen(req,timeout=180) as r, open(vid,"wb") as f:
        shutil.copyfileobj(r,f)
    if not audio:
        if os.path.getsize(vid)>49*1024*1024:
            sd=d.get("play")
            if sd:
                if sd.startswith("/"): sd="https://www.tikwm.com"+sd
                try:
                    req2=urllib.request.Request(sd,headers=MHEAD)
                    with urllib.request.urlopen(req2,timeout=180) as r2, open(vid,"wb") as f2:
                        shutil.copyfileobj(r2,f2)
                    logging.info("downscaled to SD for telegram limit, size=%s", os.path.getsize(vid))
                except Exception as e:
                    logging.info("SD retry failed: %s", str(e)[:120])
        return vid
    out=os.path.join(dp,"a.mp3")
    subprocess.run(["ffmpeg","-y","-i",vid,"-vn","-b:a","192k",out],check=True,capture_output=True)
    return out
def _probe_yt(u):
    with yt_dlp.YoutubeDL(opts(skip_download=True)) as y:
        i=y.extract_info(u,download=False)
    if i.get("_type")=="playlist": i=i["entries"][0]
    hs=sorted({f["height"] for f in i.get("formats") or [] if f.get("height") and f.get("vcodec") not in (None,"none")},reverse=True)[:6]
    return (i.get("title") or "video")[:50], i.get("duration") or 0, hs, i.get("webpage_url") or u
def probe(u):
    try:
        return _probe_yt(u)
    except Exception as e:
        if "tiktok.com" in u:
            logging.info("yt-dlp blocked, falling back to tikwm: %s", str(e)[:120])
            d=tikwm(u); FALLBACK[u]=d
            hs=[1080] if d.get("hdplay") else [720]
            return (d.get("title") or "video")[:50], d.get("duration") or 0, hs, u
        raise
def get(u,h=None,audio=False):
    d=tempfile.mkdtemp(); t=os.path.join(d,"%(id)s.%(ext)s")
    if audio:
        o=opts(format="bestaudio/best",outtmpl=t,postprocessors=[{"key":"FFmpegExtractAudio","preferredcodec":"mp3","preferredquality":"192"}])
    else:
        f=("bestvideo[height<=%s]+bestaudio/best[height<=%s]/best"%(h,h)) if h else "bestvideo+bestaudio/best"
        o=opts(format=f,outtmpl=t,merge_output_format="mp4")
    with yt_dlp.YoutubeDL(o) as y:
        y.extract_info(u,download=True)
    fs=[os.path.join(d,x) for x in os.listdir(d)]
    fs.sort(key=os.path.getsize,reverse=True)
    return fs[0] if fs else None
async def start(u,c):
    await u.message.reply_text("ابعت لينك فيديو وأنا أعرضلك الجودات المتاحة، وتقدر تفصل الصوت MP3.")
async def link(u,c):
    m=re.search(r"https?://\S+",u.message.text or "")
    if not m: return await u.message.reply_text("مفيش لينك في الرسالة.")
    msg=await u.message.reply_text("بجيب الجودات…")
    try: t,d,hs,url=probe(m.group(0))
    except Exception as e:
        logging.exception("probe failed")
        return await msg.edit_text("مش قادر أقرا اللينك ده: "+str(e)[:150])
    c.user_data["u"]=url
    logging.info("probe ok: %s | qualities=%s | url=%s", t, hs, url)
    rows=[[InlineKeyboardButton("%sp"%h,callback_data="v%s"%h) for h in hs[i:i+3]] for i in range(0,len(hs),3)]
    rows.append([InlineKeyboardButton("أعلى جودة",callback_data="vb")])
    rows.append([InlineKeyboardButton("صوت فقط MP3",callback_data="a")])
    await msg.edit_text("%s\nاختار الجودة:"%t,reply_markup=InlineKeyboardMarkup(rows))
async def btn(u,c):
    q=u.callback_query; await q.answer()
    url=c.user_data.get("u")
    if not url: return await q.edit_message_text("ابعت اللينك تاني.")
    audio=q.data=="a"; h=None if q.data in ("a","vb") else int(q.data[1:])
    await q.edit_message_text("بنزّل…")
    logging.info("download start: %s audio=%s height=%s", url, audio, h)
    try: p=tikwm_get(url,h,audio) if url in FALLBACK else get(url,h,audio)
    except Exception as e:
        logging.exception("download failed")
        return await q.edit_message_text("التحميل فشل: "+str(e)[:150])
    if not p: return await q.edit_message_text("ملقيتش ملف.")
    try:
        with open(p,"rb") as f:
            await (q.message.reply_audio(f) if audio else q.message.reply_video(f,supports_streaming=True))
        logging.info("sent ok: %s size=%s audio=%s", os.path.basename(p), os.path.getsize(p), audio)
        await q.edit_message_text("تم ✅")
    except Exception as e:
        logging.exception("send failed")
        await q.edit_message_text("مقدرتش أبعت الملف: "+str(e)[:150])
    finally:
        shutil.rmtree(os.path.dirname(p),ignore_errors=True)
class H(BaseHTTPRequestHandler):
    def do_GET(s): s.send_response(200); s.end_headers(); s.wfile.write(b"ok")
    def log_message(s,*a): pass
threading.Thread(target=lambda:HTTPServer(("0.0.0.0",int(os.environ.get("PORT","7860"))),H).serve_forever(),daemon=True).start()
logging.info("cookies file: %s", cookies_file())
a=Application.builder().token(T).build()
a.add_handler(CommandHandler("start",start))
a.add_handler(MessageHandler(filters.TEXT&~filters.COMMAND,link))
a.add_handler(CallbackQueryHandler(btn))
a.run_polling()
