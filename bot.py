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
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urljoin

import requests
from selenium import webdriver
from selenium.common.exceptions import StaleElementReferenceException, TimeoutException
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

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
                    ok = resp.getcode() in (200, 201, 204)
                    return ok, f"HTTP {resp.getcode()}"
            except urllib.error.HTTPError as e:
                err_body = e.read().decode("utf-8", errors="replace")[:180]
                return False, f"HTTP {e.code}: {err_body}"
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
            logged_user = uobj.get("username") or self.username
            log_out(f"[OK] ورود موفق به پیج @{logged_user} انجام شد.")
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
            "file_name": f"reel_{int(time.time())}{ext}",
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
                log_out(f"[PAUSE] محدودیت نرخ در presign؛ صبر {wait_sec} ثانیه...")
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

        size_mb = round(file_size / (1024 * 1024), 2)
        log_out(f"[UPLOAD] آپلود ویدیو ({size_mb} MB | Media ID: {media_id[:12]}...)...")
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
                    log_out(f"[PAUSE] محدودیت نرخ در انتشار؛ صبر {wait_sec} ثانیه...")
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
                log_out("[WAIT] ویدیو در حال پردازش است؛ صبر ۶ ثانیه...")
                time.sleep(6)
                continue

            if post_res["code"] in (400, 422):
                return "reject", f"Post HTTP {post_res['code']}: {raw_post}"
            return "retry", f"Post HTTP {post_res['code']}: {raw_post}"

        return "retry", "Max attempts reached"


# ======================= ۲. دانلود از اینستاگرام (FastDL Headless + fallback yt-dlp) =======================

def is_candidate_download_link(anchor, full_url: str) -> bool:
    lower_url = full_url.lower()
    skip_parts = (
        "fastdl.app/fa", "fastdl.app/en", "instagram.com/", "facebook.com/",
        "youtube.com/", "x.com/", "tiktok.com/", "javascript:",
    )
    if lower_url.endswith("#") or any(s in lower_url for s in skip_parts):
        return False

    clean_path = lower_url.split("?")[0]
    if clean_path.endswith((".jpg", ".jpeg", ".png", ".webp", ".svg")):
        return False

    has_download_attr = anchor.get_attribute("download") is not None
    text = (anchor.text or "").strip().lower()
    media_hints = (".mp4", "video", "media.fastdl", "scontent", "cdninstagram", "rapidcdn", "/get", "/dl", "token=")
    return has_download_attr or any(h in lower_url for h in media_hints) or ("دانلود" in text) or ("download" in text)


def build_headless_driver():
    options = Options()
    options.add_argument("--headless=new")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-gpu")
    options.add_argument("--window-size=1366,900")
    options.add_argument("--lang=fa-IR")
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_argument(f"--user-agent={USER_AGENT}")
    options.add_experimental_option("excludeSwitches", ["enable-automation"])
    options.add_experimental_option("useAutomationExtension", False)

    driver = webdriver.Chrome(options=options)
    driver.execute_cdp_cmd(
        "Page.addScriptToEvaluateOnNewDocument",
        {"source": "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"},
    )
    return driver


def download_via_fastdl(page_input: str, fastdl_url: str, save_dir: Path, max_needed: int, sent_hashes: set, sent_urls: set) -> list:
    query_value = page_input.lstrip("@") if not page_input.startswith("http") else page_input
    downloaded_files = []
    seen_in_run = set()
    driver = None

    try:
        log_out(f"[FASTDL] شروع دریافت ویدیوها برای «{query_value}»...")
        driver = build_headless_driver()
        driver.get(fastdl_url)

        search_input = WebDriverWait(driver, 25).until(
            EC.visibility_of_element_located((By.ID, "search-form-input"))
        )
        search_input.clear()
        search_input.send_keys(query_value)

        submit_btn = WebDriverWait(driver, 15).until(
            EC.element_to_be_clickable((By.ID, "searchFormButton"))
        )
        submit_btn.click()

        WebDriverWait(driver, 25).until(
            EC.presence_of_element_located((By.CSS_SELECTOR, ".search-result a[href]"))
        )
        time.sleep(2)

        ua = driver.execute_script("return navigator.userAgent;")
        session = requests.Session()
        session.headers.update({"User-Agent": ua, "Referer": "https://fastdl.app/"})
        for cookie in driver.get_cookies():
            session.cookies.set(cookie["name"], cookie["value"], domain=cookie.get("domain"))

        stale_rounds = 0
        idx = 0
        while len(downloaded_files) < max_needed and stale_rounds < 3:
            found_new = False
            anchors = driver.find_elements(By.CSS_SELECTOR, ".search-result a[href]")

            for a in anchors:
                if len(downloaded_files) >= max_needed:
                    break
                try:
                    href = a.get_attribute("href")
                    if not href:
                        continue
                    full_url = urljoin(fastdl_url, href)
                    if full_url in seen_in_run or full_url in sent_urls:
                        continue
                    seen_in_run.add(full_url)
                    if not is_candidate_download_link(a, full_url):
                        continue
                except StaleElementReferenceException:
                    continue

                found_new = True
                try:
                    with session.get(full_url, stream=True, timeout=45, allow_redirects=True) as resp:
                        resp.raise_for_status()
                        ctype = resp.headers.get("Content-Type", "").lower()
                        cdisp = resp.headers.get("Content-Disposition", "").lower()
                        is_video = (
                            "video/" in ctype
                            or ".mp4" in cdisp
                            or ("octet-stream" in ctype and (".mp4" in full_url.lower() or "video" in full_url.lower()))
                        )
                        if not is_video:
                            continue

                        idx += 1
                        fpath = save_dir / f"fastdl_{idx:02d}.mp4"
                        with open(fpath, "wb") as f:
                            for chunk in resp.iter_content(chunk_size=16384):
                                if chunk:
                                    f.write(chunk)

                        if fpath.stat().st_size < 10000:
                            fpath.unlink(missing_ok=True)
                            continue

                        h = file_sha256(fpath)
                        if h in sent_hashes:
                            log_out(f"[SKIP] ویدیوی تکراری (قبلاً ارسال شده): {fpath.name}")
                            fpath.unlink(missing_ok=True)
                            continue

                        downloaded_files.append((fpath, h, full_url))
                        log_out(f"[DL] ذخیره شد ({len(downloaded_files)}/{max_needed}): {fpath.name}")
                except Exception as e:
                    log_out(f"[WARN] خطا در دانلود لینک: {e}")

            if len(downloaded_files) >= max_needed:
                break

            try:
                driver.execute_script("window.scrollBy(0, 2200);")
                time.sleep(2.5)
            except Exception:
                pass
            stale_rounds = 0 if found_new else stale_rounds + 1

    except TimeoutException:
        log_out("[WARN] FastDL نتیجه نداد یا کپچا نمایش داده شد.")
    except Exception as e:
        log_out(f"[WARN] خطای FastDL: {e}")
    finally:
        if driver:
            try:
                driver.quit()
            except Exception:
                pass

    return downloaded_files


def download_via_ytdlp_fallback(page_input: str, save_dir: Path, max_needed: int, sent_hashes: set, sent_urls: set) -> list:
    cookies_txt = os.environ.get("IG_COOKIES_TXT", "").strip()
    target_url = page_input if page_input.startswith("http") else f"https://www.instagram.com/{page_input.lstrip('@')}/reels/"
    cookies_file = None
    if cookies_txt:
        cookies_file = save_dir / "ig_cookies.txt"
        cookies_file.write_text(cookies_txt, encoding="utf-8")

    cmd = [
        sys.executable, "-m", "yt_dlp",
        "--playlist-end", str(max_needed + 4),
        "-f", "mp4/best",
        "-o", str(save_dir / "yt_%(id)s.%(ext)s"),
        target_url,
    ]
    if cookies_file:
        cmd.extend(["--cookies", str(cookies_file)])

    log_out(f"[YTDLP] تلاش جایگزین با yt-dlp برای {target_url} ...")
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        log_out(f"[WARN] خروجی yt-dlp: {res.stderr.strip()[:260]}")

    results = []
    for fpath in sorted(save_dir.glob("yt_*.mp4")):
        if len(results) >= max_needed:
            break
        if fpath.stat().st_size < 10000:
            continue
        h = file_sha256(fpath)
        if h in sent_hashes:
            fpath.unlink(missing_ok=True)
            continue
        results.append((fpath, h, fpath.name))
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
        log_out("[ERR] مقادیر MYDOT_USER و MYDOT_PASS در GitHub Secrets تنظیم نشده‌اند!")
        sys.exit(1)

    override_page = os.environ.get("OVERRIDE_PAGE", "").strip()
    pages = [override_page] if override_page else list(cfg.get("instagram_pages", []))
    if not pages:
        log_out("[ERR] هیچ پیجی در config.json تعریف نشده است.")
        sys.exit(1)

    fastdl_url = cfg.get("fastdl_url", "https://fastdl.app/fa3eS/video")
    max_per_run = int(os.environ.get("OVERRIDE_MAX_VIDEOS") or cfg.get("max_videos_per_run", 3))
    min_delay = float(cfg.get("min_post_delay", 40))
    max_delay = float(cfg.get("max_post_delay", 75))
    caption = cfg.get("fixed_caption", "@comedy\n\n#کمدی #خنده_دار #طنز")

    mydot = MyDotSession(mydot_user, mydot_pass, COOKIE_FILE)
    if not mydot.ensure_login():
        sys.exit(1)

    total_published = 0

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        for page_name in pages:
            if total_published >= max_per_run:
                break
            needed = max_per_run - total_published
            page_dir = tmp_dir / re.sub(r"[^\w.-]+", "_", page_name)
            page_dir.mkdir(exist_ok=True)

            videos = download_via_fastdl(page_name, fastdl_url, page_dir, needed, sent_hashes, sent_urls)
            if not videos:
                videos = download_via_ytdlp_fallback(page_name, page_dir, needed, sent_hashes, sent_urls)

            for video_path, vhash, src_url in videos:
                if total_published >= max_per_run:
                    break

                status, detail = mydot.upload_and_publish_video(video_path, caption)
                if status == "ok":
                    total_published += 1
                    sent_hashes.add(vhash)
                    if src_url:
                        sent_urls.add(src_url)
                    # ذخیره فوری تاریخچه بعد از هر انتشار موفق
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
                    log_out(f"[REJECT] ویدیو رد شد و در تاریخچه ثبت می‌شود تا دوباره تلاش نشود: {detail}")
                    sent_hashes.add(vhash)
                    save_json(HISTORY_FILE, {
                        "hashes": sorted(sent_hashes)[-2000:],
                        "urls": sorted(sent_urls)[-2000:],
                    })
                    video_path.unlink(missing_ok=True)

                elif status == "throttled":
                    log_out(f"[LIMIT] محدودیت طولانی مای‌دات ({detail})؛ توقف این نوبت تا اجرای بعدی.")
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
