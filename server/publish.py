"""نشر فيديو على تليجرام من السيرفر (GitHub Actions) — من غير أي بايت على الموبايل.

الاستخدام: python3 server/publish.py <url> [caption]
المتغيرات: TG_BOT_TOKEN، TG_CHAT_ID، [TG_THREAD_ID]، [MAX_HEIGHT=480]، [TARGET_MB=10]
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path

MAX_HEIGHT = int(os.environ.get("MAX_HEIGHT", "480"))
TARGET_MB = float(os.environ.get("TARGET_MB", "10"))
UPLOAD_LIMIT = 49 * 1024 * 1024


def api_url(token, method):
    return f"https://api.telegram.org/bot{token}/{method}"


def download(url, folder, max_height=MAX_HEIGHT):
    """ينزّل الفيديو بأعلى جودة ≤ max_height (وإلا أفضل متاح)."""
    fmt = (f"bv*[height<={max_height}]+ba/b[height<={max_height}]/b")
    out = Path(folder) / "video.%(ext)s"
    cmd = ["yt-dlp", "-f", fmt, "--no-playlist", "-o", str(out), url]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        # محاولة تانية: أفضل متاح
        r2 = subprocess.run(["yt-dlp", "-f", "bv*+ba/b", "--no-playlist", "-o", str(out), url],
                            capture_output=True, text=True)
        if r2.returncode != 0:
            raise RuntimeError((r2.stderr or r.stderr or "yt-dlp فشل").strip().splitlines()[-1][:200])
    files = sorted(Path(folder).glob("video.*"), key=lambda p: p.stat().st_size, reverse=True)
    if not files:
        raise RuntimeError("مفيش ملف بعد التنزيل")
    return files[0]


def compress(src, folder, limit_mb=TARGET_MB, height=MAX_HEIGHT):
    """يضغط لتحت limit_mb. بيرجّع (المسار، الحجم)."""
    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg مش موجود على السيرفر")
    dur = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                          "-of", "csv=p=0", str(src)], capture_output=True, text=True)
    try:
        seconds = float((dur.stdout or "0").strip() or 0)
    except ValueError:
        seconds = 0
    if seconds <= 0:
        raise RuntimeError("مش قادر أقرا مدة الفيديو")
    budget = int((limit_mb * 1024 * 1024 * 8 * 0.92 / seconds) - 64_000)
    budget = max(budget, 120_000)
    out = Path(folder) / "small.mp4"
    cmd = ["ffmpeg", "-y", "-i", str(src), "-vf", f"scale=-2:{height}",
           "-c:v", "libx264", "-preset", "veryfast", "-b:v", str(budget),
           "-maxrate", str(budget), "-bufsize", str(budget * 2),
           "-c:a", "aac", "-b:a", "64k", "-movflags", "+faststart", str(out)]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0 or not out.exists():
        raise RuntimeError("ffmpeg فشل: " + (r.stderr or "").strip().splitlines()[-1][:160])
    return out, out.stat().st_size


def prepare(url, folder):
    """ينزّل ويضغط لو لازم. بيرجّع (المسار، الحجم، عمل إيه)."""
    path = download(url, folder)
    size = path.stat().st_size
    if size <= TARGET_MB * 1024 * 1024:
        return path, size, "من غير ضغط"
    small, small_size = compress(path, folder)
    if small_size > UPLOAD_LIMIT:
        raise RuntimeError(f"أصغر نسخة {small_size / 1048576:.1f}MB أكبر من حد تليجرام")
    return small, small_size, "بعد الضغط"


def send_telegram(token, method, fields, file_field=None, file_path=None):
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
    with urllib.request.urlopen(req, timeout=600) as r:
        return json.loads(r.read().decode("utf-8"))


def notify(token, chat_id, text, thread_id=None):
    fields = {"chat_id": chat_id, "text": text[:3900], "disable_web_page_preview": "true"}
    if thread_id:
        fields["message_thread_id"] = thread_id
    data = urllib.parse.urlencode(fields).encode()
    req = urllib.request.Request(api_url(token, "sendMessage"), data=data)
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))


def publish(url, caption=""):
    token = os.environ.get("TG_BOT_TOKEN", "")
    chat_id = os.environ.get("TG_CHAT_ID", "")
    thread_id = os.environ.get("TG_THREAD_ID", "")
    if not token or not chat_id:
        raise RuntimeError("TG_BOT_TOKEN أو TG_CHAT_ID ناقص")
    with tempfile.TemporaryDirectory() as folder:
        path, size, how = prepare(url, folder)
        mb = size / 1048576
        fields = {"chat_id": chat_id, "caption": caption[:1000], "supports_streaming": "true"}
        if thread_id:
            fields["message_thread_id"] = thread_id
        try:
            res = send_telegram(token, "sendVideo", fields, "video", path)
        except Exception:
            res = send_telegram(token, "sendDocument", {k: v for k, v in fields.items()
                                                       if k != "supports_streaming"}, "document", path)
        link = ""
        msg = (res or {}).get("result") or {}
        if msg.get("chat", {}).get("username"):
            link = f"https://t.me/{msg['chat']['username']}/{msg['message_id']}"
        return {"ok": True, "size": size, "how": how, "link": link}


def main():
    if len(sys.argv) < 2:
        print("الاستخدام: publish.py <url> [caption]")
        return 2
    url = sys.argv[1]
    caption = sys.argv[2] if len(sys.argv) > 2 else ""
    token = os.environ.get("TG_BOT_TOKEN", "")
    chat_id = os.environ.get("TG_CHAT_ID", "")
    try:
        res = publish(url, caption)
        res["req_id"] = os.environ.get("REQ_ID", "")
        print(json.dumps(res, ensure_ascii=False))
        if token and chat_id:
            _rid = f" · {res['req_id']}" if res.get("req_id") else ""
            notify(token, chat_id, f"✅ اتنشر من السيرفر ({res['size'] / 1048576:.1f}MB، {res['how']}){_rid}"
                                   + (f"\n{res['link']}" if res["link"] else ""),
                   os.environ.get("TG_THREAD_ID") or None)
        return 0
    except Exception as e:
        reason = str(e)[:300]
        print(json.dumps({"ok": False, "error": reason}, ensure_ascii=False))
        if token and chat_id:
            try:
                _rid2 = f" · {os.environ.get('REQ_ID', '')}" if os.environ.get("REQ_ID") else ""
                notify(token, chat_id, f"❌ السيرفر مقدرش ينشر{_rid2}: {reason}",
                       os.environ.get("TG_THREAD_ID") or None)
            except Exception:
                pass
        return 1


if __name__ == "__main__":
    sys.exit(main())
