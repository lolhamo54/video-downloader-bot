import os,re,tempfile,shutil,threading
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
def probe(u):
    with yt_dlp.YoutubeDL(opts(skip_download=True)) as y:
        i=y.extract_info(u,download=False)
    if i.get("_type")=="playlist": i=i["entries"][0]
    hs=sorted({f["height"] for f in i.get("formats") or [] if f.get("height") and f.get("vcodec") not in (None,"none")},reverse=True)[:6]
    return (i.get("title") or "video")[:50], i.get("duration") or 0, hs, i.get("webpage_url") or u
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
    try: p=get(url,h,audio)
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
