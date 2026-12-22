"""نشر فيديو على تليجرام من السيرفر (GitHub Actions) — من غير أي بايت على الموبايل.

الاستخدام: python3 server/publish.py <url> [caption]
           python3 server/publish.py --probe        (اختبار الخط كله من غير تنزيل)
المتغيرات: TG_BOT_TOKEN، TG_CHAT_ID، [TG_THREAD_ID]، [MAX_HEIGHT=480]، [TARGET_MB=10]، [REQ_ID]

SERVER_VER بيتبعت في كل رسالة — عشان تعرف أي نسخة من الملف ده اللي اشتغلت فعلًا.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

SERVER_VER = "s9.8.44-2026-12-22"

MAX_HEIGHT = int(os.environ.get("MAX_HEIGHT", "480"))
# تليجرام بيسمح للبوت بـ50MB بس في الرفع (البوت API العام، مش السيرفر المحلي).
# أي رقم أكبر من كده بيتقص عند 49.
UPLOAD_LIMIT = 49 * 1024 * 1024
try:
    TARGET_MB = float(os.environ.get("TARGET_MB") or 10)
except ValueError:
    TARGET_MB = 10.0
TARGET_MB = min(max(TARGET_MB, 1.0), 49.0)

# v9.8.41: ميزانية وقت داخلية أقل من مهلة الـjob (30 دقيقة) —
# عشان لو الطرق كلها فشلت نوصل لرسالة فشل حقيقية بدل ما الـjob يتقتل والشات يسكت.
BUDGET_MIN = float(os.environ.get("BUDGET_MIN") or 22)
_T0 = time.time()


def budget_left():
    return BUDGET_MIN * 60 - (time.time() - _T0)


def check_budget(what):
    """يوقف بنفسه لو الوقت خلص، وبيقلك هو كان فين."""
    left = budget_left()
    if left <= 60:
        raise RuntimeError(f"الوقت المسموح على السيرفر خلص وأنا في «{what}» — "
                           "جرّب تاني أو نزّله على الموبايل.")
    return left

MIN_VBITRATE = 100_000          # أقل من كده الصورة بتبقى وحشة — نقول للمستخدم بدل ما نطلّع زبالة
FFPROBE = shutil.which("ffprobe") or "ffprobe"
FFMPEG = shutil.which("ffmpeg") or "ffmpeg"

PIPED = ("https://pipedapi.kavin.rocks", "https://pipedapi.adminforge.de",
         "https://api.piped.private.coffee")
INVIDIOUS = ("https://inv.nadeko.net", "https://invidious.nerdvpn.de",
             "https://yewtu.be")
YT_CLIENTS = ("default", "tv_embedded", "web_embedded", "android_vr", "mweb")
X_API = ("https://api.vxtwitter.com/status/{}", "https://api.fxtwitter.com/status/{}")

YT_HOSTS = ("youtube.com", "youtu.be", "youtube-nocookie.com")
X_STATUS = re.compile(r"(?:^|\.)(?:x|twitter)\.com/[^/]+/status(?:es)?/(\d+)", re.I)


# ---------------------------------------------------------------- helpers
def api_url(token, method):
    return f"https://api.telegram.org/bot{token}/{method}"


def yt_id(url):
    """معرّف فيديو يوتيوب — من مضيف يوتيوب بس (مش أي لينك فيه v=)."""
    raw = url if "://" in (url or "") else "https://" + (url or "")
    p = urllib.parse.urlsplit(raw)
    host = (p.hostname or "").lower()
    if not any(host == h or host.endswith("." + h) for h in YT_HOSTS):
        return None
    if host.endswith("youtu.be"):
        m = re.match(r"/([A-Za-z0-9_-]{11})", p.path or "")
        return m.group(1) if m else None
    m = re.match(r"/(?:shorts|embed|live|v)/([A-Za-z0-9_-]{11})", p.path or "")
    if m:
        return m.group(1)
    v = urllib.parse.parse_qs(p.query or "").get("v") or [""]
    return v[0] if re.fullmatch(r"[A-Za-z0-9_-]{11}", v[0] or "") else None


def x_status_id(url):
    raw = url if "://" in (url or "") else "https://" + (url or "")
    q = urllib.parse.urlsplit(raw)
    host = (q.hostname or "").lower()
    if not any(host == h or host.endswith("." + h) for h in ("x.com", "twitter.com")):
        return None
    m = re.search(r"/status(?:es)?/(\d+)", q.path or "")
    return m.group(1) if m else None


# v9.8.42: تشخيص إلزامي — كل مسار بنحاوله بيتسجل بحالته، واللوج بيطبعها كلها.
# من غير ده أي فشل بيبقى تخمين (وده اللي حصل مع تغريدة X).
ROUTES = []


def _short_status(r):
    """حالة المسار بكلمة واحدة مفهومة في الشات."""
    st = r.get("status")
    det = str(r.get("detail") or "").lower()
    if st == 200:
        return "✓"
    if st == "rejected":
        return "✗ مضيف مرفوض"
    if st == "no-mp4":
        return "✗ مفيش mp4"
    if st == "not-video":
        return "✗ مش فيديو"
    if st == "bad-json":
        return "✗ رد مش JSON"
    if st == 0:
        if "timed out" in det or "timeout" in det:
            return "✗ timeout"
        if "urlerror" in det or "connection" in det or "unreachable" in det:
            return "✗ شبكة"
        if "ssl" in det:
            return "✗ SSL"
        return "✗ خطأ"
    if isinstance(st, int) and st >= 400:
        return f"✗ {st}"
    return f"✗ {st}"


def routes_line(max_items=5, width=240):
    """v9.8.46: سطر واحد يتحط في رسالة تليجرام — أي مسار وحالته، من غير ما يفتح اللوج."""
    parts = [f"{r.get('route')} {_short_status(r)}" for r in ROUTES[-max_items:]]
    line = " / ".join(parts)
    return line[:width]


def _note(route, status, detail=""):
    ROUTES.append({"route": str(route)[:40], "status": status, "detail": str(detail)[:160]})


def _get_json(url, timeout=20, route=""):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            _note(route or url, getattr(r, "status", 200), f"{len(raw)}B")
            return json.loads(raw.decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read()[:120].decode("utf-8", "replace").replace("\n", " ")
        except Exception:
            pass
        _note(route or url, e.code, body)
        raise
    except Exception as e:
        _note(route or url, 0, type(e).__name__ + ": " + str(e)[:100])
        raise


def _fetch_exact(url, dest, timeout=180):
    """v9.8.44: نفس _fetch بس بيتأكد إن اللي وصل = Content-Length.
    تنزيل مقطوع كان بيعدّي من is_video وبيتنشر فيديو ناقص."""
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r, open(dest, "wb") as f:
        want = int(r.headers.get("Content-Length") or 0)
        got = 0
        while True:
            chunk = r.read(1 << 16)
            if not chunk:
                break
            f.write(chunk)
            got += len(chunk)
    if want and got < want:
        raise RuntimeError(f"تنزيل مقطوع ({got} من {want} بايت)")
    if got < 20_000:
        raise RuntimeError(f"الملف صغير ({got} بايت)")
    return Path(dest)


def _fetch(url, dest, timeout=180):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r, open(dest, "wb") as f:
        while True:
            chunk = r.read(1 << 16)
            if not chunk:
                break
            f.write(chunk)
    return Path(dest)


def _abs(base, u):
    if not u:
        return u
    return base + u if u.startswith("/") else u


def is_video(path):
    """الملف ده فيديو حقيقي؟ (Piped/Invidious بيرجّعوا صفحة HTML بـ200 أحيانًا)."""
    try:
        if not path or not Path(path).is_file() or Path(path).stat().st_size < 20_000:
            return False
        r = subprocess.run([FFPROBE, "-v", "error", "-select_streams", "v:0",
                            "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(path)],
                           capture_output=True, text=True, timeout=60)
        return "video" in (r.stdout or "")
    except Exception:
        return False


def has_audio(path):
    try:
        r = subprocess.run([FFPROBE, "-v", "error", "-select_streams", "a:0",
                            "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(path)],
                           capture_output=True, text=True, timeout=60)
        return "audio" in (r.stdout or "")
    except Exception:
        return False


def duration_of(path):
    r = subprocess.run([FFPROBE, "-v", "error", "-show_entries", "format=duration",
                        "-of", "csv=p=0", str(path)], capture_output=True, text=True, timeout=120)
    try:
        return float((r.stdout or "0").strip() or 0)
    except ValueError:
        return 0.0


def height_of(path):
    r = subprocess.run([FFPROBE, "-v", "error", "-select_streams", "v:0",
                        "-show_entries", "stream=height", "-of", "csv=p=0", str(path)],
                       capture_output=True, text=True, timeout=60)
    try:
        return int((r.stdout or "0").strip().splitlines()[0])
    except Exception:
        return 0


# ---------------------------------------------------------------- youtube
def pick_piped(data, max_height=MAX_HEIGHT):
    """أفضل فيديو ≤ السقف + أفضل صوت. بيرجّع (video_url, audio_url, muxed؟)."""
    streams = data.get("videoStreams") or []
    # لو فيه بث جاهز بالصوت — أحسن، من غير دمج
    ready = [v for v in streams
             if not v.get("videoOnly") and v.get("url")
             and 0 < (v.get("height") or 0) <= max_height]
    ready.sort(key=lambda v: v.get("height") or 0, reverse=True)
    if ready:
        return ready[0]["url"], None, True
    vids = [v for v in streams
            if v.get("videoOnly") and v.get("url") and 0 < (v.get("height") or 0) <= max_height]
    vids.sort(key=lambda v: v.get("height") or 0, reverse=True)
    auds = [a for a in (data.get("audioStreams") or []) if a.get("url")]
    auds.sort(key=lambda a: a.get("bitrate") or 0, reverse=True)
    if not vids or not auds:
        return None, None, False
    return vids[0]["url"], auds[0]["url"], False


def pick_invidious(data, max_height=MAX_HEIGHT):
    fmts = [f for f in (data.get("formatStreams") or [])
            if 0 < (f.get("height") or 0) <= max_height and f.get("url")]
    fmts.sort(key=lambda f: f.get("height") or 0, reverse=True)
    return fmts[0]["url"] if fmts else None


def mux(vpath, apath, folder):
    """يدمج فيديو+صوت. -c copy الأول (سريع)، وبعده إعادة ترميز الصوت (mp4 مش بيقبل opus)."""
    out = Path(folder) / "muxed.mp4"
    for extra in (["-c", "copy"],
                  ["-c:v", "copy", "-c:a", "aac", "-b:a", "96k"]):
        cmd = [FFMPEG, "-y", "-i", str(vpath), "-i", str(apath),
               "-map", "0:v:0", "-map", "1:a:0", *extra,
               "-movflags", "+faststart", str(out)]
        r = subprocess.run(cmd, capture_output=True, text=True,
                           timeout=max(120, min(600, budget_left())))
        if r.returncode == 0 and out.exists() and out.stat().st_size > 0 and is_video(out) and has_audio(out):
            return out
    return None


def download_youtube(vid, folder, max_height=MAX_HEIGHT):
    """Piped → Invidious (بالبروكسي) → yt-dlp بعملاء مختلفين. من غير كوكيز."""
    out = Path(folder) / "video.mp4"
    reasons = []

    for base in PIPED:
        check_budget("تحميل يوتيوب")
        try:
            data = _get_json(f"{base}/streams/{vid}", timeout=20)
            vurl, aurl, ready = pick_piped(data, max_height)
            if not vurl:
                reasons.append(f"piped {base}: مفيش بث مناسب")
                continue
            _fetch(_abs(base, vurl), out, timeout=max(60, min(180, budget_left() - 20)))
            if not is_video(out):
                reasons.append(f"piped {base}: الرد مش فيديو")
                continue
            if ready or not aurl:
                return out
            _fetch(_abs(base, aurl), Path(folder) / "audio.m4a",
                   timeout=max(60, min(120, budget_left() - 20)))
            mixed = mux(out, Path(folder) / "audio.m4a", folder)
            if mixed:
                return mixed
            reasons.append(f"piped {base}: الدمج فشل")
            # الفيديو الصامت مش نتيجة مقبولة — نكمّل على مسار تاني
        except Exception as e:
            reasons.append(f"piped {base}: {str(e)[:60]}")

    for base in INVIDIOUS:
        for q in ("?local=true", ""):
            check_budget("تحميل يوتيوب (Invidious)")
            try:
                data = _get_json(f"{base}/api/v1/videos/{vid}{q}", timeout=20)
                u = pick_invidious(data, max_height)
                if not u:
                    continue
                _fetch(_abs(base, u), out, timeout=max(60, min(180, budget_left() - 20)))
                if is_video(out):
                    return out
                reasons.append(f"invidious {base}{q}: الرد مش فيديو")
            except Exception as e:
                reasons.append(f"invidious {base}{q}: {str(e)[:60]}")

    for client in YT_CLIENTS:
        check_budget("تحميل يوتيوب (yt-dlp)")
        cmd = ["yt-dlp", "--no-playlist", "--no-warnings", "--retries", "3",
               "--fragment-retries", "3", "--socket-timeout", "20",
               "-f", f"bv*[height<={max_height}]+ba/b[height<={max_height}]/b",
               "-o", str(Path(folder) / "video.%(ext)s")]
        if client != "default":
            cmd += ["--extractor-args", f"youtube:player_client={client}"]
        cmd.append(f"https://www.youtube.com/watch?v={vid}")
        r = subprocess.run(cmd, capture_output=True, text=True,
                           timeout=max(90, min(600, budget_left() - 30)))
        _note("yt-dlp:" + client, r.returncode,
              ((r.stderr or "").strip().splitlines() or [""])[-1][:150])
        if r.returncode == 0:
            files = sorted(Path(folder).glob("video.*"), key=lambda p: p.stat().st_size, reverse=True)
            files = [f for f in files if is_video(f)]
            if files:
                return files[0]
            reasons.append(f"yt-dlp {client}: مفيش ملف فيديو")
        else:
            last = ((r.stderr or "").strip().splitlines() or [""])[-1]
            reasons.append(f"yt-dlp {client}: {last[:90]}")

    raise RuntimeError(explain_error(" | ".join(reasons), "youtube"))


# ---------------------------------------------------------------- x / twitter
def x_media_url(url, timeout=15):
    """رابط mp4 مباشر من vxtwitter/fxtwitter — من غير تسجيل دخول ولا كوكيز.
    ده اللي بيحل التغريدات العمرية: video.twimg.com مش بيعترض على IP السيرفر."""
    tid = x_status_id(url)
    if not tid:
        return None
    for tpl in X_API:
        _name = "vxtwitter" if "vxtwitter" in tpl else ("fxtwitter" if "fxtwitter" in tpl else "x-api")
        try:
            d = _get_json(tpl.format(tid), timeout=timeout, route=_name)
        except Exception:
            continue
        if not isinstance(d, dict):
            _note(_name, "bad-json", type(d).__name__)
            continue
        for u in (d.get("mediaURLs") or []):
            if isinstance(u, str) and (".mp4" in u or "video.twimg.com" in u):
                return u
        _note(_name, "no-mp4", f"hasMedia={d.get('hasMedia')} mediaURLs={len(d.get('mediaURLs') or [])}")
        for m in (d.get("media_extended") or []):
            if isinstance(m, dict) and m.get("type") in ("video", "gif") and m.get("url"):
                return m["url"]
        tw = d.get("tweet") if isinstance(d.get("tweet"), dict) else {}
        media = tw.get("media") if isinstance(tw.get("media"), dict) else {}
        for key in ("videos", "all"):
            for m in (media.get(key) or []):
                if isinstance(m, dict) and m.get("url") and m.get("type") in ("video", "gif", None):
                    return m["url"]
    return None


def download_x(url, folder):
    u = x_media_url(url)
    if not u:
        return None
    out = _fetch(u, Path(folder) / "video.mp4")
    if is_video(out):
        return out
    return None


# ---------------------------------------------------------------- errors
def explain_error(text, platform=""):
    """سبب الفشل الحقيقي بلغة المستخدم — من غير ما نخترع سبب."""
    t = (text or "").lower()
    if "sign in to confirm" in t or "not a bot" in t:
        return ("يوتيوب رافض سيرفر GitHub (بيشك إنه بوت) — كل الطرق جربت. "
                "ده قيد على IP السيرفر، مش على الكود. ابعت الفيديو نفسه كملف.")
    if "no video could be found" in t or "no video" in t:
        if platform in ("x", "twitter") or "twitter" in t:
            return ("تويتر مش راضي يدّي الفيديو — التغريدة محمية أو مفيش فيها فيديو. "
                    "جرّب تفتحها من حسابك وتشوفها بتشتغل.")
        return "مفيش فيديو متاح في الرابط ده."
    if "private video" in t:
        return "الفيديو خاص — محتاج تسجيل دخول."
    if "unavailable" in t or "not available in your country" in t:
        return "الفيديو مش متاح (اتشال أو ممنوع في بلد السيرفر)."
    if "age" in t or "login" in t or "login required" in t:
        return "المحتوى محتاج تسجيل دخول أو محمي — السيرفر مش قادر يقراه."
    if "429" in t or "too many requests" in t:
        return "الخدمة رافضة الطلبات الكتير — جرّب بعد شوية."
    if "timed out" in t or "timeout" in t:
        return "السيرفر اتأخر في الرد — جرّب تاني."
    return (text or "فشل غير معروف")[:280]


# ---------------------------------------------------------------- download
def download(url, folder, max_height=MAX_HEIGHT, media_url=""):
    """ينزّل الفيديو بأعلى جودة ≤ max_height (وإلا أفضل متاح).
    media_url: رابط mp4 مباشر حلّله الموبايل (twimg) — بننزّل منه على طول."""
    _part = Path(folder) / "video.mp4"
    if media_url:
        # v9.8.44: مضيفين محددين بس — وإلا أي URL (حتى file://) يتقري من الـrunner
        if not str(media_url).startswith("https://video.twimg.com/"):
            _note("twimg-direct", "rejected", "مضيف مش مسموح: " + str(media_url)[:60])
        else:
            try:
                out = _fetch_exact(media_url, _part,
                                   timeout=max(60, min(300, budget_left() - 20)))
                if is_video(out):
                    _note("twimg-direct", 200, f"{out.stat().st_size}B")
                    return out
                _note("twimg-direct", "not-video", f"{out.stat().st_size}B")
            except Exception as e:
                _note("twimg-direct", 0, type(e).__name__ + ": " + str(e)[:100])
            # v9.8.44: ممنوع نسيب ملف ناقص — yt-dlp بيعتبره متنزّل خلاص ويرجّع نجاح
            try:
                if _part.exists():
                    _part.unlink()
            except OSError:
                pass
    _x = download_x(url, folder)
    if _x:
        return _x

    _vid = yt_id(url)
    if _vid:
        return download_youtube(_vid, folder, max_height)

    fmt = f"bv*[height<={max_height}]+ba/b[height<={max_height}]/b"
    out = Path(folder) / "video.%(ext)s"
    last_err = ""
    for args in (["-f", fmt], ["-f", "bv*+ba/b"]):
        r = subprocess.run(["yt-dlp", "--no-playlist", "--no-warnings", "--retries", "3",
                            "--fragment-retries", "3", "--socket-timeout", "20", *args,
                            "-o", str(out), url],
                           capture_output=True, text=True,
                           timeout=max(90, min(1800, budget_left())))
        _note("yt-dlp:generic", r.returncode,
              ((r.stderr or "").strip().splitlines() or [""])[-1][:150])
        if r.returncode == 0:
            files = sorted(Path(folder).glob("video.*"), key=lambda p: p.stat().st_size, reverse=True)
            files = [f for f in files if is_video(f)]
            if files:
                return files[0]
        else:
            last_err = ((r.stderr or "").strip().splitlines() or [""])[-1]
    _plat = "youtube" if _vid else ("x" if x_status_id(url) else "")
    raise RuntimeError(explain_error(last_err, _plat))


# ---------------------------------------------------------------- compress
def compress(src, folder, limit_mb=None, height=None):
    """يضغط لتحت limit_mb. بيرجّع (المسار، الحجم)."""
    limit_mb = TARGET_MB if limit_mb is None else limit_mb
    height = MAX_HEIGHT if height is None else height
    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg مش موجود على السيرفر")
    seconds = duration_of(src)
    if seconds <= 0:
        raise RuntimeError("مش قادر أقرا مدة الفيديو")
    budget = int(limit_mb * 1024 * 1024 * 8 * 0.92 / seconds) - 64_000
    if budget < MIN_VBITRATE:
        raise RuntimeError(
            f"الفيديو {int(seconds // 60)}:{int(seconds % 60):02d} — طويل على {limit_mb:.0f}MB. "
            f"محتاج ~{max(budget // 1000, 0)} kbps وده أقل من الحد المقبول. ارفع max_mb.")
    src_h = height_of(src) or height
    out_h = min(height, src_h)            # ممنوع نكبّر فيديو صغير
    out = Path(folder) / f"small_{out_h}.mp4"
    cmd = [FFMPEG, "-y", "-i", str(src), "-vf", f"scale=-2:{out_h}",
           "-c:v", "libx264", "-preset", "veryfast", "-b:v", str(budget),
           "-maxrate", str(budget), "-bufsize", str(budget * 2),
           "-c:a", "aac", "-b:a", "64k", "-movflags", "+faststart", str(out)]
    check_budget("ضغط الفيديو")
    r = subprocess.run(cmd, capture_output=True, text=True,
                       timeout=max(120, min(1800, budget_left())))
    if r.returncode != 0 or not out.exists():
        tail = ((r.stderr or "").strip().splitlines() or [""])[-1]
        raise RuntimeError("ffmpeg فشل: " + tail[:160])
    return out, out.stat().st_size


def prepare(url, folder):
    """ينزّل ويضغط لو لازم. بيرجّع (المسار، الحجم، عمل إيه)."""
    check_budget("البداية")
    path = download(url, folder, media_url=os.environ.get("MEDIA_URL", ""))
    size = path.stat().st_size
    if size <= TARGET_MB * 1024 * 1024 and size <= UPLOAD_LIMIT:
        return path, size, "من غير ضغط"
    height = MAX_HEIGHT
    last = None
    for _ in range(3):
        check_budget("ضغط الفيديو")
        small, small_size = compress(path, folder, TARGET_MB, height)
        last = (small, small_size)
        if small_size <= UPLOAD_LIMIT:
            return small, small_size, "بعد الضغط"
        height = max(240, int(height * 0.75))
    if last and last[1] > UPLOAD_LIMIT:
        raise RuntimeError(f"أصغر نسخة {last[1] / 1048576:.1f}MB أكبر من حد تليجرام (50MB)")
    return last[0], last[1], "بعد الضغط"


# ---------------------------------------------------------------- telegram
def send_telegram(token, method, fields, file_field=None, file_path=None, timeout=900):
    """multipart بسيط بـurllib (من غير requests)."""
    boundary = "----bot" + os.urandom(8).hex()
    body = bytearray()
    for k, v in fields.items():
        body += f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode()
    if file_field and file_path:
        data = Path(file_path).read_bytes()
        body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{file_field}\"; "
                 f"filename=\"{Path(file_path).name}\"\r\nContent-Type: video/mp4\r\n\r\n").encode()
        body += data + b"\r\n"
    body += f"--{boundary}--\r\n".encode()
    req = urllib.request.Request(api_url(token, method), data=bytes(body),
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def notify(token, chat_id, text, thread_id=None):
    fields = {"chat_id": chat_id, "text": text[:3900], "disable_web_page_preview": "true"}
    if thread_id:
        fields["message_thread_id"] = thread_id
    data = urllib.parse.urlencode(fields).encode()
    req = urllib.request.Request(api_url(token, "sendMessage"), data=data)
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))


def send_media(token, path, fields, thread_id=None):
    """sendVideo، ولو اترفض sendDocument. بيرجّع رد تليجرام."""
    f = dict(fields)
    if thread_id:
        f["message_thread_id"] = thread_id
    try:
        return send_telegram(token, "sendVideo", {**f, "supports_streaming": "true"}, "video", path)
    except Exception as first:
        try:
            return send_telegram(token, "sendDocument", f, "document", path)
        except Exception as second:
            raise RuntimeError(f"تليجرام رفض الفيديو ({str(first)[:120]}) ورفض الملف كمان ({str(second)[:120]})")


# ---------------------------------------------------------------- publish
def publish(url, caption=""):
    token = os.environ.get("TG_BOT_TOKEN", "")
    chat_id = os.environ.get("TG_CHAT_ID", "")
    thread_id = os.environ.get("TG_THREAD_ID", "")
    if not token or not chat_id:
        raise RuntimeError("TG_BOT_TOKEN أو TG_CHAT_ID ناقص")
    with tempfile.TemporaryDirectory() as folder:
        path, size, how = prepare(url, folder)
        mb = size / 1048576
        fields = {"chat_id": chat_id, "caption": (caption or "")[:1000]}
        res = send_media(token, path, fields, thread_id or None)
        link = ""
        msg = (res or {}).get("result") or {}
        if msg.get("chat", {}).get("username"):
            link = f"https://t.me/{msg['chat']['username']}/{msg['message_id']}"
        return {"ok": True, "size": size, "how": how, "link": link,
                "audio": has_audio(path), "ver": SERVER_VER}


def _notified_marker():
    base = os.environ.get("RUNNER_TEMP") or tempfile.gettempdir()
    return Path(base) / "tg_notified"


def _notify_safe(token, chat_id, text, thread_id=None):
    """الإبلاغ ما يكسرش نتيجة النشر: لو فشل بنكتبه في اللوج وبس.
    لو نجح بنحط علامة عشان خطوة (إبلاغ بالفشل) في الـworkflow ما تكررش نفس الرسالة."""
    if not (token and chat_id):
        return False
    try:
        notify(token, chat_id, text, thread_id or None)
        try:
            _notified_marker().write_text("1", encoding="utf-8")
        except OSError:
            pass
        return True
    except Exception as e:
        print("NOTIFY_FAILED:", str(e)[:200])
        return False


def main():
    token = os.environ.get("TG_BOT_TOKEN", "")
    chat_id = os.environ.get("TG_CHAT_ID", "")
    thread_id = os.environ.get("TG_THREAD_ID", "")
    rid = os.environ.get("REQ_ID", "")
    rid_txt = f" · {rid}" if rid else ""

    if len(sys.argv) >= 2 and sys.argv[1] == "--probe":
        # اختبار الخط كله من غير ما ينزّل حاجة ومن غير رسالة فشل كدّابة
        _notify_safe(token, chat_id, f"✅ السيرفر متوصل وشغال · {SERVER_VER}{rid_txt}", thread_id)
        print(json.dumps({"ok": True, "probe": True, "ver": SERVER_VER}))
        return 0

    if len(sys.argv) < 2:
        print("الاستخدام: publish.py <url> [caption]")
        return 2
    url = sys.argv[1]
    caption = sys.argv[2] if len(sys.argv) > 2 else ""
    print(json.dumps({"ver": SERVER_VER, "url": url, "x_id": x_status_id(url),
                      "yt_id": yt_id(url)}, ensure_ascii=False))

    try:
        res = publish(url, caption)
    except Exception as e:
        reason = str(e)[:300]
        print(json.dumps({"ok": False, "error": reason, "ver": SERVER_VER,
                          "routes": ROUTES[-12:]}, ensure_ascii=False))
        _line = routes_line()
        _notify_safe(token, chat_id,
                     f"❌ السيرفر مقدرش ينشر{rid_txt}: {reason}"
                     + (f"\n🔎 {_line}" if _line else ""), thread_id)
        return 1

    # النجاح هنا خلاص اتحقق: الفيديو وصل. الإبلاغ بعده لوحده —
    # عشان فشل رسالة الإبلاغ ما يتحولش لـ"فشل" كدّاب على شغل نجح.
    res["req_id"] = rid
    res["routes"] = ROUTES[-12:]
    print(json.dumps(res, ensure_ascii=False))
    extra = "" if res.get("audio", True) else "\n⚠️ الفيديو من غير صوت (الدمج فشل)."
    _notify_safe(token, chat_id,
                 f"✅ اتنشر من السيرفر ({res['size'] / 1048576:.1f}MB، {res['how']}){rid_txt}"
                 + (f"\n{res['link']}" if res["link"] else "") + extra, thread_id)
    return 0


if __name__ == "__main__":
    sys.exit(main())
