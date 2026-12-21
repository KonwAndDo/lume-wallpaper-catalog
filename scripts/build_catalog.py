#!/usr/bin/env python3
"""
Lume Wallpaper Catalog Builder (Plan A - Offline Static JSON Index)

Aggregates 4K+ live (video) and static (image) wallpapers from reliable,
high-bitrate public sources and GitHub repositories, validates schemas,
extracts WebP thumbnails for Apple Aerials (HEVC .mov), and writes:
  - dist/videos.json
  - dist/images.json
  - dist/manifest.json
  - dist/thumbs/*.webp
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import io
import json
import logging
import os
import re
import subprocess
import sys
import tarfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import quote, urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("lume-catalog")

USER_AGENT = (
    "LumeCatalogBuilder/1.0 (+https://github.com/lume-desktop/lume-wallpaper-catalog)"
)
SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_-]+")


@dataclass
class WallpaperItem:
    id: str
    title: str
    downloadUrl: str
    thumbnailUrl: str
    heroThumbnailUrl: str
    previewUrl: str = ""
    width: int = 3840
    height: int = 2160
    sizeBytes: int = 0
    sha256: str = ""
    source: str = ""

    def to_manifest_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "downloadUrl": self.downloadUrl,
            "thumbnailUrl": self.thumbnailUrl,
            "heroThumbnailUrl": self.heroThumbnailUrl,
            "previewUrl": self.previewUrl,
            "width": int(self.width),
            "height": int(self.height),
            "sizeBytes": int(self.sizeBytes),
            "sha256": self.sha256,
        }


def make_session() -> requests.Session:
    session = requests.Session()
    retries = Retry(
        total=3,
        backoff_factor=0.8,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET", "HEAD"],
    )
    adapter = HTTPAdapter(max_retries=retries, pool_connections=16, pool_maxsize=16)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update({"User-Agent": USER_AGENT})
    return session


def sanitize_id(prefix: str, raw: str) -> str:
    cleaned = SAFE_ID_RE.sub("-", raw.strip()).strip("-_")
    if not cleaned:
        cleaned = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]
    full = f"{prefix}-{cleaned}"
    if len(full) > 96:
        digest = hashlib.sha1(full.encode("utf-8")).hexdigest()[:10]
        full = f"{full[:85]}-{digest}"
    return full


def clean_title(text: str, fallback: str) -> str:
    text = re.sub(r"\s+", " ", (text or "").strip())
    if not text:
        text = fallback
    return text[:512]


def normalize_https(url: str) -> str:
    url = (url or "").strip()
    if url.startswith("http://"):
        url = "https://" + url[len("http://") :]
    return url


def is_valid_https_url(url: str) -> bool:
    if not url:
        return False
    parsed = urlparse(url)
    return parsed.scheme == "https" and bool(parsed.netloc)


# ---------------------------------------------------------------------------
# 1. Apple Aerials (tvOS 11/12/13/15/16/26 + macOS 14/15 4K 120/240fps)
# ---------------------------------------------------------------------------

APPLE_AERIAL_JSON_FEEDS = [
    ("tvos11", "https://sylvan.apple.com/Aerials/2x/entries.json"),
]

APPLE_AERIAL_TAR_FEEDS = [
    ("tvos12", "https://sylvan.apple.com/Aerials/resources.tar"),
    ("tvos13", "https://sylvan.apple.com/Aerials/resources-13.tar"),
    ("tvos15", "https://sylvan.apple.com/Aerials/resources-15.tar"),
    ("tvos16", "https://sylvan.apple.com/Aerials/resources-16.tar"),
    (
        "macos14",
        "https://sylvan.apple.com/itunes-assets/Aerials126/v4/82/2e/34/"
        "822e344c-f5d2-878c-3d56-508d5b09ed61/resources-14-0.tar",
    ),
    (
        "macos15",
        "https://sylvan.apple.com/itunes-assets/Aerials126/v4/82/2e/34/"
        "822e344c-f5d2-878c-3d56-508d5b09ed61/resources-15-0-2.tar",
    ),
    (
        "tvos26",
        "https://sylvan.apple.com/itunes-assets/Aerials126/v4/c0/45/d9/"
        "c045d9d0-9606-1535-62fe-189edb4f79eb/resources-atv-23J-2.tar",
    ),
]

APPLE_URL_PRIORITY = [
    "url-4K-SDR-240FPS",
    "url-4K-SDR-120FPS",
    "url-4K-SDR",
    "url-4K-HDR-240FPS",
    "url-4K-HDR",
    "url-4K-Dolby",
]


def _pick_apple_4k_url(asset: dict[str, Any]) -> str:
    for key in APPLE_URL_PRIORITY:
        val = asset.get(key)
        if isinstance(val, str) and val.strip():
            return normalize_https(val)
    url = asset.get("url")
    if isinstance(url, str) and "4K" in url:
        return normalize_https(url)
    return ""


def _extract_entries_from_tar(raw_bytes: bytes) -> list[dict[str, Any]]:
    assets: list[dict[str, Any]] = []
    with tarfile.open(fileobj=io.BytesIO(raw_bytes), mode="r:*") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            name = member.name.lower()
            if name.endswith("entries.json"):
                f = tf.extractfile(member)
                if not f:
                    continue
                data = json.loads(f.read().decode("utf-8", errors="replace"))
                if isinstance(data, dict) and isinstance(data.get("assets"), list):
                    assets.extend(data["assets"])
                elif isinstance(data, list):
                    for group in data:
                        if isinstance(group, dict) and isinstance(group.get("assets"), list):
                            assets.extend(group["assets"])
    return assets


def _extract_video_thumb(
    video_url: str, thumb_path: Path, timeout_s: int = 35
) -> bool:
    if thumb_path.exists() and thumb_path.stat().st_size > 1024:
        return True
    thumb_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg",
        "-y",
        "-loglevel",
        "error",
        "-ss",
        "00:00:03",
        "-i",
        video_url,
        "-frames:v",
        "1",
        "-vf",
        "scale=960:-2:flags=lanczos",
        "-c:v",
        "libwebp",
        "-quality",
        "82",
        str(thumb_path),
    ]
    try:
        subprocess.run(cmd, check=True, timeout=timeout_s)
        return thumb_path.exists() and thumb_path.stat().st_size > 1024
    except Exception:
        return False


def fetch_apple_aerials(
    session: requests.Session,
    thumbs_dir: Path,
    public_base_url: str,
    generate_thumbs: bool,
    max_thumb_workers: int = 6,
) -> list[WallpaperItem]:
    raw_assets: list[dict[str, Any]] = []

    for tag, url in APPLE_AERIAL_JSON_FEEDS:
        try:
            resp = session.get(url, timeout=30)
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, list):
                for group in data:
                    if isinstance(group, dict) and isinstance(group.get("assets"), list):
                        raw_assets.extend(group["assets"])
            elif isinstance(data, dict) and isinstance(data.get("assets"), list):
                raw_assets.extend(data["assets"])
            log.info("Apple Aerials [%s]: loaded feed", tag)
        except Exception as exc:
            log.warning("Apple Aerials [%s] failed: %s", tag, exc)

    for tag, url in APPLE_AERIAL_TAR_FEEDS:
        try:
            resp = session.get(url, timeout=60)
            resp.raise_for_status()
            extracted = _extract_entries_from_tar(resp.content)
            raw_assets.extend(extracted)
            log.info("Apple Aerials [%s]: extracted %d raw assets", tag, len(extracted))
        except Exception as exc:
            log.warning("Apple Aerials [%s] failed: %s", tag, exc)

    # Deduplicate by downloadUrl / asset id
    by_url: dict[str, WallpaperItem] = {}
    for asset in raw_assets:
        if not isinstance(asset, dict):
            continue
        media_url = _pick_apple_4k_url(asset)
        if not is_valid_https_url(media_url):
            continue
        if media_url in by_url:
            continue
        asset_id = str(asset.get("id") or hashlib.sha1(media_url.encode()).hexdigest()[:12])
        item_id = sanitize_id("apple", asset_id)
        title = clean_title(
            asset.get("accessibilityLabel")
            or asset.get("localizedNameKey")
            or asset.get("title")
            or "",
            f"Apple Aerial {asset_id[:8]}",
        )
        by_url[media_url] = WallpaperItem(
            id=item_id,
            title=title,
            downloadUrl=media_url,
            thumbnailUrl="",
            heroThumbnailUrl="",
            previewUrl="",
            width=3840,
            height=2160,
            sizeBytes=0,
            source="apple-aerials",
        )

    items = list(by_url.values())
    if generate_thumbs and items:
        log.info("Extracting WebP thumbnails for %d Apple Aerials...", len(items))
        base = public_base_url.rstrip("/")

        def _worker(item: WallpaperItem) -> tuple[str, bool]:
            out = thumbs_dir / f"{item.id}.webp"
            ok = _extract_video_thumb(item.downloadUrl, out)
            return item.id, ok

        ok_ids: set[str] = set()
        with ThreadPoolExecutor(max_workers=max_thumb_workers) as pool:
            futures = [pool.submit(_worker, it) for it in items]
            for fut in as_completed(futures):
                item_id, ok = fut.result()
                if ok:
                    ok_ids.add(item_id)

        for item in items:
            if item.id in ok_ids:
                thumb_url = f"{base}/thumbs/{item.id}.webp"
                item.thumbnailUrl = thumb_url
                item.heroThumbnailUrl = thumb_url

        log.info("Apple Aerials thumbnails ready: %d / %d", len(ok_ids), len(items))

    return items


# ---------------------------------------------------------------------------
# 2. Pexels 4K Video API (High-bitrate native 3840x2160 MP4)
# ---------------------------------------------------------------------------

PEXELS_QUERIES = [
    "nature 4k",
    "ocean waves 4k",
    "cyberpunk neon city",
    "space galaxy nebula",
    "aurora borealis night",
    "mountain landscape aerial",
    "rain night city",
    "abstract fluid 4k",
    "forest sunlight",
    "sunset clouds timelapse",
    "tokyo night",
    "underwater coral",
    "snow winter mountains",
    "waterfall nature",
]


def fetch_pexels_videos(
    session: requests.Session, api_key: str, pages_per_query: int = 3
) -> list[WallpaperItem]:
    if not api_key:
        log.info("Pexels: PEXELS_API_KEY not set, skipping.")
        return []

    headers = {"Authorization": api_key}
    items: list[WallpaperItem] = []
    seen_ids: set[int] = set()

    for query in PEXELS_QUERIES:
        for page in range(1, pages_per_query + 1):
            try:
                resp = session.get(
                    "https://api.pexels.com/videos/search",
                    headers=headers,
                    params={
                        "query": query,
                        "orientation": "landscape",
                        "size": "large",
                        "per_page": 80,
                        "page": page,
                    },
                    timeout=25,
                )
                if resp.status_code == 429:
                    log.warning("Pexels rate limited; stopping early.")
                    return items
                resp.raise_for_status()
                payload = resp.json()
            except Exception as exc:
                log.warning("Pexels query '%s' p%d failed: %s", query, page, exc)
                break

            videos = payload.get("videos") or []
            if not videos:
                break

            for v in videos:
                vid = v.get("id")
                if not isinstance(vid, int) or vid in seen_ids:
                    continue
                files = v.get("video_files") or []
                best = None
                best_area = 0
                for vf in files:
                    w = int(vf.get("width") or 0)
                    h = int(vf.get("height") or 0)
                    link = normalize_https(vf.get("link") or "")
                    if w < 3840 or h < 2160 or w < h:
                        continue
                    if not is_valid_https_url(link):
                        continue
                    if vf.get("file_type") not in ("video/mp4", None, ""):
                        continue
                    area = w * h
                    if area > best_area:
                        best_area = area
                        best = vf
                if not best:
                    continue

                seen_ids.add(vid)
                thumb = normalize_https(v.get("image") or "")
                user_name = (v.get("user") or {}).get("name") or ""
                title_raw = f"{query.title()} #{vid}" + (f" by {user_name}" if user_name else "")
                items.append(
                    WallpaperItem(
                        id=sanitize_id("pexels", str(vid)),
                        title=clean_title(title_raw, f"Pexels 4K {vid}"),
                        downloadUrl=normalize_https(best["link"]),
                        thumbnailUrl=thumb,
                        heroThumbnailUrl=thumb,
                        previewUrl="",
                        width=int(best.get("width") or 3840),
                        height=int(best.get("height") or 2160),
                        sizeBytes=int(best.get("size") or 0),
                        source="pexels-4k",
                    )
                )

            time.sleep(0.25)

    log.info("Pexels 4K: collected %d items", len(items))
    return items


# ---------------------------------------------------------------------------
# 3. Pixabay 4K Video API (4K UHD landscape videos)
# ---------------------------------------------------------------------------

PIXABAY_QUERIES = [
    "landscape",
    "nature",
    "space",
    "abstract",
    "city night",
    "ocean",
    "mountain",
    "aurora",
    "forest",
    "sunset",
    "cyberpunk",
    "waterfall",
]


def fetch_pixabay_videos(
    session: requests.Session, api_key: str, pages_per_query: int = 2
) -> list[WallpaperItem]:
    if not api_key:
        log.info("Pixabay: PIXABAY_API_KEY not set, skipping.")
        return []

    items: list[WallpaperItem] = []
    seen_ids: set[int] = set()

    for query in PIXABAY_QUERIES:
        for page in range(1, pages_per_query + 1):
            try:
                resp = session.get(
                    "https://pixabay.com/api/videos/",
                    params={
                        "key": api_key,
                        "q": query,
                        "safesearch": "true",
                        "min_width": 3840,
                        "min_height": 2160,
                        "per_page": 200,
                        "page": page,
                    },
                    timeout=25,
                )
                if resp.status_code == 429:
                    log.warning("Pixabay rate limited; stopping early.")
                    return items
                resp.raise_for_status()
                payload = resp.json()
            except Exception as exc:
                log.warning("Pixabay query '%s' p%d failed: %s", query, page, exc)
                break

            hits = payload.get("hits") or []
            if not hits:
                break

            for hit in hits:
                vid = hit.get("id")
                if not isinstance(vid, int) or vid in seen_ids:
                    continue
                large = (hit.get("videos") or {}).get("large") or {}
                url = normalize_https(large.get("url") or "")
                w = int(large.get("width") or 0)
                h = int(large.get("height") or 0)
                size_bytes = int(large.get("size") or 0)
                if not is_valid_https_url(url) or w < 3840 or h < 2160 or w < h:
                    continue
                thumb = normalize_https(large.get("thumbnail") or "")
                seen_ids.add(vid)
                tags = str(hit.get("tags") or "").strip()
                items.append(
                    WallpaperItem(
                        id=sanitize_id("pixabay", str(vid)),
                        title=clean_title(tags, f"Pixabay 4K {vid}"),
                        downloadUrl=url,
                        thumbnailUrl=thumb,
                        heroThumbnailUrl=thumb,
                        previewUrl="",
                        width=w,
                        height=h,
                        sizeBytes=size_bytes,
                        source="pixabay-4k",
                    )
                )

            time.sleep(0.35)

    log.info("Pixabay 4K: collected %d items", len(items))
    return items


# ---------------------------------------------------------------------------
# 4. MotionBGs 4K (Uncapped polite pagination, offline)
# ---------------------------------------------------------------------------

MOTIONBGS_MEDIA_RE = re.compile(
    r'/media/(\d+)/([^"\'\s<>]+?\.3840x2160\.(?:jpg|jpeg|png|webp))',
    re.IGNORECASE,
)


def fetch_motionbgs_4k(
    session: requests.Session, max_pages: int = 80
) -> list[WallpaperItem]:
    items: list[WallpaperItem] = []
    seen_ids: set[str] = set()

    for page in range(1, max_pages + 1):
        url = "https://motionbgs.com/4k/" if page == 1 else f"https://motionbgs.com/4k/{page}/"
        try:
            resp = session.get(url, timeout=25)
            if resp.status_code == 404:
                break
            resp.raise_for_status()
            html = resp.text
        except Exception as exc:
            log.warning("MotionBGs page %d failed: %s", page, exc)
            break

        matches = MOTIONBGS_MEDIA_RE.findall(html)
        if not matches:
            break

        added_on_page = 0
        for mid, filename in matches:
            if mid in seen_ids:
                continue
            seen_ids.add(mid)
            added_on_page += 1

            slug = filename.split(".3840x2160.")[0]
            title = clean_title(slug.replace("-", " ").replace("_", " ").title(), f"MotionBGs 4K #{mid}")
            items.append(
                WallpaperItem(
                    id=sanitize_id("mbg", mid),
                    title=title,
                    downloadUrl=f"https://motionbgs.com/dl/4k/{mid}/",
                    thumbnailUrl=f"https://motionbgs.com/i/c/546x308/media/{mid}/{filename}",
                    heroThumbnailUrl=f"https://motionbgs.com/media/{mid}/{filename}",
                    previewUrl="",
                    width=3840,
                    height=2160,
                    sizeBytes=0,
                    source="motionbgs-4k",
                )
            )

        if added_on_page == 0:
            break
        time.sleep(0.45)

    log.info("MotionBGs 4K: collected %d items", len(items))
    return items


# ---------------------------------------------------------------------------
# 5. GitHub Community 4K Live Wallpaper Repos
# ---------------------------------------------------------------------------

GITHUB_VIDEO_REPOS = [
    ("adiambassador/wallpapers", "main"),
]

VIDEO_EXTS = (".mp4", ".webm", ".mov")


def fetch_github_video_repos(
    session: requests.Session, github_token: str = ""
) -> list[WallpaperItem]:
    headers = {"Accept": "application/vnd.github+json"}
    if github_token:
        headers["Authorization"] = f"Bearer {github_token}"

    items: list[WallpaperItem] = []
    for repo, branch in GITHUB_VIDEO_REPOS:
        api_url = f"https://api.github.com/repos/{repo}/git/trees/{branch}?recursive=1"
        try:
            resp = session.get(api_url, headers=headers, timeout=30)
            resp.raise_for_status()
            tree = resp.json().get("tree") or []
        except Exception as exc:
            log.warning("GitHub repo %s failed: %s", repo, exc)
            continue

        count = 0
        for entry in tree:
            if entry.get("type") != "blob":
                continue
            path = str(entry.get("path") or "")
            lower = path.lower()
            if not lower.endswith(VIDEO_EXTS):
                continue
            size_bytes = int(entry.get("size") or 0)
            # Filter out tiny test clips (< 2 MB)
            if size_bytes and size_bytes < 2 * 1024 * 1024:
                continue

            encoded_path = "/".join(quote(part) for part in path.split("/"))
            # Use raw.githubusercontent.com for large files (jsDelivr has 20MB cap)
            raw_url = f"https://raw.githubusercontent.com/{repo}/{branch}/{encoded_path}"
            stem = Path(path).stem.replace("-", " ").replace("_", " ")
            repo_slug = repo.split("/")[-1]
            items.append(
                WallpaperItem(
                    id=sanitize_id(f"gh-{repo_slug}", path),
                    title=clean_title(stem.title(), f"GitHub 4K {stem}"),
                    downloadUrl=raw_url,
                    thumbnailUrl="",
                    heroThumbnailUrl="",
                    previewUrl="",
                    width=3840,
                    height=2160,
                    sizeBytes=size_bytes,
                    source=f"github:{repo}",
                )
            )
            count += 1

        log.info("GitHub repo %s: collected %d video items", repo, count)

    return items


# ---------------------------------------------------------------------------
# 6. Static 4K/5K/8K Wallpaper Sources
# ---------------------------------------------------------------------------

WALLHAVEN_QUERIES = [
    {"sorting": "toplist", "topRange": "1M"},
    {"sorting": "toplist", "topRange": "6M"},
    {"sorting": "toplist", "topRange": "1y"},
    {"sorting": "favorites"},
    {"sorting": "views"},
    {"q": "nature landscape", "sorting": "favorites"},
    {"q": "cyberpunk neon", "sorting": "favorites"},
    {"q": "space nebula", "sorting": "favorites"},
    {"q": "minimalist dark", "sorting": "favorites"},
    {"q": "architecture", "sorting": "favorites"},
]


def fetch_wallhaven_static(
    session: requests.Session, pages_per_query: int = 2
) -> list[WallpaperItem]:
    items: list[WallpaperItem] = []
    seen_ids: set[str] = set()

    for q_params in WALLHAVEN_QUERIES:
        for page in range(1, pages_per_query + 1):
            params = {
                "categories": "100",
                "purity": "100",
                "atleast": "3840x2160",
                "ratios": "16x9,16x10,21x9",
                "page": page,
                **q_params,
            }
            try:
                resp = session.get(
                    "https://wallhaven.cc/api/v1/search", params=params, timeout=25
                )
                if resp.status_code == 429:
                    log.warning("Wallhaven rate limited; stopping early.")
                    return items
                resp.raise_for_status()
                data = resp.json().get("data") or []
            except Exception as exc:
                log.warning("Wallhaven query failed: %s", exc)
                break

            if not data:
                break

            for entry in data:
                wid = str(entry.get("id") or "")
                if not wid or wid in seen_ids:
                    continue
                path_url = normalize_https(entry.get("path") or "")
                thumbs = entry.get("thumbs") or {}
                thumb = normalize_https(thumbs.get("large") or thumbs.get("original") or path_url)
                if not is_valid_https_url(path_url):
                    continue
                seen_ids.add(wid)
                items.append(
                    WallpaperItem(
                        id=sanitize_id("wh", wid),
                        title=clean_title(f"Wallhaven {wid}", f"Wallhaven {wid}"),
                        downloadUrl=path_url,
                        thumbnailUrl=thumb,
                        heroThumbnailUrl=path_url,
                        width=int(entry.get("dimension_x") or 3840),
                        height=int(entry.get("dimension_y") or 2160),
                        sizeBytes=int(entry.get("file_size") or 0),
                        source="wallhaven",
                    )
                )

            time.sleep(1.45)

    log.info("Wallhaven 4K+: collected %d items", len(items))
    return items


def fetch_bing_uhd_static(session: requests.Session) -> list[WallpaperItem]:
    items: list[WallpaperItem] = []
    seen: set[str] = set()
    for mkt in ("en-US", "zh-CN", "ja-JP"):
        try:
            resp = session.get(
                "https://www.bing.com/HPImageArchive.aspx",
                params={"format": "js", "idx": 0, "n": 8, "uhd": 1, "mkt": mkt},
                timeout=20,
            )
            resp.raise_for_status()
            images = resp.json().get("images") or []
        except Exception as exc:
            log.warning("Bing UHD [%s] failed: %s", mkt, exc)
            continue

        for img in images:
            urlbase = str(img.get("urlbase") or "")
            if not urlbase or urlbase in seen:
                continue
            seen.add(urlbase)
            uhd_url = f"https://www.bing.com{urlbase}_UHD.jpg"
            thumb_url = f"https://www.bing.com{urlbase}_1920x1080.jpg"
            hsh = str(img.get("hsh") or hashlib.sha1(urlbase.encode()).hexdigest()[:12])
            title = clean_title(img.get("title") or img.get("copyright") or "", "Bing UHD")
            items.append(
                WallpaperItem(
                    id=sanitize_id("bing", hsh),
                    title=title,
                    downloadUrl=uhd_url,
                    thumbnailUrl=thumb_url,
                    heroThumbnailUrl=uhd_url,
                    width=3840,
                    height=2160,
                    sizeBytes=0,
                    source="bing-uhd",
                )
            )

    log.info("Bing UHD: collected %d items", len(items))
    return items


def fetch_awesome_wallpapers_static(session: requests.Session) -> list[WallpaperItem]:
    """GitHub community 4K/5K/8K repo: AlexandrosLiaskos/Awesome_Wallpapers."""
    items: list[WallpaperItem] = []
    try:
        resp = session.get("https://wallpapers.liaskos.eu/api/wallpapers.json", timeout=25)
        resp.raise_for_status()
        payload = resp.json()
    except Exception as exc:
        log.warning("Awesome_Wallpapers API failed: %s", exc)
        return items

    entries = payload if isinstance(payload, list) else payload.get("wallpapers") or []
    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        url = normalize_https(
            entry.get("url") or entry.get("downloadUrl") or entry.get("raw_url") or ""
        )
        if not is_valid_https_url(url):
            continue
        w = int(entry.get("width") or 3840)
        h = int(entry.get("height") or 2160)
        if w < 2560 or h < 1440 or w < h:
            continue
        thumb = normalize_https(entry.get("thumbnail") or entry.get("thumb") or url)
        raw_id = str(entry.get("id") or entry.get("name") or idx)
        title = clean_title(entry.get("title") or entry.get("name") or "", f"Awesome Wallpaper {idx}")
        items.append(
            WallpaperItem(
                id=sanitize_id("aw", raw_id),
                title=title,
                downloadUrl=url,
                thumbnailUrl=thumb,
                heroThumbnailUrl=url,
                width=w,
                height=h,
                sizeBytes=int(entry.get("size") or 0),
                source="awesome-wallpapers",
            )
        )

    log.info("Awesome_Wallpapers: collected %d items", len(items))
    return items


# ---------------------------------------------------------------------------
# Deduplication, Schema Validation & Output
# ---------------------------------------------------------------------------

def deduplicate(items: Iterable[WallpaperItem]) -> list[WallpaperItem]:
    seen_ids: set[str] = set()
    seen_urls: set[str] = set()
    result: list[WallpaperItem] = []
    for item in items:
        id_key = item.id.lower()
        url_key = item.downloadUrl.lower()
        if id_key in seen_ids or url_key in seen_urls:
            continue
        if not is_valid_https_url(item.downloadUrl):
            continue
        seen_ids.add(id_key)
        seen_urls.add(url_key)
        result.append(item)
    return result


def write_catalog_json(
    path: Path, items: list[WallpaperItem], generated_at: str
) -> dict[str, int]:
    by_source: dict[str, int] = {}
    for it in items:
        by_source[it.source] = by_source.get(it.source, 0) + 1

    payload = {
        "version": 1,
        "generatedAt": generated_at,
        "count": len(items),
        "sources": by_source,
        "wallpapers": [it.to_manifest_dict() for it in items],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    return by_source


def main() -> int:
    parser = argparse.ArgumentParser(description="Build Lume offline 4K wallpaper catalog.")
    parser.add_argument("--out-dir", default="dist", help="Output directory (default: dist)")
    parser.add_argument(
        "--public-base-url",
        default=os.environ.get(
            "LUME_PUBLIC_BASE_URL",
            "https://cdn.jsdelivr.net/gh/lume-desktop/lume-wallpaper-catalog@gh-pages",
        ),
        help="Public CDN base URL used for generated thumbnails",
    )
    parser.add_argument(
        "--skip-thumbs",
        action="store_true",
        help="Skip ffmpeg thumbnail extraction for Apple Aerials",
    )
    parser.add_argument(
        "--motionbgs-pages",
        type=int,
        default=int(os.environ.get("MOTIONBGS_MAX_PAGES", "80")),
        help="Max pages to fetch from MotionBGs 4K",
    )
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    thumbs_dir = out_dir / "thumbs"
    session = make_session()

    pexels_key = os.environ.get("PEXELS_API_KEY", "").strip()
    pixabay_key = os.environ.get("PIXABAY_API_KEY", "").strip()
    github_token = os.environ.get("GITHUB_TOKEN", "").strip()

    # 1. Dynamic (4K Video) sources
    videos: list[WallpaperItem] = []
    videos.extend(
        fetch_apple_aerials(
            session=session,
            thumbs_dir=thumbs_dir,
            public_base_url=args.public_base_url,
            generate_thumbs=not args.skip_thumbs,
        )
    )
    videos.extend(fetch_pexels_videos(session, pexels_key))
    videos.extend(fetch_pixabay_videos(session, pixabay_key))
    videos.extend(fetch_motionbgs_4k(session, max_pages=args.motionbgs_pages))
    videos.extend(fetch_github_video_repos(session, github_token))
    videos = deduplicate(videos)

    # 2. Static (4K/5K/8K Image) sources
    images: list[WallpaperItem] = []
    images.extend(fetch_bing_uhd_static(session))
    images.extend(fetch_wallhaven_static(session))
    images.extend(fetch_awesome_wallpapers_static(session))
    images = deduplicate(images)

    generated_at = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    video_stats = write_catalog_json(out_dir / "videos.json", videos, generated_at)
    image_stats = write_catalog_json(out_dir / "images.json", images, generated_at)

    summary = {
        "version": 1,
        "generatedAt": generated_at,
        "videos": {"count": len(videos), "sources": video_stats},
        "images": {"count": len(images), "sources": image_stats},
    }
    (out_dir / "manifest.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    log.info(
        "Catalog build complete: %d videos (%s), %d images (%s)",
        len(videos),
        video_stats,
        len(images),
        image_stats,
    )
    if len(videos) == 0:
        log.error("Zero video wallpapers collected; failing build to avoid publishing empty index.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
