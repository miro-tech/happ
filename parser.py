#!/usr/bin/env python3
from __future__ import annotations

import base64
import html
import json
import os
import platform
import re
import stat
import subprocess
import sys
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import requests


# ============================================================
# CONFIG
# ============================================================

# Несколько каналов через запятую:
# TELEGRAM_CHANNELS=happvpn,channel_two,channel_three
#
# Для совместимости поддерживается и старый TELEGRAM_CHANNEL.
_channels_env = os.getenv("TELEGRAM_CHANNELS", "").strip()
if _channels_env:
    TELEGRAM_CHANNELS = [
        x.strip().lstrip("@").rstrip("/")
        for x in _channels_env.split(",") if x.strip()
    ]
else:
    TELEGRAM_CHANNELS = [
        os.getenv("TELEGRAM_CHANNEL", "happvpn, vpnruss1, happvpnruss").strip().lstrip("@").rstrip("/")
    ]

TELEGRAM_CHANNELS = list(dict.fromkeys(x for x in TELEGRAM_CHANNELS if x))

GIST_TOKEN = os.getenv("GIST_TOKEN", "").strip()
GIST_ID = os.getenv("GIST_ID", "").strip()
GIST_FILENAME = os.getenv("GIST_FILENAME", "configs.json").strip()
REQUEST_TIMEOUT = int(os.getenv("REQUEST_TIMEOUT", "30"))
MAX_SOURCE_SIZE = int(os.getenv("MAX_SOURCE_SIZE", str(10 * 1024 * 1024)))
DEBUG_PREVIEW = int(os.getenv("DEBUG_PREVIEW", "500"))

HPWNR_BIN = os.getenv("HPWNR_BIN", "").strip()
HPWNR_DIR = Path(os.getenv("HPWNR_DIR", ".hpwnr"))
AUTO_INSTALL_HPWNR = os.getenv("AUTO_INSTALL_HPWNR", "1").strip().lower() not in ("0", "false", "no")
HPWNR_REPO = "Omegaplexx/hpwnr"

USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0 Mobile Safari/537.36"
)
SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": USER_AGENT,
    "Accept": "*/*",
    "Accept-Language": "en-US,en;q=0.9",
})

PROTOCOLS = (
    "vless://", "vmess://", "trojan://", "ss://", "ssconf://",
    "hysteria://", "hysteria2://", "hy2://", "tuic://", "wireguard://",
)


# ============================================================
# HTML PARSERS
# ============================================================

class TelegramHTMLParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() == "a":
            for key, value in attrs:
                if key.lower() == "href" and value:
                    self.links.append(html.unescape(value.strip()))


class TelegramVisibleTextParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.skip_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag.lower() in ("script", "style", "noscript", "svg"):
            self.skip_depth += 1

    def handle_endtag(self, tag):
        if tag.lower() in ("script", "style", "noscript", "svg") and self.skip_depth:
            self.skip_depth -= 1

    def handle_data(self, data):
        if self.skip_depth == 0 and data and data.strip():
            self.parts.append(data)

    def get_text(self):
        return "\n".join(x.strip() for x in self.parts if x.strip())


# ============================================================
# GENERAL HELPERS
# ============================================================

def unique_preserve_order(items):
    result, seen = [], set()
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


def normalize_url(url: str) -> str:
    url = html.unescape(url).strip().replace("\\/", "/")
    return url.strip(" \t\r\n<>\"'`()[]{}")


def is_http_url(url: str) -> bool:
    try:
        p = urlsplit(url)
        return p.scheme.lower() in ("http", "https") and bool(p.netloc)
    except Exception:
        return False


def clean_config(value: str) -> str:
    return html.unescape(value).replace("\\/", "/").strip(" \t\r\n\"'`<>()[]{} ,;")


def normalize_telegram_channel(channel: str) -> str:
    channel = channel.strip()
    channel = re.sub(
        r"^https?://(?:www\.)?(?:t\.me|telegram\.me)/",
        "", channel, flags=re.I
    )
    channel = channel.lstrip("@").strip("/")
    return channel.split("/", 1)[0]


# ============================================================
# TELEGRAM
# ============================================================

def get_channel_page(channel: str) -> str:
    channel = normalize_telegram_channel(channel)
    last_error = None
    for url in (f"https://t.me/s/{channel}", f"https://telegram.me/s/{channel}"):
        print(f"[TELEGRAM:{channel}] Reading channel: {url}")
        try:
            response = SESSION.get(url, timeout=REQUEST_TIMEOUT, allow_redirects=True)
            print(f"[TELEGRAM:{channel}] HTTP {response.status_code} {len(response.content)} bytes")
            if response.ok:
                return response.text
            last_error = RuntimeError(f"HTTP {response.status_code}")
        except Exception as exc:
            last_error = exc
            print(f"[TELEGRAM:{channel}] ERROR: {type(exc).__name__}: {exc}")
    raise RuntimeError(f"Could not load Telegram channel: {channel}") from last_error


def extract_telegram_post_ids(channel_html: str, channel: str):
    channel = normalize_telegram_channel(channel)
    ids = set()
    patterns = [
        rf'data-post=["\']{re.escape(channel)}/(\d+)["\']',
        rf'href=["\']/{re.escape(channel)}/(\d+)["\']',
        rf'https?://t\.me/{re.escape(channel)}/(\d+)',
        rf'https?://telegram\.me/{re.escape(channel)}/(\d+)',
    ]
    for pattern in patterns:
        for value in re.findall(pattern, channel_html, re.I):
            try:
                ids.add(int(value))
            except ValueError:
                pass
    return sorted(ids, reverse=True)


def get_last_post_url(channel_html: str, channel: str) -> str:
    ids = extract_telegram_post_ids(channel_html, channel)
    print(f"[TELEGRAM:{channel}] Найдено постов: {len(ids)}")
    if not ids:
        raise RuntimeError(f"Could not find Telegram message IDs for {channel}")
    post_url = f"https://t.me/{normalize_telegram_channel(channel)}/{ids[0]}"
    print(f"[TELEGRAM:{channel}] Last post: {post_url}")
    return post_url


def extract_post_id(post_url: str) -> int:
    match = re.search(r"/(\d+)(?:[/?#]|$)", post_url)
    if not match:
        raise RuntimeError(f"Could not extract post ID from {post_url}")
    return int(match.group(1))


def is_generic_telegram_page(text: str) -> bool:
    low = text.lower()
    return "telegram: view @" in low and "tgme_widget_message" not in low


def fetch_post(channel: str, post_url: str) -> str:
    channel = normalize_telegram_channel(channel)
    post_id = extract_post_id(post_url)
    urls = (
        f"https://t.me/s/{channel}/{post_id}",
        f"https://telegram.me/s/{channel}/{post_id}",
        f"https://t.me/{channel}/{post_id}",
    )
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Cache-Control": "no-cache",
    }
    last_error = None
    for url in urls:
        print(f"[TELEGRAM:{channel}] GET {url}")
        try:
            response = SESSION.get(url, headers=headers, timeout=REQUEST_TIMEOUT, allow_redirects=True)
            print(f"[TELEGRAM:{channel}] HTTP {response.status_code} {len(response.content)} bytes")
            if not response.ok:
                last_error = RuntimeError(f"HTTP {response.status_code}")
                continue
            text = response.text
            if is_generic_telegram_page(text):
                print("[TELEGRAM] Generic page, trying next URL")
                continue
            if "tgme_widget_message" not in text and "tgme_widget_message_text" not in text:
                print("[TELEGRAM] Post HTML marker not found, trying next URL")
                continue
            print(f"[TELEGRAM:{channel}] Actual post HTML received")
            return text
        except Exception as exc:
            last_error = exc
            print(f"[TELEGRAM:{channel}] ERROR: {type(exc).__name__}: {exc}")
    raise RuntimeError(f"Could not fetch actual Telegram post: {channel}") from last_error


# ============================================================
# EXTRACT LINKS FROM TELEGRAM
# ============================================================

def is_ignored_url(url: str) -> bool:
    low = url.lower()
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        path = (parsed.path or "").lower()
    except Exception:
        return True

    ignored_hosts = (
        "t.me", "telegram.me", "telegram.org", "web.telegram.org",
        "webk.telegram.org", "webz.telegram.org", "oauth.tg.dev",
        "fonts.googleapis.com", "fonts.gstatic.com", "www.w3.org",
    )
    if host in ignored_hosts:
        return True
    if any(x in low for x in ("telegram-widget.js", "/js/telegram-widget")):
        return True
    media = (
        ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".svg", ".ico",
        ".mp4", ".webm", ".mov", ".mp3", ".ogg", ".wav", ".js", ".css",
        ".woff", ".woff2",
    )
    return path.endswith(media)


def extract_https_urls_from_text(text: str):
    if not text:
        return []
    text = html.unescape(text).replace("\\/", "/")
    found = re.findall(r"https?://[^\s\"'<>]+", text, re.I)
    result = []
    for url in found:
        url = normalize_url(url).rstrip(".,;!?)]}")
        if is_http_url(url) and not is_ignored_url(url):
            result.append(url)
    return unique_preserve_order(result)


def extract_happ_links(text: str):
    if not text:
        return []
    text = html.unescape(text).replace("\\/", "/")
    pattern = re.compile(r"(?i)happ://crypt(?:2|3|4|5)?/[A-Za-z0-9+/=_-]+")
    return unique_preserve_order(normalize_url(x) for x in pattern.findall(text))


def extract_telegram_sources(post_html: str):
    sources = []
    visible = TelegramVisibleTextParser()
    visible.feed(post_html)
    sources.extend(extract_https_urls_from_text(visible.get_text()))

    parser = TelegramHTMLParser()
    parser.feed(post_html)
    for href in parser.links:
        href = normalize_url(href)
        if is_http_url(href) and not is_ignored_url(href):
            sources.append(href)

    blocks = re.findall(
        r'class=["\'][^"\']*tgme_widget_message_text[^"\']*["\'][^>]*>(.*?)</div>',
        post_html, re.I | re.S
    )
    for block in blocks:
        block_text = html.unescape(re.sub(r"<[^>]+>", " ", block))
        sources.extend(extract_https_urls_from_text(block_text))
    return unique_preserve_order(sources)


# ============================================================
# HPWNR INSTALL / HAPP DECRYPT
# ============================================================

def get_hpwnr_platform():
    system, machine = platform.system().lower(), platform.machine().lower()
    mapping = {
        ("linux", "x86_64"): "hpwnr-linux-x86_64",
        ("linux", "amd64"): "hpwnr-linux-x86_64",
        ("linux", "aarch64"): "hpwnr-linux-arm64",
        ("linux", "arm64"): "hpwnr-linux-arm64",
        ("linux", "armv7l"): "hpwnr-linux-armv7",
        ("linux", "armv7"): "hpwnr-linux-armv7",
        ("linux", "i386"): "hpwnr-linux-x86",
        ("linux", "i686"): "hpwnr-linux-x86",
        ("linux", "riscv64"): "hpwnr-linux-riscv64",
        ("android", "aarch64"): "hpwnr-android-arm64",
        ("android", "arm64"): "hpwnr-android-arm64",
        ("android", "armv7l"): "hpwnr-android-armv7",
        ("android", "armv7"): "hpwnr-android-armv7",
        ("android", "x86_64"): "hpwnr-android-x86_64",
        ("android", "amd64"): "hpwnr-android-x86_64",
        ("android", "i386"): "hpwnr-android-x86",
        ("android", "i686"): "hpwnr-android-x86",
        ("darwin", "arm64"): "hpwnr-macos-arm64",
        ("darwin", "aarch64"): "hpwnr-macos-arm64",
        ("darwin", "x86_64"): "hpwnr-macos-x86_64",
        ("windows", "x86_64"): "hpwnr-windows-x64.exe",
        ("windows", "amd64"): "hpwnr-windows-x64.exe",
        ("windows", "i386"): "hpwnr-windows-x86.exe",
        ("windows", "i686"): "hpwnr-windows-x86.exe",
    }
    try:
        return mapping[(system, machine)]
    except KeyError:
        raise RuntimeError(f"Unsupported hpwnr platform: system={system}, architecture={machine}")


def find_hpwnr_local():
    if HPWNR_BIN:
        path = Path(HPWNR_BIN)
        return str(path) if path.exists() else HPWNR_BIN
    try:
        result = subprocess.run(["hpwnr", "h"], capture_output=True, text=True, timeout=10)
        if result.returncode in (0, 1):
            return "hpwnr"
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        pass
    local = HPWNR_DIR / ("hpwnr.exe" if platform.system().lower() == "windows" else "hpwnr")
    return str(local) if local.exists() else None


def install_hpwnr():
    if not AUTO_INSTALL_HPWNR:
        raise RuntimeError("hpwnr is not installed and AUTO_INSTALL_HPWNR=0")
    asset_name = get_hpwnr_platform()
    print(f"[HPWNR] Not found. Asset: {asset_name}")
    api_url = f"https://api.github.com/repos/{HPWNR_REPO}/releases/latest"
    response = SESSION.get(api_url, headers={
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "telegram-v2ray-parser",
    }, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()
    release = response.json()
    print(f"[HPWNR] Release: {release.get('tag_name', 'unknown')}")
    asset = next((x for x in release.get("assets", []) if x.get("name") == asset_name), None)
    if not asset or not asset.get("browser_download_url"):
        available = [x.get("name") for x in release.get("assets", [])]
        raise RuntimeError(f"Could not find hpwnr asset {asset_name}. Available: {available}")

    HPWNR_DIR.mkdir(parents=True, exist_ok=True)
    binary_name = "hpwnr.exe" if platform.system().lower() == "windows" else "hpwnr"
    binary_path = HPWNR_DIR / binary_name
    download = SESSION.get(asset["browser_download_url"], headers={"User-Agent": "telegram-v2ray-parser"},
                           timeout=REQUEST_TIMEOUT, stream=True)
    download.raise_for_status()
    total = 0
    with open(binary_path, "wb") as file:
        for chunk in download.iter_content(chunk_size=65536):
            if chunk:
                file.write(chunk)
                total += len(chunk)
    if platform.system().lower() != "windows":
        binary_path.chmod(binary_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    if total == 0:
        raise RuntimeError("Downloaded hpwnr binary is empty")
    print(f"[HPWNR] Installed: {binary_path} ({total} bytes)")
    return str(binary_path)


def get_hpwnr():
    existing = find_hpwnr_local()
    if existing:
        print(f"[HPWNR] Using: {existing}")
        return existing
    return install_hpwnr()


def decrypt_happ_link(hpwnr_path: str, happ_link: str):
    print(f"[HAPP] Decrypting: {happ_link[:120]}{'...' if len(happ_link) > 120 else ''}")
    try:
        result = subprocess.run(
            [hpwnr_path, happ_link], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=REQUEST_TIMEOUT
        )
    except FileNotFoundError as exc:
        raise RuntimeError(f"hpwnr executable could not be started: {exc}")
    except subprocess.TimeoutExpired:
        print("[HAPP] ERROR: timeout")
        return None

    stdout, stderr = result.stdout.strip(), result.stderr.strip()
    if result.returncode != 0:
        print("[HAPP] ERROR:", stderr[:3000] if stderr else f"exit code {result.returncode}")
        return None
    if not stdout:
        print("[HAPP] Empty result", stderr[:1000])
        return None
    if is_http_url(stdout):
        decrypted = stdout
    else:
        urls = re.findall(r"https?://[^\s\"'<>]+", stdout, re.I)
        if not urls:
            print("[HAPP] No HTTP URL in decrypted result:", stdout[:1000])
            return None
        decrypted = normalize_url(urls[0])
    print(f"[HAPP] Decrypted: {decrypted}")
    return decrypted


def process_happ_links(post_html: str, channel: str):
    happ_links = extract_happ_links(post_html)
    print(f"\n[HAPP:{channel}] Encrypted links: {len(happ_links)}")
    if not happ_links:
        return []
    hpwnr_path = get_hpwnr()
    decrypted_urls = []
    for index, happ_link in enumerate(happ_links, 1):
        print(f"\n[HAPP:{channel}] {index}/{len(happ_links)}")
        try:
            decrypted = decrypt_happ_link(hpwnr_path, happ_link)
        except Exception as exc:
            print(f"[HAPP:{channel}] Exception: {exc!r}")
            continue
        if decrypted and is_http_url(decrypted):
            decrypted_urls.append(decrypted)
    decrypted_urls = unique_preserve_order(decrypted_urls)
    print(f"[HAPP:{channel}] Decrypted HTTP(S) sources: {len(decrypted_urls)}")
    return decrypted_urls


# ============================================================
# SUBSCRIPTION / CONFIG PARSING
# ============================================================

def extract_wrapped_urls(url: str):
    result = [url]
    try:
        query = parse_qs(urlsplit(url).query, keep_blank_values=True)
        for key in ("url", "target", "src", "source", "link", "sub", "subscription"):
            for value in query.get(key, []):
                value = normalize_url(unquote(value))
                if is_http_url(value):
                    result.append(value)
    except Exception as exc:
        print(f"[WRAPPER] {exc}")
    return unique_preserve_order(result)


def looks_like_xray_config(obj) -> bool:
    return isinstance(obj, dict) and "outbounds" in obj


def extract_json_configs(obj):
    configs = []
    if isinstance(obj, dict):
        if looks_like_xray_config(obj):
            configs.append(obj)
        for value in obj.values():
            configs.extend(extract_json_configs(value))
    elif isinstance(obj, list):
        for item in obj:
            configs.extend(extract_json_configs(item))
    return configs


def parse_json_configs(text: str):
    stripped = text.strip()
    if not stripped.startswith(("{", "[")):
        return []
    try:
        return extract_json_configs(json.loads(stripped))
    except Exception:
        return []


def extract_strings_from_json(value):
    result = []
    if isinstance(value, str):
        result.append(value)
    elif isinstance(value, dict):
        for key, val in value.items():
            result.append(str(key))
            result.extend(extract_strings_from_json(val))
    elif isinstance(value, list):
        for item in value:
            result.extend(extract_strings_from_json(item))
    return result


def decode_base64_variants(value: str):
    if not value:
        return []
    compact = re.sub(r"\s+", "", value.strip())
    if compact.lower().startswith("data:text/plain;base64,"):
        compact = compact.split(",", 1)[1]
    candidates = [compact, compact.replace("-", "+").replace("_", "/")]
    results = []
    for candidate in candidates:
        candidate += "=" * ((4 - len(candidate) % 4) % 4)
        try:
            raw = base64.b64decode(candidate, validate=False)
            decoded = raw.decode("utf-8", errors="ignore")
            if decoded.strip():
                results.append(decoded)
        except Exception:
            pass
    return unique_preserve_order(results)


def extract_protocol_links(text: str):
    if not text:
        return []
    text = html.unescape(text).replace("\\/", "/")
    protocols = "|".join(re.escape(x) for x in PROTOCOLS)
    found = re.findall(rf"(?i)(?:{protocols})[^\s\"'<>]+", text)
    result = []
    for item in found:
        item = clean_config(item).rstrip(".,;!?")
        if item:
            result.append(item)
    return unique_preserve_order(result)


def parse_content(text: str, depth: int = 0):
    uri_configs, json_configs = [], []
    if depth > 4:
        return uri_configs, json_configs

    uri_configs.extend(extract_protocol_links(text))
    json_configs.extend(parse_json_configs(text))

    stripped = text.strip()
    if stripped.startswith(("{", "[")):
        try:
            obj = json.loads(stripped)
            for value in extract_strings_from_json(obj):
                uri_configs.extend(extract_protocol_links(value))
        except Exception:
            pass

    for decoded in decode_base64_variants(text):
        if extract_protocol_links(decoded) or parse_json_configs(decoded):
            sub_uri, sub_json = parse_content(decoded, depth + 1)
            uri_configs.extend(sub_uri)
            json_configs.extend(sub_json)

    return unique_preserve_order(uri_configs), json_configs


def download_source(url: str):
    print(f"\n[SOURCE] GET {url}")
    try:
        response = SESSION.get(url, timeout=REQUEST_TIMEOUT, allow_redirects=True, stream=True)
        print(f"[SOURCE] HTTP {response.status_code} {response.url}")
        print("[SOURCE] Content-Type:", response.headers.get("content-type", ""))
        if not response.ok:
            print("[SOURCE] skipped")
            return None
        chunks, total = [], 0
        for chunk in response.iter_content(chunk_size=65536):
            if not chunk:
                continue
            total += len(chunk)
            if total > MAX_SOURCE_SIZE:
                print("[SOURCE] too large")
                return None
            chunks.append(chunk)
        raw = b"".join(chunks)
        print(f"[SOURCE] received {len(raw)} bytes")
        return raw.decode("utf-8-sig", errors="ignore")
    except Exception as exc:
        print(f"[SOURCE] ERROR {type(exc).__name__}: {exc}")
        return None


def debug_preview(text: str):
    preview = text[:DEBUG_PREVIEW].replace("\r", "\\r").replace("\n", "\\n")
    print("[DEBUG] Response preview:")
    print(preview)


def parse_source(original_url: str):
    uri_configs, json_configs = [], []
    candidates = extract_wrapped_urls(original_url)
    print(f"[SOURCE] URL candidates: {len(candidates)}")
    for candidate in candidates:
        text = download_source(candidate)
        if not text:
            continue
        uris, jsons = parse_content(text)
        if uris:
            print(f"[SOURCE] URI configs: {len(uris)}")
            uri_configs.extend(uris)
        if jsons:
            print(f"[SOURCE] JSON configs: {len(jsons)}")
            json_configs.extend(jsons)
        if not uris and not jsons:
            print("[SOURCE] No recognized config format")
            debug_preview(text)
    return unique_preserve_order(uri_configs), json_configs


# ============================================================
# GIST
# ============================================================

def update_gist(output_filename: str, output: str):
    url = f"https://api.github.com/gists/{GIST_ID}"
    headers = {
        "Authorization": f"Bearer {GIST_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "telegram-v2ray-parser",
    }
    payload = {"files": {output_filename: {"content": output}}}
    print(f"\n[GIST] Updating {output_filename}")
    response = requests.patch(url, headers=headers, json=payload, timeout=REQUEST_TIMEOUT)
    print(f"[GIST] HTTP {response.status_code}")
    if not response.ok:
        print(response.text[:2000])
        raise RuntimeError("Gist update failed")
    print("[GIST] Updated successfully")


# ============================================================
# MAIN
# ============================================================

def main():
    print("=" * 70)
    print("Telegram channels -> latest posts -> Happ crypt -> subscriptions -> Gist")
    print("=" * 70)

    if not GIST_TOKEN:
        raise RuntimeError("GIST_TOKEN is missing")
    if not GIST_ID:
        raise RuntimeError("GIST_ID is missing")
    if not TELEGRAM_CHANNELS:
        raise RuntimeError("No Telegram channels configured")

    print("[CONFIG] Telegram channels:")
    for channel in TELEGRAM_CHANNELS:
        print(f"  - {channel}")

    # Collect source links from the latest post of EVERY configured channel.
    source_urls = []
    successful_channels = []

    for channel in TELEGRAM_CHANNELS:
        print("\n" + "=" * 70)
        print(f"[CHANNEL] Processing: {channel}")
        print("=" * 70)
        try:
            channel_html = get_channel_page(channel)
            post_url = get_last_post_url(channel_html, channel)
            post_html = fetch_post(channel, post_url)

            visible_parser = TelegramVisibleTextParser()
            visible_parser.feed(post_html)
            visible_text = visible_parser.get_text()
            print(f"\n[TELEGRAM:{channel}] Visible text preview:")
            print(visible_text[:DEBUG_PREVIEW])

            normal_sources = extract_telegram_sources(post_html)
            print(f"[TELEGRAM:{channel}] HTTPS sources: {len(normal_sources)}")
            for url in normal_sources:
                print(f"  {url}")

            happ_sources = process_happ_links(post_html, channel)
            channel_sources = unique_preserve_order(normal_sources + happ_sources)
            print(f"[CHANNEL:{channel}] Total sources: {len(channel_sources)}")

            source_urls.extend(channel_sources)
            successful_channels.append(channel)

        except Exception as exc:
            print(f"[CHANNEL:{channel}] ERROR: {type(exc).__name__}: {exc}")
            # One unavailable channel does not stop processing other channels.
            continue

    source_urls = unique_preserve_order(source_urls)
    print("\n" + "=" * 70)
    print(f"[TELEGRAM] Successfully processed channels: {len(successful_channels)}/{len(TELEGRAM_CHANNELS)}")
    print(f"[TELEGRAM] Total unique external sources: {len(source_urls)}")
    for index, url in enumerate(source_urls, 1):
        print(f"  {index}. {url}")
    print("=" * 70)

    if not source_urls:
        raise RuntimeError("No external HTTPS sources and no decrypted Happ sources")

    # Parse the combined source list from all Telegram channels.
    all_uri_configs, all_json_configs = [], []
    for index, source_url in enumerate(source_urls, 1):
        print("\n" + "=" * 70)
        print(f"[{index}/{len(source_urls)}] Processing source")
        print(source_url)
        uris, jsons = parse_source(source_url)
        all_uri_configs.extend(uris)
        all_json_configs.extend(jsons)
        time.sleep(0.5)

    all_uri_configs = unique_preserve_order(
        x.strip() for x in all_uri_configs if x.strip()
    )

    unique_json, seen_json = [], set()
    for config in all_json_configs:
        try:
            normalized = json.dumps(config, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            if normalized not in seen_json:
                seen_json.add(normalized)
                unique_json.append(config)
        except Exception:
            continue

    print("\n" + "=" * 70)
    print(f"[RESULT] URI configs: {len(all_uri_configs)}")
    print(f"[RESULT] JSON configs: {len(unique_json)}")
    print("=" * 70)

    # Never overwrite the existing Gist with an empty result.
    if not all_uri_configs and not unique_json:
        raise RuntimeError("No supported configs found. Gist was NOT modified.")

    if unique_json:
        output = json.dumps(unique_json, ensure_ascii=False, indent=2) + "\n"
        print("[RESULT] Output format: Xray/V2Ray JSON")
    else:
        output = "\n".join(all_uri_configs) + "\n"
        print("[RESULT] Output format: URI subscription")

    update_gist(GIST_FILENAME, output)

    print("\n" + "=" * 70)
    print("[DONE] Successfully completed")
    print(f"[DONE] Channels processed: {len(successful_channels)}/{len(TELEGRAM_CHANNELS)}")
    print(f"[DONE] JSON configs: {len(unique_json)}")
    print(f"[DONE] URI configs: {len(all_uri_configs)}")
    print("=" * 70)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[FATAL] Interrupted")
        sys.exit(130)
    except Exception as exc:
        print(f"[FATAL] {type(exc).__name__}: {exc}")
        sys.exit(1)
