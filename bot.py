import datetime
import hashlib
import http.cookiejar
import json
import mimetypes
import os
import random
import re
import socket
import ssl
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

import requests
from bs4 import BeautifulSoup

socket.setdefaulttimeout(60)

BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "config.json"
HISTORY_FILE = BASE_DIR / "sent_history.json"
COOKIE_FILE = BASE_DIR / "mydot_cookie.txt"

BASE_API = "https://api.mydot.one/mydot/api/v1"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

SSL_CONTEXT = ssl.create_default_context()
SSL_CONTEXT.check_hostname = False
SSL_CONTEXT.verify_mode = ssl.CERT_NONE


def log_out(text: str) -> None:
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{now}] {text}", flush=True)


def load_json(path: Path, default):
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return default


def save_json(path: Path, data) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def file_sha256(filepath: Path) -> str:
    h = hashlib.sha256()
    with open(filepath, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def clean_channel_name(raw_name: str) -> str:
    s = raw_name.strip()
    s = re.sub(r"^https?://(www\.)?(t\.me|telegram\.me)/(s/)?", "", s, flags=re.IGNORECASE)
    s = s.split("?")[0].strip("/").split("/")[0]
    return re.sub(r"[^a-zA-Z0-9_]", "", s)


def build_clean_caption(raw_text: str, remove_terms: list, hashtags: str) -> str:
    text = raw_text or ""
    out_lines = []
    for ln in text.splitlines():
        low = ln.lower()
        # حذف کل خط اگر شامل آیدی کانال یا کلمه Join و 🆔 باشد
        if any(t.lower() in low for t in remove_terms if t):
            continue
        if "join" in low and ("🆔" in ln or "➪" in ln or "@" in ln or "t.me" in low):
            continue
        ln = re.sub(r"[ \t]+", " ", ln).strip()
        if ln:
            out_lines.append(ln)
    cleaned = "\n".join(out_lines).strip()
    hashtags = (hashtags or "").strip()
    if cleaned and hashtags:
        return f"{cleaned}\n\n{hashtags}"
    return cleaned or hashtags


# ======================= ۱. کلاینت مستقیم API مای‌دات =======================

def is_throttled_response(res: dict) -> bool:
    raw = (res.get("raw") or "").lower()
    return res.get("code") == 429 or "throttled" in raw or "expected available in" in raw


def extract_throttle_seconds(res: dict) -> int:
    jitter = random.randint(3, 8)
    data = res.get("data")
    if isinstance(data, dict) and data.get("retry_after") is not None:
        try:
            return int(float(data["retry_after"])) + jitter
        except (ValueError, TypeError):
            pass
    raw_text = res.get("raw") or ""
    match = re.search(r"Expected available in\s+(\d+(?:\.\d+)?)\s+seconds?", raw_text, re.IGNORECASE)
    if match:
        return int(float(match.group(1))) + jitter
    return 60 + jitter


class MyDotSession:
    def __init__(self, username: str, password: str, cookie_path: Path):
        self.username = username
        self.password = password
        self.cookie_path = str(cookie_path)
        self.cj = http.cookiejar.MozillaCookieJar(self.cookie_path)
        if os.path.exists(self.cookie_path):
            try:
                self.cj.load(ignore_discard=True, ignore_expires=True)
            except Exception:
                pass
        https_handler = urllib.request.HTTPSHandler(context=SSL_CONTEXT)
        cookie_handler = urllib.request.HTTPCookieProcessor(self.cj)
        self.opener = urllib.request.build_opener(https_handler, cookie_handler)

    def reset_cookies(self) -> None:
        self.cj.clear()
        if os.path.exists(self.cookie_path):
            try:
                os.remove(self.cookie_path)
            except Exception:
                pass

    def _get_csrf_token(self) -> str:
        for cookie in self.cj:
            if cookie.name in ("csrftoken", "csrf_token"):
                return cookie.value
        return ""

    def save_cookies(self) -> None:
        try:
            self.cj.save(ignore_discard=True, ignore_expires=True)
        except Exception:
            pass

    def call_api(self, endpoint: str, method: str = "GET", body: dict = None) -> dict:
        url = endpoint if endpoint.startswith("http") else (BASE_API + endpoint)
        m_upper = method.upper()
        for attempt in range(3):
            headers = {
                "Accept": "application/json, text/plain, */*",
                "User-Agent": USER_AGENT,
                "Origin": "https://mydot.one",
                "Referer": "https://mydot.one/",
            }
            csrf = self._get_csrf_token()
            if csrf:
                headers["X-CSRFToken"] = csrf
            data_bytes = None
            if m_upper in ("POST", "PATCH", "PUT"):
                headers["Content-Type"] = "application/json"
                data_bytes = json.dumps(body if body is not None else {}, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(url, data=data_bytes, headers=headers, method=m_upper)
            try:
                with self.opener.open(req, timeout=35) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                    self.save_cookies()
                    try:
                        parsed = json.loads(raw)
                    except Exception:
                        parsed = None
                    return {"code": resp.getcode(), "data": parsed, "raw": raw}
            except urllib.error.HTTPError as e:
                raw = e.read().decode("utf-8", errors="replace")
                self.save_cookies()
                try:
                    parsed = json.loads(raw)
                except Exception:
                    parsed = None
                return {"code": e.code, "data": parsed, "raw": raw}
            except (urllib.error.URLError, socket.timeout, ConnectionError, OSError) as net_err:
                log_out(f"[WARN] اختلال شبکه ({attempt + 1}/3): {net_err}")
                time.sleep(5)
        return {"code": 0, "data": None, "raw": "Network error"}

    def put_presigned_file(self, upload_url: str, filepath: Path, mime_type: str = "video/mp4") -> tuple:
        file_bytes = filepath.read_bytes()
        for attempt in range(3):
            headers = {
                "Content-Type": mime_type,
                "Content-Length": str(len(file_bytes)),
                "User-Agent": USER_AGENT,
            }
            req = urllib.request.Request(upload_url, data=file_bytes, headers=headers, method="PUT")
            try:
                with urllib.request.urlopen(req, context=SSL_CONTEXT, timeout=240) as resp:
                    return resp.getcode() in (200, 201, 204), f"HTTP {resp.getcode()}"
            except urllib.error.HTTPError as e:
                return False, f"HTTP {e.code}: {e.read().decode('utf-8', errors='replace')[:180]}"
            except (urllib.error.URLError, socket.timeout, ConnectionError, OSError) as net_err:
                log_out(f"[WARN] خطای شبکه در آپلود ({attempt + 1}/3): {net_err}")
                time.sleep(5)
        return False, "Upload network timeout"

    def ensure_login(self, force: bool = False) -> bool:
        if force:
            self.reset_cookies()
        log_out(f"[AUTH] در حال ورود به مای‌دات با حساب ({self.username})...")
        login_res = self.call_api("/auth/login/", "POST", {
            "identifier": self.username,
            "password": self.password,
        })
        if login_res["code"] == 200:
            ldata = login_res.get("data") or {}
            uobj = ldata.get("user") if isinstance(ldata.get("user"), dict) else ldata
            log_out(f"[OK] ورود موفق به پیج @{uobj.get('username') or self.username} انجام شد.")
            return True
        log_out(f"[ERR] خطا در لاگین: کد {login_res['code']} | پاسخ: {(login_res.get('raw') or '')[:180]}")
        return False

    def upload_and_publish_video(self, video_path: Path, caption: str) -> tuple:
        file_size = video_path.stat().st_size
        ext = video_path.suffix.lower() or ".mp4"
        mime_type = mimetypes.guess_type(str(video_path))[0] or "video/mp4"
        if not mime_type.startswith("video/"):
            mime_type = "video/mp4"

        presign_payload = {
            "file_name": f"tg_{int(time.time())}{ext}",
            "mime_type": mime_type,
            "media_type": "video",
            "size": file_size,
        }

        while True:
            pre_res = self.call_api("/media/presign/", "POST", presign_payload)
            if is_throttled_response(pre_res):
                wait_sec = extract_throttle_seconds(pre_res)
                if wait_sec > 360:
                    return "throttled", f"Throttle {wait_sec}s in presign"
                time.sleep(wait_sec)
                continue
            if pre_res["code"] == 401:
                self.ensure_login(force=True)
                continue
            break

        raw_pre = (pre_res.get("raw") or "")[:200]
        if pre_res["code"] in (400, 413, 415, 422):
            return "reject", f"Presign HTTP {pre_res['code']}: {raw_pre}"
        if pre_res["code"] not in (200, 201) or not isinstance(pre_res.get("data"), dict):
            return "retry", f"Presign HTTP {pre_res['code']}: {raw_pre}"

        pre_data = pre_res["data"]
        upload_url = pre_data.get("upload_url") or pre_data.get("presigned_url") or pre_data.get("url")
        media_id = str(pre_data.get("media_id") or pre_data.get("id") or "")
        if not upload_url or not media_id:
            return "retry", "Invalid presign response"

        log_out(f"[UPLOAD] آپلود ویدیو ({round(file_size / (1024 * 1024), 2)} MB | Media ID: {media_id[:12]}...)...")
        put_ok, put_msg = self.put_presigned_file(upload_url, video_path, mime_type=mime_type)
        if not put_ok:
            return "retry", put_msg

        while True:
            conf_res = self.call_api(f"/media/{media_id}/confirm/", "PATCH", {})
            if is_throttled_response(conf_res):
                wait_sec = extract_throttle_seconds(conf_res)
                if wait_sec > 360:
                    return "throttled", f"Throttle {wait_sec}s in confirm"
                time.sleep(wait_sec)
                continue
            if conf_res["code"] == 401:
                self.ensure_login(force=True)
                continue
            break

        raw_conf = (conf_res.get("raw") or "")[:200]
        if conf_res["code"] in (400, 413, 415, 422):
            return "reject", f"Confirm HTTP {conf_res['code']}: {raw_conf}"
        if conf_res["code"] not in (200, 201, 204):
            return "retry", f"Confirm HTTP {conf_res['code']}: {raw_conf}"

        post_payload = {
            "dot_type": "dot",
            "content": caption,
            "media_ids": [media_id],
            "reply_permission": "everyone",
        }

        for attempt in range(3):
            while True:
                post_res = self.call_api("/dots/", "POST", post_payload)
                if is_throttled_response(post_res):
                    wait_sec = extract_throttle_seconds(post_res)
                    if wait_sec > 360:
                        return "throttled", f"Throttle {wait_sec}s in publish"
                    time.sleep(wait_sec)
                    continue
                if post_res["code"] == 401:
                    self.ensure_login(force=True)
                    continue
                break

            if post_res["code"] in (200, 201):
                post_id = (post_res.get("data") or {}).get("id") or "-"
                log_out(f"[OK] پست ویدیویی منتشر شد! (Post ID: {post_id})")
                return "ok", str(post_id)

            raw_post = (post_res.get("raw") or "")[:200]
            if post_res["code"] == 400 and any(k in raw_post.lower() for k in ("process", "ready", "pending")) and attempt < 2:
                time.sleep(6)
                continue
            if post_res["code"] in (400, 422):
                return "reject", f"Post HTTP {post_res['code']}: {raw_post}"
            return "retry", f"Post HTTP {post_res['code']}: {raw_post}"

        return "retry", "Max attempts reached"


# ======================= ۲. دانلود مستقیم ویدیو و متن از کانال عمومی تلگرام =======================

def download_videos_from_telegram(channel: str, save_dir: Path, max_needed: int, sent_hashes: set, sent_urls: set) -> list:
    url = f"https://t.me/s/{channel}"
    log_out(f"[TG] در حال بررسی کانال @{channel} ({url}) ...")
    results = []

    try:
        resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log_out(f"[ERR] خطا در باز کردن کانال @{channel}: {e}")
        return results

    soup = BeautifulSoup(resp.text, "html.parser")
    messages = soup.select("div.tgme_widget_message")
    if not messages:
        log_out(f"[WARN] پیامی در پیش‌نمایش وب کانال @{channel} پیدا نشد.")
        return results

    for msg in reversed(messages):
        if len(results) >= max_needed:
            break

        post_id = (msg.get("data-post") or "").strip()
        if not post_id or post_id in sent_urls:
            continue

        video_tag = msg.find("video")
        if not video_tag or not video_tag.get("src"):
            continue

        text_el = msg.select_one("div.tgme_widget_message_text")
        if text_el:
            for br in text_el.find_all("br"):
                br.replace_with("\n")
            raw_caption = text_el.get_text("", strip=False)
        else:
            raw_caption = ""

        video_url = video_tag["src"].strip()
        safe_id = post_id.replace("/", "_")
        fpath = save_dir / f"tg_{safe_id}.mp4"

        try:
            with requests.get(video_url, headers={"User-Agent": USER_AGENT}, stream=True, timeout=60) as vresp:
                vresp.raise_for_status()
                with open(fpath, "wb") as f:
                    for chunk in vresp.iter_content(chunk_size=32768):
                        if chunk:
                            f.write(chunk)

            if fpath.stat().st_size < 10000:
                fpath.unlink(missing_ok=True)
                continue

            h = file_sha256(fpath)
            if h in sent_hashes:
                fpath.unlink(missing_ok=True)
                continue

            results.append((fpath, h, post_id, raw_caption))
            log_out(f"[DL] ویدیو دانلود شد ({len(results)}/{max_needed}): {post_id}")
        except Exception as dl_err:
            log_out(f"[WARN] خطا در دانلود ویدیو {post_id}: {dl_err}")
            fpath.unlink(missing_ok=True)

    return results


# ======================= ۳. اجرای اصلی =======================

def main() -> None:
    cfg = load_json(CONFIG_FILE, {})
    history = load_json(HISTORY_FILE, {"hashes": [], "urls": []})
    sent_hashes = set(history.get("hashes", []))
    sent_urls = set(history.get("urls", []))

    mydot_user = os.environ.get("MYDOT_USER", "").strip()
    mydot_pass = os.environ.get("MYDOT_PASS", "").strip()
    if not mydot_user or not mydot_pass:
        log_out("[ERR] MYDOT_USER و MYDOT_PASS در GitHub Secrets تنظیم نشده‌اند!")
        sys.exit(1)

    override_page = os.environ.get("OVERRIDE_PAGE", "").strip()
    raw_channels = [override_page] if override_page else list(cfg.get("telegram_channels", []))
    channels = [clean_channel_name(c) for c in raw_channels if clean_channel_name(c)]
    if not channels:
        log_out("[ERR] هیچ کانال تلگرام معتبری در config.json تعریف نشده است.")
        sys.exit(1)

    max_per_run = int(os.environ.get("OVERRIDE_MAX_VIDEOS") or cfg.get("max_videos_per_run", 3))
    min_delay = float(cfg.get("min_post_delay", 40))
    max_delay = float(cfg.get("max_post_delay", 75))
    remove_terms = cfg.get("remove_terms", ["@Okhtapooous", "@vaybabamumad"])
    hashtags = cfg.get("hashtags", "#عروس #کمدی")

    mydot = MyDotSession(mydot_user, mydot_pass, COOKIE_FILE)
    if not mydot.ensure_login():
        sys.exit(1)

    total_published = 0

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        for ch in channels:
            if total_published >= max_per_run:
                break
            needed = max_per_run - total_published
            ch_dir = tmp_dir / ch
            ch_dir.mkdir(exist_ok=True)

            videos = download_videos_from_telegram(ch, ch_dir, needed, sent_hashes, sent_urls)
            for video_path, vhash, post_id, raw_caption in videos:
                if total_published >= max_per_run:
                    break
                final_caption = build_clean_caption(raw_caption, remove_terms, hashtags)
                status, detail = mydot.upload_and_publish_video(video_path, final_caption)
                if status == "ok":
                    total_published += 1
                    sent_hashes.add(vhash)
                    sent_urls.add(post_id)
                    save_json(HISTORY_FILE, {
                        "hashes": sorted(sent_hashes)[-2000:],
                        "urls": sorted(sent_urls)[-2000:],
                    })
                    video_path.unlink(missing_ok=True)
                    if total_published < max_per_run:
                        delay = round(random.uniform(min_delay, max_delay), 1)
                        log_out(f"[WAIT] مکث طبیعی تا پست بعدی: {delay} ثانیه...")
                        time.sleep(delay)
                elif status == "reject":
                    log_out(f"[REJECT] ویدیو رد شد: {detail}")
                    sent_hashes.add(vhash)
                    sent_urls.add(post_id)
                    save_json(HISTORY_FILE, {
                        "hashes": sorted(sent_hashes)[-2000:],
                        "urls": sorted(sent_urls)[-2000:],
                    })
                    video_path.unlink(missing_ok=True)
                elif status == "throttled":
                    log_out(f"[LIMIT] محدودیت طولانی مای‌دات ({detail})؛ توقف این نوبت.")
                    save_json(HISTORY_FILE, {
                        "hashes": sorted(sent_hashes)[-2000:],
                        "urls": sorted(sent_urls)[-2000:],
                    })
                    return
                else:
                    log_out(f"[WARN] خطای موقت در آپلود ({detail})؛ رفتن به ویدیوی بعدی.")
                    video_path.unlink(missing_ok=True)

    log_out(f"[DONE] پایان نوبت | تعداد ویدیوهای منتشرشده در مای‌دات: {total_published}")


if __name__ == "__main__":
    main()
