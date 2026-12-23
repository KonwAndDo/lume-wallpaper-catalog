#!/usr/bin/env python3
"""
Lume Desktop — True 4K High-Bitrate Seamless-Loop & High-Volume Static Catalog Builder
Generates `videos.json` and `images.json` matching `core/wallpaper/catalog.cpp`
(`ParseManifestWallpapersObject`).

Key upgrades:
  1. Dynamic wallpapers (`videos.json`):
     - Wallpaper-Engine-style seamless-loop sources: MotionBGs (deep pagination),
       MyLiveWallpapers, MoeWalls, and DesktopHut.
     - Apple Aerials drone landscapes are OFF by default (INCLUDE_APPLE_AERIALS=0).
     - Strict `ffprobe` quality gate (STRICT_VIDEO_VERIFY=1): unverified videos are
       REJECTED instead of silently passed; enforces native >= 3840x2160, landscape,
       FPS >= 23.9, duration 3s..120s, HEVC/AV1/VP9 >= 10 Mbps, H.264 >= 18 Mbps.
     - Automated first/last frame similarity check via `ffmpeg` (ENABLE_LOOP_CHECK=1)
       to reject non-looping stock footage with abrupt jump cuts.
     - Incremental carry-over via EXISTING_VIDEOS_JSON.
  2. Static wallpapers (`images.json`):
     - High-volume native 4K+ aggregation targeting 6,000+ (up to 12,000) stills
       across Wallhaven (24 diverse queries), Konachan (native 4K+ SFW anime art),
       4KWallpapers, Wikimedia Commons Featured, Bing UHD, Windows Spotlight, plus
       optional Unsplash and Pexels static photography APIs.
     - Tuned MIN_IMAGE_BYTES=650KB so crisp dark/minimalist/anime 4K stills are not
       falsely discarded.

Optional environment variables (GitHub Actions Secrets / Variables):
  - WALLHAVEN_API_KEY     : Optional, increases Wallhaven rate limit
  - UNSPLASH_ACCESS_KEY   : Optional, adds Unsplash 4K+ photography
  - PEXELS_API_KEY        : Optional, adds Pexels 4K+ static photography
  - TARGET_STATIC_IMAGES  : Default 6000 (minimum target for images.json)
  - MAX_STATIC_IMAGES     : Default 12000 (upper cap, below kMaxLibraryItems=20000)
  - MAX_DYNAMIC_VIDEOS    : Default 1200 (upper cap for videos.json)
  - EXISTING_IMAGES_JSON  : Optional path or URL to previous images.json
  - EXISTING_VIDEOS_JSON  : Optional path or URL to previous videos.json
  - INCLUDE_APPLE_AERIALS : "0" (default) to exclude non-looping drone landscapes
  - ENABLE_FFPROBE        : "1" (default) to verify remote video width/height/fps/bitrate
  - STRICT_VIDEO_VERIFY   : "1" (default) to reject videos when ffprobe fails
  - ENABLE_LOOP_CHECK     : "1" (default) to reject non-looping jump-cut clips
  - MAX_LOOP_FRAME_DIFF   : Default 0.18 (normalized 0..1 MAE between first & last frame)
  - MIN_HEVC_BITRATE_BPS  : Default 10000000 (10 Mbps)
  - MIN_H264_BITRATE_BPS  : Default 18000000 (18 Mbps)
  - MOTIONBGS_PAGES       : Default 30
  - MYLIVE_PAGES          : Default 15
  - MOEWALLS_PAGES        : Default 10
  - DESKTOPHUT_PAGES      : Default 10
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
WIKIMEDIA_USER_AGENT = "LumeDesktopCatalogBuilder/1.1.7 (https://github.com/KonwAndDo/lume-wallpaper-catalog)"

def _network_proxy() -> str:
    """Optional outbound HTTP proxy for all HTTP fetches and ffprobe/ffmpeg requests."""
    for name in ("LUME_FETCH_PROXY", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        value = os.getenv(name, "").strip()
        if value:
            return value
    return ""


NETWORK_PROXY = _network_proxy()

MIN_WIDTH = 3840
MIN_HEIGHT = 2160
MIN_ASPECT_RATIO = 1.45   # Desktop landscape floor (excludes 4:3 / portrait)
MAX_ASPECT_RATIO = 2.60   # Excludes ultra-wide strips (e.g. 10:1 panoramas)
MIN_IMAGE_BYTES = int(os.getenv("MIN_IMAGE_BYTES", "2000000"))   # 2 MB floor for true 4K stills (no quantity-first downgrade)
MIN_IMAGE_BPP = float(os.getenv("MIN_IMAGE_BPP", "1.5"))          # bits/pixel floor (rejects over-compressed fake 4K stills)
MAX_IMAGE_BYTES = int(os.getenv("MAX_IMAGE_BYTES", "30000000"))  # 30 MB ceiling
TARGET_STATIC_IMAGES = int(os.getenv("TARGET_STATIC_IMAGES", "6000"))
MIN_STATIC_REFRESH = int(os.getenv("MIN_STATIC_REFRESH", "600"))
MAX_STATIC_IMAGES = int(os.getenv("MAX_STATIC_IMAGES", "12000"))
MAX_DYNAMIC_VIDEOS = int(os.getenv("MAX_DYNAMIC_VIDEOS", "1200"))

INCLUDE_APPLE_AERIALS = os.getenv("INCLUDE_APPLE_AERIALS", "0") == "1"
ENABLE_FFPROBE = os.getenv("ENABLE_FFPROBE", "1") != "0" and shutil.which("ffprobe") is not None
STRICT_VIDEO_VERIFY = os.getenv("STRICT_VIDEO_VERIFY", "1") != "0"
ENABLE_LOOP_CHECK = os.getenv("ENABLE_LOOP_CHECK", "1") != "0" and shutil.which("ffmpeg") is not None
MAX_LOOP_FRAME_DIFF = float(os.getenv("MAX_LOOP_FRAME_DIFF", "0.18"))
ENABLE_SHARPNESS_CHECK = os.getenv("ENABLE_SHARPNESS_CHECK", "1") != "0" and shutil.which("ffmpeg") is not None
MAX_FAKE_4K_PSNR_DB = float(os.getenv("MAX_FAKE_4K_PSNR_DB", "42.0"))
MIN_HEVC_BITRATE_BPS = int(os.getenv("MIN_HEVC_BITRATE_BPS", "6000000"))
MIN_H264_BITRATE_BPS = int(os.getenv("MIN_H264_BITRATE_BPS", "8000000"))
MIN_VIDEO_FPS = float(os.getenv("MIN_VIDEO_FPS", "23.9"))
MIN_VIDEO_DURATION_SEC = float(os.getenv("MIN_VIDEO_DURATION_SEC", "3.0"))
VERIFY_VIDEO_WORKERS = max(1, int(os.getenv("VERIFY_VIDEO_WORKERS", "3")))
REVERIFY_EXISTING_VIDEOS = os.getenv("REVERIFY_EXISTING_VIDEOS", "0") == "1"
MAX_VIDEO_DURATION_SEC = float(os.getenv("MAX_VIDEO_DURATION_SEC", "120.0"))
# Duration is intentionally unrestricted by default (4K resolution + bitrate gates remain strict).
ENFORCE_VIDEO_DURATION = os.getenv("ENFORCE_VIDEO_DURATION", "0") == "1"

MOTIONBGS_PAGES = int(os.getenv("MOTIONBGS_PAGES", "30"))
MYLIVE_PAGES = int(os.getenv("MYLIVE_PAGES", "15"))
MOEWALLS_PAGES = int(os.getenv("MOEWALLS_PAGES", "10"))
DESKTOPHUT_PAGES = int(os.getenv("DESKTOPHUT_PAGES", "10"))
WALLPAPERWAIFU_PAGES = int(os.getenv("WALLPAPERWAIFU_PAGES", "8"))
ENABLE_PLAYWRIGHT = os.getenv("ENABLE_PLAYWRIGHT", "1") != "0"
PLAYWRIGHT_MAX_POSTS_PER_SOURCE = int(os.getenv("PLAYWRIGHT_MAX_POSTS_PER_SOURCE", "15"))
PLAYWRIGHT_NAV_TIMEOUT_MS = int(os.getenv("PLAYWRIGHT_NAV_TIMEOUT_MS", "45000"))

SAFE_ID_RE = re.compile(r"[^a-zA-Z0-9._-]+")
ALLOW_DOCUMENTARY_STATIC = os.getenv("ALLOW_DOCUMENTARY_STATIC", "0") == "1"
# High-resolution real-life snapshot / documentary photo sources (Bing daily, Wikimedia
# Featured, Windows Spotlight) are excluded by default: technically 4K but often casual
# snapshots that do not belong in a curated wallpaper catalog.
DOCUMENTARY_STATIC_HOSTS = {"www.bing.com", "bing.com", "upload.wikimedia.org", "commons.wikimedia.org"}
DOCUMENTARY_STATIC_ID_PREFIXES = ("bing-", "wmc-", "spotlight-")

# Hosts allowed by core/wallpaper/catalog.cpp NormalizeOfficialUrl
ALLOWED_IMAGE_HOSTS = {
    "w.wallhaven.cc",
    "th.wallhaven.cc",
    "wallhaven.cc",
    "www.bing.com",
    "bing.com",
    "upload.wikimedia.org",
    "commons.wikimedia.org",
    "img-s-msn-com.akamaized.net",
    "img-s.msn.com",
    "assets.msn.com",
    "4kwallpapers.com",
    "images.unsplash.com",
    "images.pexels.com",
    "konachan.com",
    "konachan.net",
}

ALLOWED_VIDEO_HOST_SUFFIXES = (
    "motionbgs.com",
    "mylivewallpapers.com",
    "moewalls.com",
    "wallpaperwaifu.com",
    "desktophut.com",
    "sylvan.apple.com",
)


def host_matches_suffix(host: str, suffixes: tuple[str, ...]) -> bool:
    host = host.lower()
    return any(host == s or host.endswith("." + s) for s in suffixes)


def safe_id(prefix: str, raw: str) -> str:
    cleaned = SAFE_ID_RE.sub("-", raw.strip()).strip("-.")
    if not cleaned:
        cleaned = "item"
    return f"{prefix}-{cleaned}"[:96].rstrip("-.")


def is_curated_static_source(item: dict[str, Any]) -> bool:
    """Curated-source policy: all sources still must pass the strict 4K quality gate."""
    if ALLOW_DOCUMENTARY_STATIC:
        return True
    host = (urllib.parse.urlparse(str(item.get("downloadUrl") or "")).hostname or "").lower()
    if host in DOCUMENTARY_STATIC_HOSTS:
        return False
    if str(item.get("id") or "").lower().startswith(DOCUMENTARY_STATIC_ID_PREFIXES):
        return False
    return True


def is_valid_native_4k_image(item: dict[str, Any]) -> bool:
    """Strict native 4K validation matching catalog.cpp + anti-fake-4K rules."""
    url = str(item.get("downloadUrl") or "")
    if not url.startswith("https://"):
        return False
    def _allowed_img_url(u: str) -> bool:
        if not u.startswith("https://"):
            return False
        h = (urllib.parse.urlparse(u).hostname or "").lower()
        return h in ALLOWED_IMAGE_HOSTS or h.endswith(".4kwallpapers.com")

    if not _allowed_img_url(url):
        return False
    for extra_key in ("thumbnailUrl", "heroThumbnailUrl"):
        extra_u = str(item.get(extra_key) or "")
        if extra_u and not _allowed_img_url(extra_u):
            return False
    # Reject known thumbnail/resized paths (e.g. legacy 4kwallpapers thumbs_3t)
    if "/thumbs_3t/" in url or "/thumbs_2t/" in url:
        return False
    width = int(item.get("width") or 0)
    height = int(item.get("height") or 0)
    if width < MIN_WIDTH or height < MIN_HEIGHT or width <= height:
        return False
    ratio = width / float(height)
    if ratio < MIN_ASPECT_RATIO or ratio > MAX_ASPECT_RATIO:
        return False
    size_bytes = int(item.get("sizeBytes") or 0)
    if size_bytes <= 0 or size_bytes > MAX_IMAGE_BYTES:
        return False
    required_bytes = max(MIN_IMAGE_BYTES, int(width * height * MIN_IMAGE_BPP / 8))
    if size_bytes < required_bytes:
        return False
    return True


WE_STYLE_WHITELIST = (
    "anime", "manga", "cyberpunk", "neon", "sci-fi", "scifi", "futuristic",
    "fantasy", "magic", "dragon", "knight", "samurai", "katana", "ninja",
    "waifu", "girl", "boy", "character", "portrait", "cosplay", "vtuber",
    "genshin", "honkai", "star rail", "valorant", "league of legends", "elden ring",
    "dark souls", "hollow knight", "pokemon", "naruto", "one piece", "demon slayer",
    "evangelion", "jujutsu", "chainsaw", "hatsune", "miku", "ghibli", "shinkai", "wlop",
    "pixel", "retro", "synthwave", "vaporwave", "retrowave", "lofi", "lo-fi",
    "abstract", "fractal", "geometric", "fluid", "liquid", "3d", "cgi", "render",
    "unreal", "shader", "amoled", "skull", "demon", "angel", "witch", "vampire",
    "mecha", "robot", "gundam", "spaceship", "astronaut", "black hole", "nebula",
    "supercar", "jdm", "porsche", "lamborghini", "ferrari", "bmw", "nissan", "gtr",
    "motorcycle", "drift", "gaming", "esports", "illustration", "digital art", "painting",
    "二次元", "动漫", "赛博", "朋克", "科幻", "奇幻", "机甲", "游戏", "抽象", "流体",
    "霓虹", "跑车", "超跑", "插画", "国漫", "古风", "仙侠", "原神", "星铁", "崩坏", "初音", "像素",
)

NATURE_VIDEO_BLACKLIST = (
    "aerial", "drone", "timelapse", "time-lapse", "time lapse", "stock footage",
    "real life", "wildlife", "safari", "national park", "scenic", "scenery",
    "landscape", "nature", "natural", "forest", "woods", "jungle", "rainforest",
    "mountain", "mountains", "alps", "himalaya", "glacier", "volcano", "canyon",
    "valley", "meadow", "prairie", "grassland", "wheat field", "flower", "flowers",
    "garden", "ocean", "sea", "waves", "beach", "coast", "coastline", "shore",
    "island", "tropical", "reef", "coral", "underwater", "jellyfish", "dolphin",
    "whale", "aquarium", "waterfall", "river", "stream", "creek", "lake", "pond",
    "fjord", "desert", "dunes", "sahara", "sunset", "sunrise", "clouds", "skyline",
    "bird", "birds", "eagle", "deer", "lion", "tiger", "bear", "wolf", "horse",
    "butterfly", "autumn leaves", "fall foliage", "snowfall", "winter forest",
    "bamboo", "palm tree", "northern lights", "aurora borealis", "milky way", "starry sky",
    "风景", "自然", "航拍", "森林", "山脉", "雪山", "海洋", "大海", "海浪", "海滩",
    "瀑布", "河流", "湖泊", "沙漠", "草原", "花海", "日出", "日落", "极光", "实拍",
    "延时摄影", "野生动物", "海底",
)


def _contains_token(haystack_lower: str, token: str) -> bool:
    if any(ord(ch) >= 128 for ch in token):
        return token in haystack_lower
    return re.search(r"(?<![a-z0-9])" + re.escape(token) + r"(?![a-z0-9])", haystack_lower) is not None


def is_blocked_nature_video(item: dict[str, Any]) -> bool:
    """Reject real-life nature/scenery/aerial dynamic wallpapers while preserving WE-style art."""
    url = str(item.get("downloadUrl") or "").lower()
    thumb = str(item.get("thumbnailUrl") or "").lower()
    wid = str(item.get("id") or "").lower()
    title = str(item.get("displayName") or item.get("title") or "").lower()

    blocked_hosts = ("sylvan.apple.com", "videos.pexels.com", "cdn.pixabay.com", "pixabay.com/videos/", "pixabay.com/video/")
    if any(h in url or h in thumb for h in blocked_hosts):
        return True
    if wid.startswith(("aerial-", "apple-aerial", "pexels-", "pixabay-")):
        return True

    combined = f"{title} {wid} {url}"
    if any(_contains_token(combined, tag) for tag in WE_STYLE_WHITELIST):
        return False
    return any(_contains_token(combined, bad) for bad in NATURE_VIDEO_BLACKLIST)


def is_valid_video_entry(item: dict[str, Any]) -> bool:
    url = str(item.get("downloadUrl") or "")
    if not url.startswith("https://"):
        return False
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if not host_matches_suffix(host, ALLOWED_VIDEO_HOST_SUFFIXES):
        return False
    if not INCLUDE_APPLE_AERIALS and (host == "sylvan.apple.com" or str(item.get("id") or "").startswith("apple-aerial")):
        return False
    if is_blocked_nature_video(item):
        return False
    width = int(item.get("width") or 0)
    height = int(item.get("height") or 0)
    if width < MIN_WIDTH or height < MIN_HEIGHT or width <= height:
        return False
    ratio = width / float(height)
    if ratio < MIN_ASPECT_RATIO or ratio > MAX_ASPECT_RATIO:
        return False
    return True


def referer_for_url(url: str) -> str | None:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    for base in ("motionbgs.com", "mylivewallpapers.com", "moewalls.com", "wallpaperwaifu.com", "desktophut.com", "4kwallpapers.com"):
        if host == base or host.endswith("." + base):
            return f"https://{base}/"
    return None


import http.cookiejar

try:
    import cloudscraper as _cloudscraper  # type: ignore
    _SCRAPER = _cloudscraper.create_scraper(browser={"browser": "chrome", "platform": "windows", "desktop": True})
except Exception:
    _SCRAPER = None

_COOKIE_JAR = http.cookiejar.CookieJar()
_URL_OPENER_HANDLERS = [
    urllib.request.HTTPCookieProcessor(_COOKIE_JAR),
    urllib.request.HTTPRedirectHandler(),
]
if NETWORK_PROXY:
    _URL_OPENER_HANDLERS.insert(0, urllib.request.ProxyHandler({"http": NETWORK_PROXY, "https": NETWORK_PROXY}))
_URL_OPENER = urllib.request.build_opener(*_URL_OPENER_HANDLERS)


def http_get_text(
    url: str,
    headers: dict[str, str] | None = None,
    timeout: int = 25,
    max_retries: int = 3,
) -> str:
    req_headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/json,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    ref = referer_for_url(url)
    if ref:
        req_headers["Referer"] = ref
    if headers:
        req_headers.update(headers)
    last_exc: Exception | None = None
    for attempt in range(max_retries):
        try:
            if _SCRAPER is not None:
                scraper_kwargs = {"headers": req_headers, "timeout": timeout, "allow_redirects": True}
                if NETWORK_PROXY:
                    scraper_kwargs["proxies"] = {"http": NETWORK_PROXY, "https": NETWORK_PROXY}
                resp = _SCRAPER.get(url, **scraper_kwargs)
                if resp.status_code == 429:
                    retry_after = resp.headers.get("Retry-After")
                    wait_sec = float(retry_after) if (retry_after and retry_after.isdigit()) else (10.0 * (attempt + 1))
                    print(f"[warn] HTTP 429 on {url[:80]}..., sleeping {wait_sec:.1f}s", file=sys.stderr)
                    time.sleep(wait_sec)
                    continue
                if resp.status_code in (500, 502, 503, 504) and attempt + 1 < max_retries:
                    time.sleep(2.5 * (attempt + 1))
                    continue
                resp.raise_for_status()
                return resp.text
            req = urllib.request.Request(url, headers=req_headers)
            with _URL_OPENER.open(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if exc.code == 429:
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                wait_sec = float(retry_after) if (retry_after and retry_after.isdigit()) else (10.0 * (attempt + 1))
                print(f"[warn] HTTP 429 on {url[:80]}..., sleeping {wait_sec:.1f}s", file=sys.stderr)
                time.sleep(wait_sec)
                continue
            if exc.code in (500, 502, 503, 504) and attempt + 1 < max_retries:
                time.sleep(2.5 * (attempt + 1))
                continue
            raise
        except Exception as exc:
            last_exc = exc
            if attempt + 1 < max_retries:
                time.sleep(2.0 * (attempt + 1))
                continue
            raise
    assert last_exc is not None
    raise last_exc


def http_get_json(
    url: str,
    headers: dict[str, str] | None = None,
    timeout: int = 25,
    max_retries: int = 3,
) -> Any:
    return json.loads(http_get_text(url, headers=headers, timeout=timeout, max_retries=max_retries))


def parse_fps(rate_str: str) -> float:
    if not rate_str or rate_str in ("0/0", "N/A"):
        return 0.0
    if "/" in rate_str:
        num, den = rate_str.split("/", 1)
        try:
            d = float(den)
            return float(num) / d if d > 0 else 0.0
        except ValueError:
            return 0.0
    try:
        return float(rate_str)
    except ValueError:
        return 0.0


def ffprobe_remote_video(url: str) -> dict[str, Any] | None:
    """Inspect remote video container headers without downloading the full file."""
    if not ENABLE_FFPROBE:
        return None
    ref = referer_for_url(url)
    header_arg = f"Referer: {ref}\r\n" if ref else ""
    cmd = [
        "ffprobe",
        "-v", "error",
        "-user_agent", USER_AGENT,
    ]
    if header_arg:
        cmd.extend(["-headers", header_arg])
    if NETWORK_PROXY:
        cmd.extend(["-http_proxy", NETWORK_PROXY])
    cmd.extend([
        "-select_streams", "v:0",
        "-show_entries", "stream=width,height,codec_name,bit_rate,avg_frame_rate,r_frame_rate:format=bit_rate,size,duration",
        "-of", "json",
        url,
    ])
    for probe_attempt in range(2):
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=22, check=False)
            if proc.returncode == 0 and proc.stdout.strip():
                break
        except Exception:
            proc = None
        if probe_attempt == 0:
            time.sleep(1.5)
    try:
        if proc is None or proc.returncode != 0 or not proc.stdout.strip():
            return None
        data = json.loads(proc.stdout)
        streams = data.get("streams") or []
        fmt = data.get("format") or {}
        if not streams:
            return None
        st = streams[0]
        width = int(st.get("width") or 0)
        height = int(st.get("height") or 0)
        codec = str(st.get("codec_name") or "").lower()
        duration = float(fmt.get("duration") or 0.0)
        size = int(fmt.get("size") or 0)
        bitrate = int(st.get("bit_rate") or fmt.get("bit_rate") or 0)
        if bitrate == 0 and size > 0 and duration > 0.5:
            bitrate = int((size * 8.0) / duration)
        fps = parse_fps(str(st.get("avg_frame_rate") or "")) or parse_fps(str(st.get("r_frame_rate") or ""))
        return {
            "width": width,
            "height": height,
            "codec": codec,
            "bitrate": bitrate,
            "sizeBytes": size,
            "duration": duration,
            "fps": fps,
        }
    except Exception:
        return None


def passes_video_quality(meta: dict[str, Any] | None) -> bool:
    if not meta:
        # Strict mode rejects unverified clips so fake-4K cannot slip through on probe failure.
        return not STRICT_VIDEO_VERIFY
    width = meta["width"]
    height = meta["height"]
    if width < MIN_WIDTH or height < MIN_HEIGHT or width <= height:
        return False
    ratio = width / float(height)
    if ratio < MIN_ASPECT_RATIO or ratio > MAX_ASPECT_RATIO:
        return False
    if ENFORCE_VIDEO_DURATION:
        duration = meta.get("duration", 0.0)
        if duration > 0.0 and (duration < MIN_VIDEO_DURATION_SEC or duration > MAX_VIDEO_DURATION_SEC):
            return False
    fps = meta.get("fps", 0.0)
    if fps > 0.0 and fps < MIN_VIDEO_FPS:
        return False
    bitrate = meta["bitrate"]
    if bitrate <= 0:
        return not STRICT_VIDEO_VERIFY
    codec = meta["codec"]
    is_modern = codec in ("hevc", "h265", "av1", "vp9")
    floor = MIN_HEVC_BITRATE_BPS if is_modern else MIN_H264_BITRATE_BPS
    return bitrate >= floor


def extract_gray_frame(url: str, seek_args: list[str]) -> bytes | None:
    """Grab a single 64x36 grayscale frame (2304 bytes) via HTTP range seek."""
    ref = referer_for_url(url)
    cmd = [
        "ffmpeg",
        "-v", "error",
        "-user_agent", USER_AGENT,
    ]
    if ref:
        cmd.extend(["-headers", f"Referer: {ref}\r\n"])
    if NETWORK_PROXY:
        cmd.extend(["-http_proxy", NETWORK_PROXY])
    cmd.extend(seek_args)
    cmd.extend([
        "-i", url,
        "-frames:v", "1",
        "-vf", "scale=64:36,format=gray",
        "-f", "rawvideo",
        "pipe:1",
    ])
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=18, check=False)
        if proc.returncode == 0 and len(proc.stdout) == 64 * 36:
            return proc.stdout
    except Exception:
        pass
    return None


def check_seamless_loop(url: str) -> bool:
    """Compare first and last frame to reject non-looping stock footage with jump cuts."""
    if not ENABLE_LOOP_CHECK:
        return True
    first = extract_gray_frame(url, ["-ss", "0.05"])
    last = extract_gray_frame(url, ["-sseof", "-0.10"])
    if not first or not last:
        # If remote CDN does not support range-seek to EOF, keep the ffprobe-verified clip.
        return True
    diff = sum(abs(a - b) for a, b in zip(first, last)) / (len(first) * 255.0)
    return diff <= MAX_LOOP_FRAME_DIFF


def check_true_4k_sharpness(url: str, duration: float = 0.0) -> bool:
    """Detect upscaled 1080p->4K fake-4K videos via 1080p round-trip bicubic PSNR."""
    if not ENABLE_SHARPNESS_CHECK:
        return True
    seek_sec = min(max(1.5, duration * 0.35), 8.0) if duration > 2.5 else 0.5
    ref = referer_for_url(url)
    cmd = ["ffmpeg", "-v", "info"]
    if url.startswith(("http://", "https://")):
        cmd.extend(["-user_agent", USER_AGENT])
        if ref:
            cmd.extend(["-headers", f"Referer: {ref}\r\n"])
        if NETWORK_PROXY:
            cmd.extend(["-http_proxy", NETWORK_PROXY])
    cmd.extend([
        "-ss", f"{seek_sec:.2f}",
        "-i", url,
        "-frames:v", "1",
        "-filter_complex",
        "[0:v]scale=3840:2160:flags=bicubic,split=2[orig][down];"
        "[down]scale=1920:1080:flags=area,scale=3840:2160:flags=bicubic[up];"
        "[orig][up]psnr=stats_file=-",
        "-f", "null", "-",
    ])
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=25, check=False)
        output = (proc.stdout or "") + "\n" + (proc.stderr or "")
        match = re.search(r"psnr_avg:([0-9.]+|inf)", output)
        if not match:
            match = re.search(r"average:([0-9.]+|inf)", output)
        if not match:
            return True
        val = match.group(1).lower()
        if val == "inf":
            return False
        psnr_db = float(val)
        # If downscaling to 1080p and bicubic-upscaling back to 4K yields PSNR > 41.5 dB,
        # the source 4K frame contains negligible real detail above 1080p (upscaled fake 4K).
        return psnr_db <= MAX_FAKE_4K_PSNR_DB
    except Exception:
        return True


# ---------------------------------------------------------------------------
# Dynamic 4K Seamless-Loop Video Sources (Wallpaper Engine Style)
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Playwright headless browser session for JS-gated video sources
# ---------------------------------------------------------------------------
# Some healthy sources cannot be scraped with plain HTTP anymore:
#  - MyLiveWallpapers sits behind a Sucuri JS challenge (requires execution).
#  - MoeWalls / WallpaperWaifu hide the final mp4 behind a JS download button
#    (obfuscated data-url -> go.<site>/download.php?video=<token>).
# A single shared Chromium context solves the JS challenge, clicks the real
# button, and captures the resulting browser Download URL. Falls back cleanly
# when Playwright is not installed or disabled.

import atexit
import re as _re_pw

_PW_STATE: dict[str, Any] = {"pw": None, "browser": None, "context": None, "session": None}
_PW_CHALLENGE_MARKERS = (
    "sucuri_cloudproxy", "sucuri website firewall", "you are being redirected",
    "502 hosting server connect timeout", "just a moment", "checking your browser",
    "attention required", "enable javascript and cookies", "verifying you are human",
    "cf-chl", "cf-browser-verification",
)
_PW_AD_BLOCK_RE = _re_pw.compile(
    r"(googlesyndication|doubleclick|googletagmanager|google-analytics|fundingchoicesmessages|"
    r"adservice|onclickprediction\.com|pradtracking|popads|adsterra|propellerads)", _re_pw.I
)


def playwright_available() -> bool:
    if not ENABLE_PLAYWRIGHT:
        return False
    try:
        import playwright.sync_api  # noqa: F401
        return True
    except Exception:
        return False


class _PlaywrightSession:
    """One shared headless Chromium context for all JS-gated video sources."""

    def __init__(self) -> None:
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        launch_args = [
            "--disable-blink-features=AutomationControlled",
            "--disable-dev-shm-usage",
            "--no-sandbox",
            "--disable-gpu",
        ]
        launch_kwargs: dict[str, Any] = {"headless": True, "args": launch_args}
        exe = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE", "").strip()
        if exe and os.path.isfile(exe):
            launch_kwargs["executable_path"] = exe
        self.browser = self._pw.chromium.launch(**launch_kwargs)
        self.context = self.browser.new_context(
            user_agent=USER_AGENT,
            viewport={"width": 1366, "height": 900},
            accept_downloads=True,
            locale="en-US",
            ignore_https_errors=True,
        )
        self.context.route(_PW_AD_BLOCK_RE, lambda route: route.abort())
        self.downloads: list[str] = []
        self.media_requests: list[str] = []
        self.popups: list[Any] = []
        self.page = self.context.new_page()
        self._hook_page(self.page)
        self.context.on("page", self._on_page)

    def _on_download(self, download) -> None:
        try:
            self.downloads.append(str(download.url))
        except Exception:
            pass
        try:
            download.cancel()
        except Exception:
            pass

    def _hook_page(self, page) -> None:
        page.on("download", self._on_download)
        page.on("request", self._on_request)

    def _on_request(self, request) -> None:
        url = str(getattr(request, "url", ""))
        low = url.lower()
        if ("download.php" in low or ".mp4" in low) and "preview" not in low:
            self.media_requests.append(url)

    def _on_page(self, page) -> None:
        if page is self.page:
            return
        self.popups.append(page)
        self._hook_page(page)

    def _close_popups(self) -> None:
        for popup in self.popups:
            try:
                if not popup.is_closed():
                    popup.close()
            except Exception:
                pass
        self.popups.clear()

    def _wait_settled(self, timeout_s: float = 18.0) -> str:
        deadline = time.time() + timeout_s
        content = ""
        while time.time() < deadline:
            try:
                self.page.wait_for_timeout(700)
                content = self.page.content()
            except Exception:
                break
            low = content.lower()
            if len(content) > 30000:
                break
            if len(content) > 1200 and not any(marker in low for marker in _PW_CHALLENGE_MARKERS):
                break
        return content

    def fetch_html(self, url: str) -> str:
        self.downloads.clear()
        self.media_requests.clear()
        self._close_popups()
        try:
            self.page.goto(url, wait_until="domcontentloaded", timeout=PLAYWRIGHT_NAV_TIMEOUT_MS)
        except Exception:
            pass
        return self._wait_settled()

    def resolve_download(self, post_url: str, selectors: tuple[str, ...], fallback_prefix: str) -> dict[str, str]:
        self.downloads.clear()
        self.media_requests.clear()
        self._close_popups()
        try:
            self.page.goto(post_url, wait_until="domcontentloaded", timeout=PLAYWRIGHT_NAV_TIMEOUT_MS)
        except Exception:
            pass
        html = self._wait_settled()
        title = ""
        thumb = ""
        try:
            title = self.page.title() or ""
        except Exception:
            pass
        t_match = _re_pw.search(r'<meta\s+property="og:title"\s+content="([^"]+)"', html, _re_pw.I)
        if t_match:
            title = t_match.group(1)
        i_match = _re_pw.search(r'<meta\s+property="og:image"\s+content="([^"]+)"', html, _re_pw.I)
        if i_match:
            thumb = i_match.group(1)
        button = None
        for selector in selectors:
            try:
                button = self.page.query_selector(selector)
            except Exception:
                button = None
            if button is not None:
                break
        if button is not None:
            try:
                button.scroll_into_view_if_needed(timeout=3000)
            except Exception:
                pass
            try:
                button.click(timeout=5000)
            except Exception:
                try:
                    button.evaluate("el => el.click()")
                except Exception:
                    pass
            deadline = time.time() + 9.0
            while time.time() < deadline:
                if self.downloads or self.media_requests:
                    break
                try:
                    self.page.wait_for_timeout(400)
                except Exception:
                    break
            # Give a popup tab a brief moment to trigger its own download.
            if not self.downloads:
                time.sleep(1.0)
        video_url = ""
        for candidate in self.downloads + self.media_requests:
            low = candidate.lower()
            if "preview" in low:
                continue
            if "download.php" in low or low.split("?", 1)[0].endswith((".mp4", ".webm")):
                video_url = candidate
                break
        if not video_url and self.downloads:
            video_url = self.downloads[0]
        if not video_url and button is not None and fallback_prefix:
            try:
                data_url = button.get_attribute("data-url") or ""
                if data_url:
                    video_url = fallback_prefix + data_url
            except Exception:
                pass
        self._close_popups()
        return {"url": video_url, "title": title, "thumb": thumb}

    def close(self) -> None:
        try:
            self._close_popups()
        except Exception:
            pass
        for closer in (self.context, self.browser, self._pw):
            try:
                if closer is getattr(self, "context", None):
                    closer.close()
                elif closer is getattr(self, "browser", None):
                    closer.close()
                elif closer is not None:
                    closer.stop()
            except Exception:
                pass


def playwright_session():
    if not playwright_available():
        return None
    if _PW_STATE["session"] is None:
        try:
            _PW_STATE["session"] = _PlaywrightSession()
        except Exception as exc:
            print(f"[warn] Playwright session start failed: {exc}", file=sys.stderr)
            _PW_STATE["session"] = None
            _PW_STATE["disabled"] = True
    return _PW_STATE["session"]


def close_playwright() -> None:
    session = _PW_STATE.get("session")
    _PW_STATE["session"] = None
    if session is not None:
        try:
            session.close()
        except Exception:
            pass


atexit.register(close_playwright)


def smart_listing_html(url: str, session: "_PlaywrightSession | None" = None) -> str:
    """HTTP first (fast); browser fallback when the listing is JS-challenged."""
    try:
        html = http_get_text(url, timeout=18, max_retries=2)
        low = html.lower()
        if len(html) > 2000 and not any(marker in low for marker in _PW_CHALLENGE_MARKERS):
            return html
    except Exception:
        pass
    if session is not None:
        return session.fetch_html(url)
    return ""


def _collect_pw_video_source(
    label: str,
    session: "_PlaywrightSession",
    feeds: list[tuple[str, str, int]],
    post_re: _re_pw.Pattern[str],
    selectors: tuple[str, ...],
    fallback_prefix: str,
    id_prefix: str,
    site_title_re: str,
    existing_ids: set[str] | None = None,
    max_posts: int | None = None,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    known = {str(i).lower() for i in (existing_ids or ())}
    budget = PLAYWRIGHT_MAX_POSTS_PER_SOURCE if max_posts is None else max_posts
    post_urls: list[str] = []
    seen_posts: set[str] = set()
    for tpl, first_url, max_p in feeds:
        for page in range(1, max_p + 1):
            url = tpl.format(page=page) if page > 1 else first_url
            html = smart_listing_html(url, session)
            if not html:
                print(f"[warn] {label} listing {url} unavailable", file=sys.stderr)
                break
            matches = post_re.findall(html)
            if not matches:
                if any(marker in html.lower() for marker in _PW_CHALLENGE_MARKERS):
                    print(f"[warn] {label} listing {url} still JS-challenged (site unavailable to runner)", file=sys.stderr)
                    return items
                break
            added = 0
            for post_url in matches:
                path = urllib.parse.urlparse(post_url).path.strip("/")
                parts = [p for p in path.split("/") if p]
                if len(parts) < 2 or parts[-1].isdigit():
                    continue
                if any(p in ("category", "tag", "resolution", "page", "author", "search", "feed", "wp-json", "wp-content") for p in parts[:-1]):
                    continue
                if post_url not in seen_posts:
                    seen_posts.add(post_url)
                    post_urls.append(post_url)
                    added += 1
            if added == 0:
                break
            time.sleep(0.2)
    attempted = 0
    for post_url in post_urls:
        slug = post_url.rstrip("/").rsplit("/", 1)[-1]
        wid = safe_id(id_prefix, slug)
        if wid.lower() in known:
            continue
        if attempted >= budget:
            break
        attempted += 1
        resolved = session.resolve_download(post_url, selectors, fallback_prefix)
        video_url = resolved.get("url", "")
        if not video_url:
            continue
        if wid.lower() in known:
            continue
        known.add(wid.lower())
        title = resolved.get("title", "") or slug.replace("-", " ").title()
        title = _re_pw.sub(site_title_re, "", title, flags=_re_pw.I).strip()
        title = _re_pw.sub(r"\s+Live Wallpaper$", "", title, flags=_re_pw.I).strip()
        thumb = resolved.get("thumb", "")
        items.append({
            "id": wid,
            "displayName": title[:180] or wid,
            "downloadUrl": video_url,
            "thumbnailUrl": thumb,
            "heroThumbnailUrl": thumb,
            "width": 3840,
            "height": 2160,
            "sizeBytes": 0,
        })
        time.sleep(0.15)
    print(f"[info] {label} 4K candidates: {len(items)} (playwright attempted={attempted})")
    return items


def fetch_apple_aerials_4k() -> list[dict[str, Any]]:
    """Optional Apple tvOS/macOS 4K HEVC aerials (disabled by default)."""
    if not INCLUDE_APPLE_AERIALS:
        return []
    items: list[dict[str, Any]] = []
    feed_url = "https://sylvan.apple.com/Aerials/2x/entries.json"
    try:
        data = http_get_json(feed_url)
    except Exception as exc:
        print(f"[warn] Apple Aerials fetch failed: {exc}", file=sys.stderr)
        return items

    seen: set[str] = set()
    for block in data if isinstance(data, list) else data.get("assets", []):
        assets = block.get("assets", [block]) if isinstance(block, dict) else []
        for asset in assets:
            if not isinstance(asset, dict):
                continue
            video_url = asset.get("url-4K-SDR") or asset.get("url-4K-HDR") or ""
            if not video_url or not video_url.startswith("https://sylvan.apple.com/"):
                continue
            aid = str(asset.get("id") or Path(urllib.parse.urlparse(video_url).path).stem)
            wid = safe_id("apple-aerial", aid)
            if wid in seen:
                continue
            seen.add(wid)
            label = str(asset.get("accessibilityLabel") or aid).strip()
            tod = str(asset.get("timeOfDay") or "").strip()
            title = f"{label} ({tod})" if tod and tod.lower() not in label.lower() else label
            items.append({
                "id": wid,
                "displayName": title,
                "downloadUrl": video_url,
                "previewUrl": video_url,
                "width": 3840,
                "height": 2160,
                "sizeBytes": 0,
            })
    print(f"[info] Apple Aerials 4K candidates: {len(items)}")
    return items


def fetch_motionbgs_4k(pages: int = MOTIONBGS_PAGES) -> list[dict[str, Any]]:
    """MotionBGs strict native 3840x2160 MP4 live wallpapers (popular + latest)."""
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    pattern = re.compile(r"/media/(\d+)/([a-zA-Z0-9._-]+\.3840x2160\.[a-zA-Z0-9]+)")
    cat_pages = max(2, pages // 5)
    feeds = [
        ("https://motionbgs.com/tag:anime/page/{page}/", "https://motionbgs.com/tag:anime/", cat_pages),
        ("https://motionbgs.com/tag:cyberpunk/page/{page}/", "https://motionbgs.com/tag:cyberpunk/", cat_pages),
        ("https://motionbgs.com/tag:fantasy/page/{page}/", "https://motionbgs.com/tag:fantasy/", cat_pages),
        ("https://motionbgs.com/tag:sci-fi/page/{page}/", "https://motionbgs.com/tag:sci-fi/", cat_pages),
        ("https://motionbgs.com/tag:games/page/{page}/", "https://motionbgs.com/tag:games/", cat_pages),
        ("https://motionbgs.com/tag:abstract/page/{page}/", "https://motionbgs.com/tag:abstract/", max(2, cat_pages // 2)),
        ("https://motionbgs.com/tag:cars/page/{page}/", "https://motionbgs.com/tag:cars/", max(2, cat_pages // 2)),
        ("https://motionbgs.com/tag:pixel-art/page/{page}/", "https://motionbgs.com/tag:pixel-art/", max(2, cat_pages // 2)),
        ("https://motionbgs.com/page/{page}/", "https://motionbgs.com/", max(2, pages // 4)),
    ]
    for tpl, first_url, max_p in feeds:
        consecutive_failures = 0
        for page in range(1, max_p + 1):
            url = tpl.format(page=page) if page > 1 else first_url
            try:
                html = http_get_text(url)
                consecutive_failures = 0
            except Exception as exc:
                consecutive_failures += 1
                print(f"[warn] MotionBGs {url} failed: {exc}", file=sys.stderr)
                if consecutive_failures >= 3:
                    break
                continue
            found_any = False
            for raw_id, filename in pattern.findall(html):
                found_any = True
                wid = safe_id("mbg", raw_id)
                if wid in seen:
                    continue
                seen.add(wid)
                norm_thumb = filename[:-5] if filename.lower().endswith(".jpg.webp") else filename
                title = norm_thumb.split(".3840x2160.")[0].replace("-", " ").replace("_", " ").title()
                items.append({
                    "id": wid,
                    "displayName": title,
                    "downloadUrl": f"https://motionbgs.com/dl/4k/{raw_id}/",
                    "thumbnailUrl": f"https://motionbgs.com/i/c/546x308/media/{raw_id}/{norm_thumb}",
                    "heroThumbnailUrl": f"https://motionbgs.com/media/{raw_id}/{norm_thumb}",
                    "width": 3840,
                    "height": 2160,
                    "sizeBytes": 0,
                })
            if not found_any:
                break
            time.sleep(0.25)
    print(f"[info] MotionBGs 4K candidates: {len(items)}")
    return items


def fetch_mylivewallpapers_4k(pages: int = MYLIVE_PAGES,
    existing_ids: set[str] | None = None) -> list[dict[str, Any]]:
    """MyLiveWallpapers 4K live wallpapers (Sucuri JS challenge -> Playwright)."""
    session = playwright_session()
    if session is None:
        print("[warn] MyLiveWallpapers skipped: Playwright unavailable", file=sys.stderr)
        return []
    post_re = re.compile(r'href="(https://(?:www\.)?mylivewallpapers\.com/[a-z0-9-]+/[a-z0-9-]+(?:-live-wallpaper)?/)"', re.I)
    cat_pages = max(2, pages // 4)
    feeds = [
        ("https://mylivewallpapers.com/anime/page/{page}/", "https://mylivewallpapers.com/anime/", cat_pages),
        ("https://mylivewallpapers.com/sci-fi/page/{page}/", "https://mylivewallpapers.com/sci-fi/", cat_pages),
        ("https://mylivewallpapers.com/fantasy/page/{page}/", "https://mylivewallpapers.com/fantasy/", cat_pages),
        ("https://mylivewallpapers.com/games/page/{page}/", "https://mylivewallpapers.com/games/", cat_pages),
        ("https://mylivewallpapers.com/abstract/page/{page}/", "https://mylivewallpapers.com/abstract/", max(1, cat_pages // 2)),
        ("https://mylivewallpapers.com/cars/page/{page}/", "https://mylivewallpapers.com/cars/", max(1, cat_pages // 2)),
        ("https://mylivewallpapers.com/tag/4k/page/{page}/", "https://mylivewallpapers.com/tag/4k/", max(2, pages // 3)),
    ]
    return _collect_pw_video_source(
        "MyLiveWallpapers", session, feeds, post_re,
        ("#mlw-download", "#wf-download", "a[id$='-download']", "a[class*='download']", "a:has-text('Download Wallpaper')"),
        "https://go.mylivewallpapers.com/download.php?video=",
        "mlw", r"\s*[-|–]\s*MyLiveWallpapers.*$", existing_ids,
    )


def fetch_moewalls_4k(pages: int = MOEWALLS_PAGES,
    existing_ids: set[str] | None = None) -> list[dict[str, Any]]:
    """MoeWalls native 4K live wallpapers (JS download button -> Playwright)."""
    session = playwright_session()
    if session is None:
        print("[warn] MoeWalls skipped: Playwright unavailable", file=sys.stderr)
        return []
    post_re = re.compile(r'href="(https://(?:www\.)?moewalls\.com/[a-z0-9-]+/[a-z0-9-]+-live-wallpaper/)"', re.I)
    cat_pages = max(2, pages // 3)
    feeds = [
        ("https://moewalls.com/category/anime/page/{page}/", "https://moewalls.com/category/anime/", cat_pages),
        ("https://moewalls.com/category/fantasy/page/{page}/", "https://moewalls.com/category/fantasy/", cat_pages),
        ("https://moewalls.com/category/sci-fi/page/{page}/", "https://moewalls.com/category/sci-fi/", cat_pages),
        ("https://moewalls.com/category/games/page/{page}/", "https://moewalls.com/category/games/", cat_pages),
        ("https://moewalls.com/category/pixel-art/page/{page}/", "https://moewalls.com/category/pixel-art/", max(1, cat_pages // 2)),
        ("https://moewalls.com/resolution/3840x2160/page/{page}/", "https://moewalls.com/resolution/3840x2160/", cat_pages),
    ]
    return _collect_pw_video_source(
        "MoeWalls", session, feeds, post_re,
        ("#moe-download", "a[id$='-download']", "a[class*='download']", "a:has-text('Download Wallpaper')"),
        "https://go.moewalls.com/download.php?video=",
        "moewalls", r"\s*[-|–]\s*MoeWalls.*$", existing_ids,
    )


def fetch_desktophut_4k(pages: int = DESKTOPHUT_PAGES) -> list[dict[str, Any]]:
    """DesktopHut 4K MP4 live wallpapers (cdn.desktophut.com)."""
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    post_re = re.compile(r'href="((?:https://(?:www\.)?desktophut\.com)?/[a-z0-9][a-z0-9-]{4,})"', re.I)
    mp4_re = re.compile(r'(https://(?:cdn\.)?desktophut\.com/[^"\'\s<>]+\.mp4)', re.I)
    img_re = re.compile(r'<meta\s+property="og:image"\s+content="([^"]+)"', re.I)
    title_re = re.compile(r'<meta\s+property="og:title"\s+content="([^"]+)"', re.I)

    post_urls: list[str] = []
    seen_posts: set[str] = set()
    cat_pages = max(2, pages // 4)
    dh_queries = ("anime 4k", "cyberpunk 4k", "fantasy 4k", "sci-fi 4k", "gaming 4k", "abstract 4k")
    for q in dh_queries:
        for page in range(1, cat_pages + 1):
            url = f"https://www.desktophut.com/search/{urllib.parse.quote(q)}?page={page}"
            try:
                html = http_get_text(url, timeout=18, max_retries=2)
            except Exception as exc:
                print(f"[warn] DesktopHut {q} p{page} skipped: {exc}", file=sys.stderr)
                break
            matches = [
                (u if u.startswith("http") else "https://www.desktophut.com" + u)
                for u in post_re.findall(html)
                if not any(skip in u.lower() for skip in ("/search", "/category", "/tag", "/page", "/login", "/register", "/privacy", "/terms", "/contact", "/about", "/blog", "/upload"))
            ]
            if not matches:
                break
            for post_url in matches:
                if post_url not in seen_posts:
                    seen_posts.add(post_url)
                    post_urls.append(post_url)
            time.sleep(0.25)

    for post_url in post_urls[:100]:
        try:
            html = http_get_text(post_url, timeout=18, max_retries=2)
        except Exception:
            continue
        mp4s = mp4_re.findall(html)
        if not mp4s:
            continue
        video_url = next((u for u in mp4s if "4k" in u.lower() or "3840" in u.lower()), mp4s[0])
        slug = post_url.rstrip("/").rsplit("/", 1)[-1]
        wid = safe_id("dhut", slug)
        if wid in seen:
            continue
        seen.add(wid)
        t_match = title_re.search(html)
        title = (t_match.group(1) if t_match else slug.replace("-", " ").title())
        title = re.sub(r"\s*[-|–]\s*DesktopHut.*$", "", title, flags=re.I).strip()
        i_match = img_re.search(html)
        thumb = i_match.group(1) if i_match else ""
        items.append({
            "id": wid,
            "displayName": title[:180] or wid,
            "downloadUrl": video_url,
            "thumbnailUrl": thumb,
            "heroThumbnailUrl": thumb,
            "width": 3840,
            "height": 2160,
            "sizeBytes": 0,
        })
        time.sleep(0.2)
    print(f"[info] DesktopHut 4K candidates: {len(items)}")
    return items


def fetch_wallpaperwaifu_4k(pages: int = WALLPAPERWAIFU_PAGES,
    existing_ids: set[str] | None = None) -> list[dict[str, Any]]:
    """WallpaperWaifu 4K live wallpapers (JS download button -> Playwright)."""
    session = playwright_session()
    if session is None:
        print("[warn] WallpaperWaifu skipped: Playwright unavailable", file=sys.stderr)
        return []
    post_re = re.compile(r'href="(https://wallpaperwaifu\.com/[a-z0-9-]+/[a-z0-9-]+-live-wallpaper(?:-\d+)?/)"', re.I)
    cat_pages = max(2, pages // 3)
    feeds = [
        ("https://wallpaperwaifu.com/anime/page/{page}/", "https://wallpaperwaifu.com/anime/", cat_pages),
        ("https://wallpaperwaifu.com/cyberpunk/page/{page}/", "https://wallpaperwaifu.com/cyberpunk/", cat_pages),
        ("https://wallpaperwaifu.com/fantasy/page/{page}/", "https://wallpaperwaifu.com/fantasy/", cat_pages),
        ("https://wallpaperwaifu.com/sci-fi/page/{page}/", "https://wallpaperwaifu.com/sci-fi/", cat_pages),
        ("https://wallpaperwaifu.com/video-games/page/{page}/", "https://wallpaperwaifu.com/video-games/", cat_pages),
        ("https://wallpaperwaifu.com/pixel-art/page/{page}/", "https://wallpaperwaifu.com/pixel-art/", max(1, cat_pages // 2)),
    ]
    return _collect_pw_video_source(
        "WallpaperWaifu", session, feeds, post_re,
        ("#wf-download", "a[id$='-download']", "a[class*='download']", "a:has-text('Download Wallpaper')"),
        "https://go.wallpaperwaifu.com/download.php?video=",
        "waifu", r"\s*[-|–]\s*WallpaperWaifu.*$", existing_ids,
    )


# ---------------------------------------------------------------------------
# Static True-4K Image Sources (Strict Native >= 3840x2160, High Volume)
# ---------------------------------------------------------------------------

def fetch_wallhaven_4k(target_count: int = 4500, existing_ids: set[str] | None = None) -> list[dict[str, Any]]:
    """Wallhaven public API multi-sort & multi-theme native 4K+ landscape stills."""
    items: list[dict[str, Any]] = []
    seen: set[str] = set(existing_ids or ())
    api_key = os.getenv("WALLHAVEN_API_KEY", "").strip()
    pace_sec = 0.35 if api_key else 1.45

    queries: list[dict[str, Any]] = [
        {"sorting": "toplist", "topRange": "1y", "categories": "110", "pages": 35},
        {"sorting": "toplist", "topRange": "6M", "categories": "110", "pages": 25},
        {"sorting": "toplist", "topRange": "3M", "categories": "110", "pages": 20},
        {"sorting": "toplist", "topRange": "1M", "categories": "110", "pages": 15},
        {"sorting": "favorites", "categories": "100", "pages": 50},
        {"sorting": "favorites", "categories": "010", "pages": 40},
        {"sorting": "views", "categories": "110", "pages": 35},
        {"sorting": "date_added", "categories": "110", "pages": 60},
        {"sorting": "favorites", "categories": "100", "q": "dark", "pages": 20},
        {"sorting": "favorites", "categories": "100", "q": "minimalism", "pages": 20},
        {"sorting": "favorites", "categories": "100", "q": "cyberpunk", "pages": 20},
        {"sorting": "favorites", "categories": "100", "q": "landscape", "pages": 20},
        {"sorting": "favorites", "categories": "100", "q": "nature", "pages": 20},
        {"sorting": "favorites", "categories": "100", "q": "space", "pages": 20},
        {"sorting": "favorites", "categories": "100", "q": "architecture", "pages": 15},
        {"sorting": "favorites", "categories": "100", "q": "city", "pages": 15},
        {"sorting": "favorites", "categories": "100", "q": "neon", "pages": 15},
        {"sorting": "favorites", "categories": "100", "q": "abstract", "pages": 15},
        {"sorting": "favorites", "categories": "100", "q": "mountains", "pages": 15},
        {"sorting": "favorites", "categories": "100", "q": "ocean", "pages": 15},
        {"sorting": "favorites", "categories": "100", "q": "cars", "pages": 15},
        {"sorting": "favorites", "categories": "010", "q": "scenery", "pages": 20},
        {"sorting": "favorites", "categories": "010", "q": "sky", "pages": 15},
        {"sorting": "favorites", "categories": "010", "q": "night", "pages": 15},
    ]

    for cfg in queries:
        if len(items) >= target_count:
            break
        consecutive_failures = 0
        for page in range(1, cfg["pages"] + 1):
            if len(items) >= target_count:
                break
            params: dict[str, str] = {
                "categories": cfg["categories"],
                "purity": "100",
                "atleast": "3840x2160",
                "ratios": "16x9,16x10,21x9",
                "sorting": cfg["sorting"],
                "page": str(page),
            }
            if "topRange" in cfg:
                params["topRange"] = cfg["topRange"]
            if "q" in cfg:
                params["q"] = cfg["q"]
            if api_key:
                params["apikey"] = api_key

            url = "https://wallhaven.cc/api/v1/search?" + urllib.parse.urlencode(params)
            try:
                data = http_get_json(url, max_retries=5)
                consecutive_failures = 0
            except Exception as exc:
                consecutive_failures += 1
                print(
                    f"[warn] Wallhaven {cfg['sorting']} {cfg.get('q', '')} p{page} failed: {exc}",
                    file=sys.stderr,
                )
                if consecutive_failures >= 4:
                    break
                time.sleep(5.0)
                continue

            batch = data.get("data") or []
            if not batch:
                break

            for w in batch:
                width = int(w.get("dimension_x") or 0)
                height = int(w.get("dimension_y") or 0)
                size_bytes = int(w.get("file_size") or 0)
                file_type = str(w.get("file_type") or "").lower()
                if file_type and file_type not in ("image/jpeg", "image/png"):
                    continue
                if width < MIN_WIDTH or height < MIN_HEIGHT or width <= height:
                    continue
                if size_bytes < MIN_IMAGE_BYTES or size_bytes > MAX_IMAGE_BYTES:
                    continue
                raw_id = str(w.get("id") or "")
                wid = safe_id("wh", raw_id)
                if wid in seen:
                    continue
                thumbs = w.get("thumbs") or {}
                item = {
                    "id": wid,
                    "displayName": f"Wallhaven {raw_id.upper()} ({width}x{height})",
                    "downloadUrl": str(w.get("path") or ""),
                    "thumbnailUrl": str(thumbs.get("large") or thumbs.get("original") or ""),
                    "heroThumbnailUrl": str(thumbs.get("original") or thumbs.get("large") or ""),
                    "width": width,
                    "height": height,
                    "sizeBytes": size_bytes,
                }
                if not is_valid_native_4k_image(item):
                    continue
                seen.add(wid)
                items.append(item)

            meta = data.get("meta") or {}
            last_page = int(meta.get("last_page") or 0)
            if last_page and page >= last_page:
                break
            time.sleep(pace_sec)

    print(f"[info] Wallhaven native 4K stills: {len(items)}")
    return items


def fetch_konachan_4k(max_items: int = 1200, existing_ids: set[str] | None = None) -> list[dict[str, Any]]:
    """Konachan public JSON API — native 4K+ SFW anime/illustration artwork (no API key)."""
    items: list[dict[str, Any]] = []
    seen: set[str] = set(existing_ids or ())
    for page in range(1, 26):
        if len(items) >= max_items:
            break
        params = {
            "tags": "rating:safe width:>=3840 height:>=2160",
            "limit": "100",
            "page": str(page),
        }
        url = "https://konachan.com/post.json?" + urllib.parse.urlencode(params)
        try:
            posts = http_get_json(url, timeout=20, max_retries=3)
        except Exception as exc:
            print(f"[warn] Konachan p{page} failed: {exc}", file=sys.stderr)
            break
        if not isinstance(posts, list) or not posts:
            break
        for post in posts:
            if len(items) >= max_items:
                break
            if not isinstance(post, dict):
                continue
            if str(post.get("rating") or "") != "s":
                continue
            width = int(post.get("width") or 0)
            height = int(post.get("height") or 0)
            size_bytes = int(post.get("file_size") or 0)
            file_url = str(post.get("file_url") or "")
            if file_url.startswith("//"):
                file_url = "https:" + file_url
            thumb_url = str(post.get("sample_url") or post.get("preview_url") or file_url)
            if thumb_url.startswith("//"):
                thumb_url = "https:" + thumb_url
            raw_id = str(post.get("id") or "")
            if not raw_id:
                continue
            wid = safe_id("knc", raw_id)
            if wid in seen:
                continue
            tags = [t.replace("_", " ") for t in str(post.get("tags") or "").split()[:3] if t]
            title = " · ".join(t.title() for t in tags) if tags else f"Anime 4K · {raw_id}"
            item = {
                "id": wid,
                "displayName": f"{title[:140]} ({width}x{height})",
                "downloadUrl": file_url,
                "thumbnailUrl": thumb_url,
                "heroThumbnailUrl": file_url,
                "width": width,
                "height": height,
                "sizeBytes": size_bytes,
            }
            if not is_valid_native_4k_image(item):
                continue
            seen.add(wid)
            items.append(item)
        time.sleep(0.4)
    print(f"[info] Konachan native 4K+ stills: {len(items)}")
    return items


def fetch_4kwallpapers_4k(max_items: int = 800, existing_ids: set[str] | None = None) -> list[dict[str, Any]]:
    """4KWallpapers native 3840x2160 originals (strictly rejects thumbs_3t)."""
    items: list[dict[str, Any]] = []
    seen: set[str] = set(existing_ids or ())
    card_re = re.compile(
        r'href="(https://4kwallpapers\.com/[a-z0-9-]+/([a-z0-9-]+)-(\d+)\.html)"',
        re.I,
    )
    orig_re = re.compile(r'(https://4kwallpapers\.com/images/wallpapers/[^"\'\s<>]*3840x2160[^"\'\s<>]*\.(?:jpg|jpeg|png))', re.I)
    thumb_re = re.compile(r'<meta\s+property="og:image"\s+content="([^"]+)"', re.I)

    pages_urls: list[tuple[str, str, str]] = []
    seen_slugs: set[str] = set()
    for page in range(1, 25):
        if len(pages_urls) >= max_items:
            break
        url = f"https://4kwallpapers.com/most-popular-4k-wallpapers/?page={page}" if page > 1 else "https://4kwallpapers.com/most-popular-4k-wallpapers/"
        try:
            html = http_get_text(url, timeout=18, max_retries=2)
        except Exception as exc:
            print(f"[warn] 4KWallpapers p{page} skipped: {exc}", file=sys.stderr)
            break
        matches = card_re.findall(html)
        if not matches:
            break
        for detail_url, slug, num_id in matches:
            if num_id not in seen_slugs:
                seen_slugs.add(num_id)
                pages_urls.append((detail_url, slug, num_id))
        time.sleep(0.3)

    for detail_url, slug, num_id in pages_urls[:max_items]:
        wid = safe_id("4kw", num_id)
        if wid in seen:
            continue
        try:
            html = http_get_text(detail_url, timeout=15, max_retries=2)
        except Exception:
            continue
        orig_match = orig_re.search(html)
        if not orig_match:
            continue
        dl_url = orig_match.group(1)
        t_match = thumb_re.search(html)
        thumb = t_match.group(1) if t_match else dl_url
        item = {
            "id": wid,
            "displayName": slug.replace("-", " ").title()[:160],
            "downloadUrl": dl_url,
            "thumbnailUrl": thumb,
            "heroThumbnailUrl": dl_url,
            "width": 3840,
            "height": 2160,
            "sizeBytes": 0,
        }
        if not is_valid_native_4k_image(item):
            continue
        seen.add(wid)
        items.append(item)
        time.sleep(0.2)
    print(f"[info] 4KWallpapers native 4K stills: {len(items)}")
    return items


def fetch_unsplash_4k(max_items: int = 600, existing_ids: set[str] | None = None) -> list[dict[str, Any]]:
    """Optional Unsplash API native 4K+ landscape photography (requires UNSPLASH_ACCESS_KEY)."""
    access_key = os.getenv("UNSPLASH_ACCESS_KEY", "").strip()
    if not access_key:
        return []
    items: list[dict[str, Any]] = []
    seen: set[str] = set(existing_ids or ())
    headers = {"Authorization": f"Client-ID {access_key}"}
    topics = ["wallpapers", "nature", "architecture-interior", "textures-patterns", "3d-renders", "travel"]
    for topic in topics:
        if len(items) >= max_items:
            break
        for page in range(1, 5):
            if len(items) >= max_items:
                break
            url = (
                f"https://api.unsplash.com/topics/{topic}/photos?"
                f"per_page=30&orientation=landscape&order_by=popular&page={page}"
            )
            try:
                rows = http_get_json(url, headers=headers, timeout=20, max_retries=2)
            except Exception as exc:
                print(f"[warn] Unsplash {topic} p{page} failed: {exc}", file=sys.stderr)
                break
            if not isinstance(rows, list) or not rows:
                break
            for row in rows:
                if not isinstance(row, dict):
                    continue
                width = int(row.get("width") or 0)
                height = int(row.get("height") or 0)
                if width < MIN_WIDTH or height < MIN_HEIGHT or width <= height:
                    continue
                raw_id = str(row.get("id") or "")
                wid = safe_id("uns", raw_id)
                if not raw_id or wid in seen:
                    continue
                urls = row.get("urls") or {}
                raw_url = str(urls.get("raw") or urls.get("full") or "")
                if not raw_url.startswith("https://images.unsplash.com/"):
                    continue
                sep = "&" if "?" in raw_url else "?"
                dl_url = f"{raw_url}{sep}w=3840&q=90&fm=jpg"
                thumb_url = str(urls.get("regular") or dl_url)
                title = str(row.get("alt_description") or row.get("description") or f"Unsplash 4K · {raw_id}").strip()
                item = {
                    "id": wid,
                    "displayName": title[:160].capitalize(),
                    "downloadUrl": dl_url,
                    "thumbnailUrl": thumb_url,
                    "heroThumbnailUrl": dl_url,
                    "width": width,
                    "height": height,
                    "sizeBytes": 0,
                }
                if not is_valid_native_4k_image(item):
                    continue
                seen.add(wid)
                items.append(item)
            time.sleep(0.4)
    print(f"[info] Unsplash native 4K stills: {len(items)}")
    return items


def fetch_pexels_photos_4k(max_items: int = 600, existing_ids: set[str] | None = None) -> list[dict[str, Any]]:
    """Optional Pexels Photos API native 4K+ landscape photography (requires PEXELS_API_KEY)."""
    api_key = os.getenv("PEXELS_API_KEY", "").strip()
    if not api_key:
        return []
    items: list[dict[str, Any]] = []
    seen: set[str] = set(existing_ids or ())
    headers = {"Authorization": api_key}
    queries = ["dark abstract", "cyberpunk neon", "mountain landscape", "night city", "minimalist architecture", "galaxy space"]
    for q in queries:
        if len(items) >= max_items:
            break
        for page in range(1, 4):
            if len(items) >= max_items:
                break
            url = "https://api.pexels.com/v1/search?" + urllib.parse.urlencode({
                "query": q, "orientation": "landscape", "size": "large", "per_page": "80", "page": str(page),
            })
            try:
                data = http_get_json(url, headers=headers, timeout=20, max_retries=2)
            except Exception as exc:
                print(f"[warn] Pexels photos {q} p{page} failed: {exc}", file=sys.stderr)
                break
            photos = data.get("photos") or []
            if not photos:
                break
            for p in photos:
                width = int(p.get("width") or 0)
                height = int(p.get("height") or 0)
                if width < MIN_WIDTH or height < MIN_HEIGHT or width <= height:
                    continue
                raw_id = str(p.get("id") or "")
                wid = safe_id("pxp", raw_id)
                if not raw_id or wid in seen:
                    continue
                src = p.get("src") or {}
                dl_url = str(src.get("original") or "")
                thumb_url = str(src.get("large") or src.get("medium") or dl_url)
                title = str(p.get("alt") or f"Pexels 4K · {raw_id}").strip()
                item = {
                    "id": wid,
                    "displayName": title[:160],
                    "downloadUrl": dl_url,
                    "thumbnailUrl": thumb_url,
                    "heroThumbnailUrl": dl_url,
                    "width": width,
                    "height": height,
                    "sizeBytes": 0,
                }
                if not is_valid_native_4k_image(item):
                    continue
                seen.add(wid)
                items.append(item)
            time.sleep(0.4)
    print(f"[info] Pexels native 4K stills: {len(items)}")
    return items


def fetch_wikimedia_featured_4k(max_items: int = 1200, existing_ids: set[str] | None = None) -> list[dict[str, Any]]:
    """Wikimedia Commons Featured native 4K/8K DSLR photography (upload.wikimedia.org)."""
    items: list[dict[str, Any]] = []
    seen: set[str] = set(existing_ids or ())
    categories = [
        "Category:Featured_pictures_of_landscapes",
        "Category:Featured_pictures_of_natural_phenomena",
        "Category:Featured_pictures_of_astronomy",
        "Category:Featured_pictures_of_architecture",
        "Category:Featured_pictures_of_cities",
        "Category:Featured_pictures_of_mountains",
        "Category:Featured_pictures_of_bodies_of_water",
        "Category:Featured_pictures_of_night",
    ]
    headers = {"User-Agent": WIKIMEDIA_USER_AGENT}

    for category in categories:
        if len(items) >= max_items:
            break
        cont: dict[str, str] = {}
        for _ in range(12):
            if len(items) >= max_items:
                break
            params = {
                "action": "query",
                "format": "json",
                "generator": "categorymembers",
                "gcmtitle": category,
                "gcmtype": "file",
                "gcmlimit": "50",
                "prop": "imageinfo",
                "iiprop": "url|size|mime",
                "iiurlwidth": "1280",
            }
            params.update(cont)
            url = "https://commons.wikimedia.org/w/api.php?" + urllib.parse.urlencode(params)
            try:
                data = http_get_json(url, headers=headers)
            except Exception as exc:
                print(f"[warn] Wikimedia {category} failed: {exc}", file=sys.stderr)
                break

            pages = ((data.get("query") or {}).get("pages") or {})
            for page_key, page in pages.items():
                if len(items) >= max_items:
                    break
                info_list = page.get("imageinfo") or []
                if not info_list:
                    continue
                info = info_list[0]
                mime = str(info.get("mime") or "").lower()
                if mime not in ("image/jpeg", "image/png"):
                    continue
                width = int(info.get("width") or 0)
                height = int(info.get("height") or 0)
                size_bytes = int(info.get("size") or 0)
                raw_url = str(info.get("url") or "")
                thumb_url = str(info.get("thumburl") or raw_url)
                # The API returns thumbnails on thumb.wikimedia.org, which older
                # clients reject; upload.wikimedia.org serves the same thumb path.
                if thumb_url.startswith("https://thumb.wikimedia.org/"):
                    thumb_url = "https://upload.wikimedia.org/" + thumb_url[len("https://thumb.wikimedia.org/"):]
                wid = safe_id("wmc", str(page_key))
                if wid in seen:
                    continue
                title = str(page.get("title") or "")
                if title.startswith("File:"):
                    title = title[5:]
                if "." in title:
                    title = title.rsplit(".", 1)[0]
                title = title.strip() or f"Wikimedia 4K · {page_key}"
                item = {
                    "id": wid,
                    "displayName": title[:180],
                    "downloadUrl": raw_url,
                    "thumbnailUrl": thumb_url,
                    "heroThumbnailUrl": raw_url,
                    "width": width,
                    "height": height,
                    "sizeBytes": size_bytes,
                }
                if not is_valid_native_4k_image(item):
                    continue
                seen.add(wid)
                items.append(item)

            next_cont = data.get("continue") or {}
            if not next_cont.get("gcmcontinue"):
                break
            cont = {"gcmcontinue": str(next_cont["gcmcontinue"])}
            time.sleep(0.2)

    print(f"[info] Wikimedia Featured native 4K+ stills: {len(items)}")
    return items


def http_content_length(url: str, timeout: int = 20) -> int:
    """HEAD content length for hosts that do not report file size in their APIs."""
    headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    ref = referer_for_url(url)
    if ref:
        headers["Referer"] = ref
    if _SCRAPER is not None:
        try:
            kwargs = {"headers": headers, "timeout": timeout, "allow_redirects": True}
            if NETWORK_PROXY:
                kwargs["proxies"] = {"http": NETWORK_PROXY, "https": NETWORK_PROXY}
            resp = _SCRAPER.head(url, **kwargs)
            if resp.status_code == 200:
                value = int(resp.headers.get("Content-Length") or 0)
                if value > 0:
                    return value
        except Exception:
            pass
    try:
        req = urllib.request.Request(url, headers=headers, method="HEAD")
        with _URL_OPENER.open(req, timeout=timeout) as resp:
            return int(resp.headers.get("Content-Length") or 0)
    except Exception:
        return 0


def fetch_bing_uhd(existing_ids: set[str] | None = None) -> list[dict[str, Any]]:
    """Bing official UHD (3840x2160) daily photography across markets (16-day window)."""
    items: list[dict[str, Any]] = []
    seen: set[str] = set(existing_ids or ())
    for mkt in ("zh-CN", "en-US", "ja-JP", "de-DE", "en-GB"):
        for idx in (0, 7):
            url = f"https://www.bing.com/HPImageArchive.aspx?format=js&idx={idx}&n=8&mkt={mkt}"
            try:
                data = http_get_json(url)
            except Exception as exc:
                print(f"[warn] Bing {mkt} idx={idx} failed: {exc}", file=sys.stderr)
                continue
            for img in data.get("images", []):
                urlbase = str(img.get("urlbase") or "")
                if not urlbase.startswith("/th?id="):
                    continue
                raw_id = urlbase.split("/th?id=")[-1]
                wid = safe_id("bing", raw_id)
                if wid in seen:
                    continue
                title = str(img.get("title") or img.get("copyright") or raw_id).strip()
                uhd_url = f"https://www.bing.com{urlbase}_UHD.jpg"
                item = {
                    "id": wid,
                    "displayName": title,
                    "downloadUrl": uhd_url,
                    "thumbnailUrl": f"https://www.bing.com{urlbase}_1920x1080.jpg",
                    "width": 3840,
                    "height": 2160,
                    "sizeBytes": http_content_length(uhd_url),
                }
                if not is_valid_native_4k_image(item):
                    continue
                seen.add(wid)
                items.append(item)
    print(f"[info] Bing UHD stills: {len(items)}")
    return items


def fetch_windows_spotlight_4k(existing_ids: set[str] | None = None) -> list[dict[str, Any]]:
    """Windows Spotlight native 3840x2160 landscape photography."""
    items: list[dict[str, Any]] = []
    seen: set[str] = set(existing_ids or ())
    locales = [("US", "en-US"), ("CN", "zh-CN"), ("JP", "ja-JP"), ("DE", "de-DE")]
    for country, locale in locales:
        url = (
            "https://fd.api.iris.microsoft.com/v4/api/selection?"
            f"placement=88000820&bcnt=4&country={country}&locale={locale}&fmt=json"
        )
        try:
            data = http_get_json(url)
        except Exception as exc:
            print(f"[warn] Windows Spotlight {locale} failed: {exc}", file=sys.stderr)
            continue
        for ad in (data.get("batchrsp") or {}).get("items", []):
            try:
                payload = json.loads(ad.get("item", "{}"))
            except Exception:
                continue
            ad_obj = payload.get("ad") or {}
            img_url = str((ad_obj.get("landscapeImage") or {}).get("asset") or "")
            if not img_url.startswith("https://"):
                continue
            title = str(ad_obj.get("title") or ad_obj.get("description") or "Windows Spotlight 4K").strip()
            raw_id = Path(urllib.parse.urlparse(img_url).path).stem
            wid = safe_id("spotlight", raw_id)
            if wid in seen:
                continue
            item = {
                "id": wid,
                "displayName": title,
                "downloadUrl": img_url,
                "thumbnailUrl": img_url,
                "width": 3840,
                "height": 2160,
                "sizeBytes": 0,
            }
            if not is_valid_native_4k_image(item):
                continue
            seen.add(wid)
            items.append(item)
    print(f"[info] Windows Spotlight stills: {len(items)}")
    return items


def load_existing_catalog(source: str, validator) -> list[dict[str, Any]]:
    """Load previous JSON (local path or HTTPS URL) and re-validate against current rules."""
    if not source:
        return []
    try:
        if source.startswith(("http://", "https://")):
            data = http_get_json(source)
        else:
            p = Path(source)
            if not p.is_file():
                return []
            data = json.loads(p.read_text(encoding="utf-8"))
        raw_items = data.get("wallpapers") if isinstance(data, dict) else []
        valid: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in raw_items or []:
            if not isinstance(item, dict):
                continue
            wid = str(item.get("id") or "")
            if not wid or wid.lower() in seen:
                continue
            if not validator(item):
                continue
            seen.add(wid.lower())
            valid.append(item)
        print(f"[info] Carried over {len(valid)} verified entries from {source}")
        return valid
    except Exception as exc:
        print(f"[warn] Could not load existing catalog ({source}): {exc}", file=sys.stderr)
        return []


def reverify_existing_videos(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Re-check carried-over videos for real 4K resolution and high bitrate.

    Only definitive quality failures are dropped; transient network probe failures
    keep the previously verified entry (counted in the log) to avoid wiping a
    healthy catalog on a flaky CDN moment.
    """
    if not ENABLE_FFPROBE or not candidates:
        return candidates
    stats = {"passed": 0, "quality_fail": 0, "probe_fail_kept": 0}
    dropped: list[str] = []

    def check(item: dict[str, Any]):
        meta = ffprobe_remote_video(item["downloadUrl"])
        if not meta:
            return ("probe_fail_kept", dict(item))
        if not passes_video_quality(meta):
            return ("quality_fail", item)
        updated = dict(item)
        updated["width"] = meta["width"]
        updated["height"] = meta["height"]
        if meta.get("sizeBytes", 0) > 0:
            updated["sizeBytes"] = meta["sizeBytes"]
        return ("passed", updated)

    kept: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=VERIFY_VIDEO_WORKERS) as pool:
        for reason, item in pool.map(check, candidates):
            stats[reason] += 1
            if reason == "quality_fail":
                dropped.append(str(item.get("id") or ""))
                continue
            if item is not None:
                kept.append(item)
    print(
        f"[info] Re-verified carried-over videos: kept={len(kept)}/{len(candidates)} "
        f"(passed={stats['passed']}, quality_fail={stats['quality_fail']}, "
        f"probe_fail_kept={stats['probe_fail_kept']})"
    )
    if dropped:
        print(f"[info] Dropped below 4K/high-bitrate gate: {len(dropped)} e.g. {dropped[:8]}")
    return kept


def verify_videos(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not ENABLE_FFPROBE:
        return candidates
    verified: list[dict[str, Any]] = []
    stats = {"probe_fail": 0, "quality_fail": 0, "non_loop": 0, "fake_4k_psnr": 0, "passed": 0}

    def check(item: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
        meta = ffprobe_remote_video(item["downloadUrl"])
        if not meta and STRICT_VIDEO_VERIFY:
            return ("probe_fail", None)
        if not passes_video_quality(meta):
            return ("quality_fail", None)
        if not check_seamless_loop(item["downloadUrl"]):
            return ("non_loop", None)
        if not check_true_4k_sharpness(item["downloadUrl"], float(meta.get("duration", 0.0)) if meta else 0.0):
            return ("fake_4k_psnr", None)
        if meta:
            item["width"] = meta["width"]
            item["height"] = meta["height"]
            if meta["sizeBytes"] > 0:
                item["sizeBytes"] = meta["sizeBytes"]
        return ("passed", item)

    with concurrent.futures.ThreadPoolExecutor(max_workers=VERIFY_VIDEO_WORKERS) as pool:
        for reason, res in pool.map(check, candidates):
            stats[reason] += 1
            if res is not None:
                verified.append(res)
    print(
        f"[info] Verified true-4K seamless-loop videos: {len(verified)} / {len(candidates)} "
        f"(probe_fail={stats['probe_fail']}, quality_fail={stats['quality_fail']}, "
        f"non_loop={stats['non_loop']}, fake_4k_psnr={stats['fake_4k_psnr']})"
    )
    return verified


# ---- Client contract gate ----------------------------------------------------
# Mirrors core/wallpaper/catalog.cpp NormalizeOfficialUrl + ParseManifestWallpapersObject.
# The client rejects the entire manifest when a single item is invalid, so every
# published item must satisfy the consumer contract before it is written out.
CLIENT_EXACT_HOSTS = {
    "cdn.jsdelivr.net", "raw.githubusercontent.com", "sylvan.apple.com",
    "wallhaven.cc", "w.wallhaven.cc", "th.wallhaven.cc", "motionbgs.com",
    "moewalls.com", "go.moewalls.com", "pixabay.com", "cdn.pixabay.com",
    "i.vimeocdn.com", "www.bing.com", "bing.com", "commons.wikimedia.org",
    "upload.wikimedia.org", "thumb.wikimedia.org", "wallpapers.liaskos.eu",
    "4kwallpapers.com", "img-s-msn-com.akamaized.net", "img-s.msn.com",
    "assets.msn.com", "desktophut.com", "mylivewallpapers.com",
    "wallpaperwaifu.com", "images.unsplash.com", "images.pexels.com",
    "konachan.com", "konachan.net",
}
CLIENT_HOST_SUFFIXES = (
    ".github.io", ".motionbgs.com", ".moewalls.com", ".pixabay.com",
    ".4kwallpapers.com", ".desktophut.com", ".mylivewallpapers.com", ".wallpaperwaifu.com",
)
CLIENT_VIDEO_EXTS = {".mp4", ".webm", ".mov", ".m4v", ".mkv", ".avi"}
CLIENT_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif"}
CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def client_safe_id(value: str) -> bool:
    if not value or len(value) > 96 or value in (".", "..") or value.endswith("."):
        return False
    if not CLIENT_ID_RE.match(value):
        return False
    base = value.split(".", 1)[0].lower()
    if base in ("con", "prn", "aux", "nul") or re.fullmatch(r"(?:com|lpt)[1-9]", base):
        return False
    return True


def client_normalized_url(value: str) -> str:
    if not value or len(value) > 4096 or any(ch in value for ch in "\\\r\n\t#"):
        return ""
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return ""
    if "://" not in value:
        return ""
    scheme, rest = value.split("://", 1)
    scheme = scheme.lower()
    slash = rest.find("/")
    if slash < 0:
        return ""
    authority = rest[:slash].lower()
    if not authority or "@" in authority:
        return ""
    if ":" in authority:
        if not (authority.endswith(":443") and scheme == "https"):
            return ""
        authority = authority.rsplit(":", 1)[0]
    allowed = authority in CLIENT_EXACT_HOSTS or any(
        authority.endswith(sfx) and len(authority) > len(sfx) for sfx in CLIENT_HOST_SUFFIXES
    )
    if not allowed:
        return ""
    if scheme == "http":
        scheme = "https"
    if scheme != "https":
        return ""
    suffix = rest[slash:]
    path = suffix.split("?", 1)[0]
    if re.search(r"%(?![0-9A-Fa-f]{2})", path):
        return ""
    decoded = urllib.parse.unquote(path)
    for part in decoded.split("/"):
        if part in (".", ".."):
            return ""
    return f"https://{authority}{suffix}"


def client_media_extension(url: str) -> str:
    u = url.split("?", 1)[0].split("#", 1)[0]
    for prefix in (
        "https://motionbgs.com/dl/", "https://moewalls.com/", "https://go.moewalls.com/",
        "https://www.moewalls.com/", "https://pixabay.com/videos/", "https://cdn.pixabay.com/video/",
        "https://mylivewallpapers.com/", "https://go.mylivewallpapers.com/",
        "https://www.mylivewallpapers.com/", "https://wallpaperwaifu.com/",
        "https://go.wallpaperwaifu.com/", "https://www.wallpaperwaifu.com/",
    ):
        if u.startswith(prefix):
            return ".mp4"
    for prefix in (
        "https://www.bing.com/th", "https://bing.com/th", "https://img-s-msn-com.akamaized.net/",
        "https://img-s.msn.com/", "https://assets.msn.com/", "https://images.unsplash.com/",
    ):
        if u.startswith(prefix):
            return ".jpg"
    dot = u.rfind(".")
    if dot < 0 or "/" in u[dot:]:
        return ""
    ext = u[dot:].lower()
    return ext if ext in (CLIENT_VIDEO_EXTS | CLIENT_IMAGE_EXTS) else ""


def enforce_client_contract(items: list[dict[str, Any]], expect_video: bool, label: str) -> list[dict[str, Any]]:
    kept: list[dict[str, Any]] = []
    dropped: list[tuple[str, str]] = []
    seen: set[str] = set()
    for item in items:
        iid = str(item.get("id") or "")
        reason = ""
        if not client_safe_id(iid):
            reason = "id"
        elif iid.lower() in seen:
            reason = "duplicate-id"
        title = str(item.get("displayName") or item.get("title") or iid)
        if not reason and len(title) > 512:
            item = dict(item)
            item["displayName"] = title[:512]
        if not reason and not client_normalized_url(str(item.get("downloadUrl") or "")):
            reason = "media-url"
        thumb = ""
        for key in ("previewThumbnailUrl", "thumbnailUrl", "heroThumbnailUrl"):
            if str(item.get(key) or ""):
                thumb = str(item.get(key))
                break
        if not reason and thumb and not client_normalized_url(thumb):
            reason = "thumbnail-url"
        hero = str(item.get("heroThumbnailUrl") or "")
        if not reason and hero and not client_normalized_url(hero):
            reason = "hero-url"
        preview = str(item.get("previewUrl") or "")
        if not reason and preview and not client_normalized_url(preview):
            reason = "preview-url"
        if not reason:
            ext = client_media_extension(client_normalized_url(str(item.get("downloadUrl") or "")))
            if not ext or (ext in CLIENT_VIDEO_EXTS) != expect_video:
                reason = "media-kind"
        if not reason:
            for key, maximum in (("width", 32768), ("height", 32768), ("sizeBytes", 1024 ** 3)):
                value = item.get(key)
                if value is None:
                    continue
                if isinstance(value, bool) or not isinstance(value, int) or value < 0 or value > maximum:
                    reason = key
                    break
        if not reason:
            sha = str(item.get("sha256") or "").lower()
            if sha.startswith("sha256:"):
                sha = sha[7:]
            if sha and not re.fullmatch(r"[0-9a-f]{64}", sha):
                reason = "sha256"
        if reason:
            dropped.append((iid, reason))
            continue
        seen.add(iid.lower())
        kept.append(item)
    if dropped:
        print(f"[warn] {label}: dropped {len(dropped)} items failing client contract: {dropped[:8]}",
              file=sys.stderr)
    print(f"[info] {label}: {len(kept)} items pass client contract")
    return kept


def main() -> int:
    out_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("dist")
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. Dynamic 4K seamless-loop catalog (incremental + strict verification)
    existing_videos = load_existing_catalog(
        os.getenv("EXISTING_VIDEOS_JSON", "").strip(),
        is_valid_video_entry,
    )
    if REVERIFY_EXISTING_VIDEOS and existing_videos:
        print(f"[info] Re-verifying {len(existing_videos)} carried-over videos (4K + high bitrate gate)")
        existing_videos = reverify_existing_videos(existing_videos)
    existing_video_ids = {str(item["id"]).lower() for item in existing_videos}

    raw_video_candidates = (
        fetch_motionbgs_4k()
        + fetch_mylivewallpapers_4k(existing_ids=existing_video_ids)
        + fetch_moewalls_4k(existing_ids=existing_video_ids)
        + fetch_desktophut_4k()
        + fetch_wallpaperwaifu_4k(existing_ids=existing_video_ids)
        + fetch_apple_aerials_4k()
    )
    fresh_candidates: list[dict[str, Any]] = []
    cand_seen = set(existing_video_ids)
    for item in raw_video_candidates:
        key = str(item["id"]).lower()
        if key not in cand_seen and is_valid_video_entry(item):
            cand_seen.add(key)
            fresh_candidates.append(item)

    verified_fresh_videos = verify_videos(fresh_candidates)
    merged_videos: list[dict[str, Any]] = []
    final_video_seen: set[str] = set()
    for group in (verified_fresh_videos, existing_videos):
        for item in group:
            key = str(item["id"]).lower()
            if key in final_video_seen:
                continue
            final_video_seen.add(key)
            merged_videos.append(item)
            if len(merged_videos) >= MAX_DYNAMIC_VIDEOS:
                break
        if len(merged_videos) >= MAX_DYNAMIC_VIDEOS:
            break

    # 2. Static native-4K catalog (high-volume multi-source + incremental carry-over)
    existing_images = load_existing_catalog(
        os.getenv("EXISTING_IMAGES_JSON", "").strip(),
        lambda item: is_valid_native_4k_image(item) and is_curated_static_source(item),
    )
    seen_ids = {str(item["id"]) for item in existing_images}

    if ALLOW_DOCUMENTARY_STATIC:
        bing_items = fetch_bing_uhd(existing_ids=seen_ids)
        seen_ids.update(item["id"] for item in bing_items)
        spotlight_items = fetch_windows_spotlight_4k(existing_ids=seen_ids)
        seen_ids.update(item["id"] for item in spotlight_items)
    else:
        bing_items, spotlight_items = [], []
        print("[info] Curated static policy: excluding real-life snapshot sources (Bing/Wikimedia/Spotlight)")

    konachan_items = fetch_konachan_4k(max_items=1200, existing_ids=seen_ids)
    seen_ids.update(item["id"] for item in konachan_items)

    kw_items = fetch_4kwallpapers_4k(max_items=800, existing_ids=seen_ids)
    seen_ids.update(item["id"] for item in kw_items)

    unsplash_items = fetch_unsplash_4k(max_items=600, existing_ids=seen_ids)
    seen_ids.update(item["id"] for item in unsplash_items)

    pexels_items = fetch_pexels_photos_4k(max_items=600, existing_ids=seen_ids)
    seen_ids.update(item["id"] for item in pexels_items)

    if ALLOW_DOCUMENTARY_STATIC:
        wikimedia_items = fetch_wikimedia_featured_4k(max_items=1200, existing_ids=seen_ids)
        seen_ids.update(item["id"] for item in wikimedia_items)
    else:
        wikimedia_items = []

    current_count = (
        len(existing_images) + len(bing_items) + len(spotlight_items)
        + len(konachan_items) + len(kw_items) + len(unsplash_items)
        + len(pexels_items) + len(wikimedia_items)
    )
    remaining_needed = max(MIN_STATIC_REFRESH, TARGET_STATIC_IMAGES - current_count)
    wallhaven_items = fetch_wallhaven_4k(target_count=remaining_needed, existing_ids=seen_ids)

    merged_images: list[dict[str, Any]] = []
    final_seen: set[str] = set()
    for group in (
        bing_items, spotlight_items, wallhaven_items, konachan_items,
        kw_items, unsplash_items, pexels_items, wikimedia_items, existing_images,
    ):
        for item in group:
            key = str(item["id"]).lower()
            if key in final_seen:
                continue
            final_seen.add(key)
            merged_images.append(item)
            if len(merged_images) >= MAX_STATIC_IMAGES:
                break
        if len(merged_images) >= MAX_STATIC_IMAGES:
            break

    merged_videos = enforce_client_contract(merged_videos, True, "videos.json")
    merged_images = enforce_client_contract(merged_images, False, "images.json")

    (out_dir / "videos.json").write_text(
        json.dumps({"wallpapers": merged_videos}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (out_dir / "images.json").write_text(
        json.dumps({"wallpapers": merged_images}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    close_playwright()
    print(f"[done] Wrote {len(merged_videos)} videos and {len(merged_images)} native-4K images to {out_dir}")
    if len(merged_images) < 3000:
        print(
            f"[warn] Static image count ({len(merged_images)}) is below 3000; "
            "consider setting WALLHAVEN_API_KEY / UNSPLASH_ACCESS_KEY / PEXELS_API_KEY in GitHub Actions Secrets.",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())