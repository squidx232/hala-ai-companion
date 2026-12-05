"""Hala Companion: Live TCP Audio + Hala Hub Webpage + Library + Sleep Mode + PC Control.

Zero-dependency on Windows (uses winmm.dll for local audio, http.server for the
Hala Hub webpage, and user32.dll / os.startfile / webbrowser for PC remote control).

Usage:
    python scripts/tcp_audio_player.py
    python scripts/tcp_audio_player.py --esp-ip 192.168.1.8 --web-port 8080
    python scripts/tcp_audio_player.py --no-local   # web browser + PC control only
"""

import argparse
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import ctypes
from ctypes import wintypes
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
import zlib


LIBRARY_DIR = Path.home() / "Documents" / "Hala-Library"
SLEEP_SOUNDS_DIR = LIBRARY_DIR / "_sleep_sounds"
SLEEP_CUSTOM_FILE = LIBRARY_DIR / "_sleep_custom.bin"
BOOKMARKS_FILE = LIBRARY_DIR / "_bookmarks.json"
PAGE_CHARS = 1200

SLEEP_STATE = {
    "mode": "off",       # off, 1, 2, 3, custom
    "until": 0.0,        # monotonic timestamp when timer expires (0 = no timer)
    "custom_name": "",
    "voice_fx": "radio", # normal, calm, radio, telephone, dreamy, lofi
    "pace": 0.92,        # playback speed when sleep mode is active
    "fx_mix": 85,        # 0-100%
    "sleep_vol": 35,     # 0-100%
    "tone_hz": 1100,     # 180-3500 Hz
    "fx_seq": 0,         # incremented on voice FX updates
}
SLEEP_LOCK = threading.Lock()

RADIO_STATE = {
    "playing": False,
    "name": "",
    "url": "",
    "country": "",
    "bitrate": 0,
    "seq": 0,
    "last_web_poll": 0.0,
}
RADIO_LOCK = threading.Lock()
RADIO_PROC = [None]

AZKAR_STATE = {"mode": "off"}

PRAYER_REMINDER = {
    "enabled": True,
    "city": "",
    "next_prayer": "",
    "next_time": "",
    "time_until": "",
    "alert_prayer": "",
    "alert_time": "",
    "alert_seq": 0,
    "last_fired": "",
}
PRAYER_LOCK = threading.Lock()

AZKAR_TEXTS = {
    "morning": [
        "Ayat al-Kursi (Quran 2:255) — recite 1 time.",
        "Surah Al-Ikhlas, Al-Falaq, and An-Nas — recite 3 times each.",
        "Asbahna wa asbahal-mulku lillah, wal-hamdu lillah, la ilaha illallahu wahdahu la sharika lah — 1 time.",
        "Allahumma bika asbahna wa bika amsayna wa bika nahya wa bika namut wa ilaykan-nushur — 1 time.",
        "Subhanallahi wa bihamdihi: Adada khalqihi, wa rida nafsihi, wa zinata arshihi, wa midada kalimatih — 3 times.",
        "Bismillahilladhi la yadurru ma'as-mihi shay'un fil-ardi wa la fis-sama'i wa huwas-Sami'ul-'Alim — 3 times.",
        "Raditu billahi Rabban, wa bil-Islami dinan, wa bi-Muhammadin nabiyyan — 3 times.",
        "Subhanallahi wa bihamdih — 100 times (or as much as you wish).",
    ],
    "evening": [
        "Ayat al-Kursi (Quran 2:255) — recite 1 time.",
        "Surah Al-Ikhlas, Al-Falaq, and An-Nas — recite 3 times each.",
        "Amsayna wa amsal-mulku lillah, wal-hamdu lillah, la ilaha illallahu wahdahu la sharika lah — 1 time.",
        "Allahumma bika amsayna wa bika asbahna wa bika nahya wa bika namut wa ilaykal-masir — 1 time.",
        "A'udhu bikalimatillahit-tammati min sharri ma khalaq — 3 times.",
        "Bismillahilladhi la yadurru ma'as-mihi shay'un fil-ardi wa la fis-sama'i wa huwas-Sami'ul-'Alim — 3 times.",
        "Raditu billahi Rabban, wa bil-Islami dinan, wa bi-Muhammadin nabiyyan — 3 times.",
        "Astaghfirullaha wa atubu ilayh — 100 times (or as much as you wish).",
    ],
    "sleep": [
        "Cup your palms, recite Surah Al-Ikhlas, Al-Falaq, and An-Nas, blow gently and wipe over head and body — 3 times.",
        "Ayat al-Kursi (Quran 2:255) — 1 time.",
        "Bismika Allahumma amutu wa ahya — 1 time.",
        "SubhanAllah (33 times), Alhamdulillah (33 times), Allahu Akbar (34 times).",
    ],
}


def _ensure_wmp_proc():
    proc = RADIO_PROC[0]
    if proc is not None and proc.poll() is None and proc.stdin is not None:
        return proc
    ps = (
        "$ErrorActionPreference='SilentlyContinue';"
        "$p=New-Object -ComObject WMPlayer.OCX;"
        "$p.settings.volume=80;"
        "while($null -ne ($line=[Console]::In.ReadLine())){"
        "if($line -eq 'STOP'){$p.controls.stop();$p.URL=''}"
        "elseif($line.StartsWith('PLAY ')){"
        "$p.URL=$line.Substring(5);$p.controls.play()"
        "}}"
    )
    try:
        proc = subprocess.Popen(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        RADIO_PROC[0] = proc
        return proc
    except Exception:
        RADIO_PROC[0] = None
        return None


def stop_local_radio_proc() -> None:
    proc = RADIO_PROC[0]
    if proc is not None and proc.poll() is None and proc.stdin is not None:
        try:
            proc.stdin.write("STOP\n")
            proc.stdin.flush()
            return
        except Exception:
            pass
    RADIO_PROC[0] = None
    if proc is not None:
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


def start_local_radio_proc(url: str) -> None:
    if sys.platform != "win32":
        return
    # Only use headless Windows Media Player COM if no browser Hala Hub tab is polling
    with RADIO_LOCK:
        web_active = (time.monotonic() - RADIO_STATE["last_web_poll"]) < 6.0
    if web_active:
        stop_local_radio_proc()
        return
    proc = _ensure_wmp_proc()
    if proc is not None and proc.stdin is not None:
        try:
            proc.stdin.write(f"PLAY {url}\n")
            proc.stdin.flush()
        except Exception:
            RADIO_PROC[0] = None


def search_radio_stations(query: str, limit: int = 8) -> list[dict]:
    q = urllib.parse.quote(query.strip())
    urls = [
        f"https://de1.api.radio-browser.info/json/stations/search?name={q}&limit={limit}&hidebroken=true&order=clickcount&reverse=true",
        f"https://de1.api.radio-browser.info/json/stations/search?tag={q}&limit={limit}&hidebroken=true&order=clickcount&reverse=true",
    ]
    results: list[dict] = []
    seen: set[str] = set()
    for api_url in urls:
        try:
            req = urllib.request.Request(api_url, headers={"User-Agent": "Hala-Companion/1.0"})
            with urllib.request.urlopen(req, timeout=8) as resp:
                rows = json.loads(resp.read().decode("utf-8"))
            for row in rows:
                stream_url = str(row.get("url_resolved") or row.get("url") or "").strip()
                if not stream_url.startswith(("http://", "https://")) or stream_url in seen:
                    continue
                seen.add(stream_url)
                results.append({
                    "name": str(row.get("name") or "Radio").strip()[:60],
                    "url": stream_url,
                    "country": str(row.get("country") or "").strip(),
                    "bitrate": int(row.get("bitrate") or 0),
                    "codec": str(row.get("codec") or "").strip(),
                })
            if results:
                break
        except Exception:
            continue
    return results[:limit]


def fetch_prayer_times(city: str = "", country: str = "") -> dict:
    if not city or not country:
        try:
            req = urllib.request.Request("http://ip-api.com/json/?fields=city,country", headers={"User-Agent": "Hala-Companion/1.0"})
            with urllib.request.urlopen(req, timeout=4) as resp:
                geo = json.loads(resp.read().decode("utf-8"))
            city = city or str(geo.get("city") or "Cairo")
            country = country or str(geo.get("country") or "Egypt")
        except Exception:
            city = city or "Cairo"
            country = country or "Egypt"
    api_url = (
        f"https://api.aladhan.com/v1/timingsByCity?city={urllib.parse.quote(city)}"
        f"&country={urllib.parse.quote(country)}&method=5"
    )
    req = urllib.request.Request(api_url, headers={"User-Agent": "Hala-Companion/1.0"})
    with urllib.request.urlopen(req, timeout=8) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    timings = data["data"]["timings"]
    keys = ["Fajr", "Sunrise", "Dhuhr", "Asr", "Maghrib", "Isha"]
    clean = {k: str(timings.get(k, "")).split(" ")[0] for k in keys}
    now_min = time.localtime().tm_hour * 60 + time.localtime().tm_min
    next_name, next_time, rem_str = "Fajr", clean.get("Fajr", ""), ""
    for k in ["Fajr", "Dhuhr", "Asr", "Maghrib", "Isha"]:
        t = clean.get(k, "")
        if ":" in t:
            hh, mm = map(int, t.split(":")[:2])
            pmin = hh * 60 + mm
            if pmin > now_min:
                diff = pmin - now_min
                next_name, next_time = k, t
                rem_str = f"{diff // 60}h {diff % 60}m"
                break
    if not rem_str and ":" in clean.get("Fajr", ""):
        hh, mm = map(int, clean["Fajr"].split(":")[:2])
        diff = (24 * 60 - now_min) + hh * 60 + mm
        rem_str = f"{diff // 60}h {diff % 60}m"
    return {
        "ok": True,
        "city": city,
        "country": country,
        "date": data["data"]["date"]["readable"],
        "timings": clean,
        "next_prayer": next_name,
        "next_time": next_time,
        "time_until_next": rem_str,
    }


class WindowsWaveOutPlayer:
    """Zero-dependency Windows audio output using winmm.dll waveOut API."""

    WAVE_MAPPER = 0xFFFFFFFF
    WHDR_DONE = 0x00000001

    class WAVEFORMATEX(ctypes.Structure):
        _fields_ = [
            ("wFormatTag", wintypes.WORD),
            ("nChannels", wintypes.WORD),
            ("nSamplesPerSec", wintypes.DWORD),
            ("nAvgBytesPerSec", wintypes.DWORD),
            ("nBlockAlign", wintypes.WORD),
            ("wBitsPerSample", wintypes.WORD),
            ("cbSize", wintypes.WORD),
        ]

    class WAVEHDR(ctypes.Structure):
        _fields_ = [
            ("lpData", ctypes.c_char_p),
            ("dwBufferLength", wintypes.DWORD),
            ("dwBytesRecorded", wintypes.DWORD),
            ("dwUser", ctypes.c_size_t),
            ("dwFlags", wintypes.DWORD),
            ("dwLoops", wintypes.DWORD),
            ("lpNext", ctypes.c_void_p),
            ("reserved", ctypes.c_size_t),
        ]

    def __init__(self, sample_rate: int = 24000, channels: int = 1, num_buffers: int = 64):
        self.winmm = ctypes.windll.winmm
        self.h_waveout = wintypes.HANDLE()

        wfx = self.WAVEFORMATEX(
            wFormatTag=1,
            nChannels=channels,
            nSamplesPerSec=sample_rate,
            nAvgBytesPerSec=sample_rate * channels * 2,
            nBlockAlign=channels * 2,
            wBitsPerSample=16,
            cbSize=0,
        )
        res = self.winmm.waveOutOpen(
            ctypes.byref(self.h_waveout),
            self.WAVE_MAPPER,
            ctypes.byref(wfx),
            0,
            0,
            0,
        )
        if res != 0:
            raise RuntimeError(f"waveOutOpen failed with error code {res}")

        self.headers = [self.WAVEHDR() for _ in range(num_buffers)]
        self.buffers = [None] * num_buffers
        self.prepared = [False] * num_buffers
        self.next_idx = 0
        self.num_buffers = num_buffers

    def write(self, pcm_bytes: bytes) -> None:
        if not pcm_bytes:
            return
        idx = self.next_idx
        hdr = self.headers[idx]

        if self.prepared[idx]:
            while not (hdr.dwFlags & self.WHDR_DONE):
                time.sleep(0.005)
            self.winmm.waveOutUnprepareHeader(
                self.h_waveout, ctypes.byref(hdr), ctypes.sizeof(hdr)
            )
            self.prepared[idx] = False

        buf = ctypes.create_string_buffer(pcm_bytes, len(pcm_bytes))
        self.buffers[idx] = buf
        ctypes.memset(ctypes.byref(hdr), 0, ctypes.sizeof(hdr))
        hdr.lpData = ctypes.cast(buf, ctypes.c_char_p)
        hdr.dwBufferLength = len(pcm_bytes)

        self.winmm.waveOutPrepareHeader(
            self.h_waveout, ctypes.byref(hdr), ctypes.sizeof(hdr)
        )
        self.prepared[idx] = True
        self.winmm.waveOutWrite(
            self.h_waveout, ctypes.byref(hdr), ctypes.sizeof(hdr)
        )
        self.next_idx = (idx + 1) % self.num_buffers

    def close(self) -> None:
        self.winmm.waveOutReset(self.h_waveout)
        for idx in range(self.num_buffers):
            if self.prepared[idx]:
                self.winmm.waveOutUnprepareHeader(
                    self.h_waveout,
                    ctypes.byref(self.headers[idx]),
                    ctypes.sizeof(self.headers[idx]),
                )
                self.prepared[idx] = False
        self.winmm.waveOutClose(self.h_waveout)


def create_player(sample_rate: int, channels: int):
    if sys.platform == "win32":
        return WindowsWaveOutPlayer(sample_rate=sample_rate, channels=channels)
    import sounddevice as sd  # type: ignore

    stream = sd.RawOutputStream(samplerate=sample_rate, channels=channels, dtype="int16")
    stream.start()
    return stream


def get_local_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.168.1.1", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "127.0.0.1"


def discover_esp_ip(ports: tuple[int, ...]) -> str | None:
    local_ip = get_local_ip()
    parts = local_ip.split(".")
    if len(parts) != 4 or local_ip.startswith("127."):
        return None
    prefix = ".".join(parts[:3])

    def probe(host: int) -> str | None:
        ip = f"{prefix}.{host}"
        if ip == local_ip:
            return None
        for port in ports:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(0.45)
            try:
                s.connect((ip, port))
                return ip
            except OSError:
                pass
            finally:
                s.close()
        return None

    with ThreadPoolExecutor(max_workers=64) as ex:
        for hit in ex.map(probe, range(1, 255)):
            if hit:
                return hit
    return None


# --- Library, Book/PDF/Webpage Text Extraction & Sleep Mode ---

class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._skip = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in ("script", "style", "noscript", "svg", "nav", "footer"):
            self._skip += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "noscript", "svg", "nav", "footer") and self._skip > 0:
            self._skip -= 1
        elif tag in ("p", "div", "br", "li", "h1", "h2", "h3", "h4", "tr"):
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip == 0:
            t = data.strip()
            if t:
                self.parts.append(t + " ")


def fetch_webpage_text(url: str) -> str:
    if "://" not in url:
        url = "https://" + url
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) HalaAI/1.0"},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        raw = resp.read(512 * 1024).decode("utf-8", errors="replace")
    parser = _TextExtractor()
    parser.feed(raw)
    text = re.sub(r"[ \t]+", " ", "".join(parser.parts))
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text


def extract_pdf_text(path: Path) -> str:
    try:
        import pypdf  # type: ignore
        reader = pypdf.PdfReader(str(path))
        return "\n".join((p.extract_text() or "") for p in reader.pages).strip()
    except Exception:
        pass
    try:
        import fitz  # type: ignore
        doc = fitz.open(str(path))
        return "\n".join(page.get_text() for page in doc).strip()
    except Exception:
        pass

    # Pure-Python fallback for uncompressed / FlateDecode PDF text streams
    raw = path.read_bytes()
    chunks: list[str] = []
    for m in re.finditer(rb"stream[\r\n]+(.*?)[\r\n]+endstream", raw, re.S):
        blob = m.group(1)
        try:
            blob = zlib.decompress(blob)
        except Exception:
            pass
        for tm in re.finditer(rb"\(([^()\\]*(?:\\.[^()\\]*)*)\)\s*Tj", blob):
            s = tm.group(1).decode("latin-1", errors="ignore")
            chunks.append(s)
        for arr in re.finditer(rb"\[(.*?)\]\s*TJ", blob, re.S):
            for part in re.finditer(rb"\(([^()\\]*(?:\\.[^()\\]*)*)\)", arr.group(1)):
                chunks.append(part.group(1).decode("latin-1", errors="ignore"))
    text = re.sub(r"\s+", " ", " ".join(chunks)).strip()
    return text or "(Could not extract text from this PDF; try converting it to .txt or installing pypdf)"


def read_document_text(path: Path) -> str:
    ext = path.suffix.lower()
    if ext == ".pdf":
        return extract_pdf_text(path)
    if ext in (".html", ".htm"):
        parser = _TextExtractor()
        parser.feed(path.read_text(encoding="utf-8", errors="replace"))
        return re.sub(r"\s+", " ", "".join(parser.parts)).strip()
    return path.read_text(encoding="utf-8", errors="replace").strip()


def resolve_library_file(name: str) -> Path | None:
    LIBRARY_DIR.mkdir(parents=True, exist_ok=True)
    needle = name.strip().lower()
    if not needle:
        return None
    files = [p for p in LIBRARY_DIR.iterdir() if p.is_file() and not p.name.startswith("_")]
    for p in files:
        if p.name.lower() == needle or p.stem.lower() == needle:
            return p
    for p in files:
        if needle in p.name.lower():
            return p
    return None


def list_library_items() -> list[dict]:
    LIBRARY_DIR.mkdir(parents=True, exist_ok=True)
    audio_exts = {".mp3", ".wav", ".ogg", ".m4a", ".flac", ".aac", ".opus"}
    bookmarks = {}
    if BOOKMARKS_FILE.exists():
        try:
            bookmarks = json.loads(BOOKMARKS_FILE.read_text(encoding="utf-8"))
        except Exception:
            bookmarks = {}
    items = []
    for p in sorted(LIBRARY_DIR.iterdir()):
        if not p.is_file() or p.name.startswith("_"):
            continue
        kind = "audio" if p.suffix.lower() in audio_exts else "book"
        items.append({
            "name": p.name,
            "kind": kind,
            "size": p.stat().st_size,
            "bookmark": bookmarks.get(p.name, 0),
        })
    return items


def list_sleep_sounds() -> list[str]:
    SLEEP_SOUNDS_DIR.mkdir(parents=True, exist_ok=True)
    return sorted(p.name for p in SLEEP_SOUNDS_DIR.iterdir() if p.is_file())


# --- Safe Windows PC Remote Control ---

BUILTIN_APPS = {
    "chrome": "chrome",
    "google chrome": "chrome",
    "edge": "msedge",
    "microsoft edge": "msedge",
    "firefox": "firefox",
    "spotify": "spotify:",
    "anghami": "https://play.anghami.com",
    "vlc": "vlc",
    "notepad": "notepad.exe",
    "calculator": "calc.exe",
    "calc": "calc.exe",
    "paint": "mspaint.exe",
    "explorer": "explorer.exe",
    "file explorer": "explorer.exe",
    "terminal": "wt.exe",
    "windows terminal": "wt.exe",
    "cmd": "cmd.exe",
    "powershell": "powershell.exe",
    "vscode": "code",
    "vs code": "code",
    "visual studio code": "code",
    "task manager": "taskmgr.exe",
    "settings": "ms-settings:",
    "discord": "discord:",
    "telegram": "tg:",
    "whatsapp": "whatsapp:",
    "steam": "steam:",
}

MEDIA_VK = {
    "play_pause": 0xB3,
    "next": 0xB0,
    "previous": 0xB1,
    "stop": 0xB2,
    "volume_mute": 0xAD,
    "mute": 0xAD,
    "volume_down": 0xAE,
    "volume_up": 0xAF,
}


def find_start_menu_shortcut(app_name: str) -> str | None:
    needle = app_name.strip().lower()
    if not needle:
        return None
    roots = [
        Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "Microsoft/Windows/Start Menu/Programs",
        Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs",
    ]
    best = None
    for root in roots:
        if not root.exists():
            continue
        for lnk in root.rglob("*.lnk"):
            stem = lnk.stem.lower()
            if stem == needle:
                return str(lnk)
            if needle in stem and best is None:
                best = str(lnk)
    return best


def handle_pc_command(cmd: dict) -> dict:
    action = str(cmd.get("action", "")).strip().lower()

    if action == "open_url":
        url = str(cmd.get("url", "")).strip()
        if not url:
            return {"ok": False, "error": "Missing url"}
        if "://" not in url and not url.startswith("spotify:"):
            url = "https://" + url
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https", "spotify"):
            return {"ok": False, "error": f"Blocked URL scheme: {parsed.scheme}"}
        if parsed.scheme == "spotify":
            os.startfile(url)
        else:
            webbrowser.open(url)
        return {"ok": True, "message": f"Opened {url}"}

    if action == "web_search":
        import concurrent.futures
        import html as _html

        query = str(cmd.get("query", "")).strip()
        engine = str(cmd.get("engine", "google")).strip().lower()
        if not query:
            return {"ok": False, "error": "Missing query"}

        # Auto-detect social platform if LLM passed engine='google' with 'instagram ...', 'facebook ...', etc.
        q_low = query.lower()
        social_prefixes = {
            "instagram": ("instagram", "ig"),
            "facebook": ("facebook", "fb"),
            "tiktok": ("tiktok",),
            "x": ("twitter", "x.com"),
            "reddit": ("reddit",),
            "linkedin": ("linkedin",),
        }
        cleaned_query = query
        if engine in ("google", "bing", ""):
            for plat, aliases in social_prefixes.items():
                for al in aliases:
                    if q_low.startswith(al + " ") or q_low.endswith(" " + al) or f"on {al}" in q_low:
                        engine = plat
                        cleaned_query = re.sub(rf"\b(on\s+)?{re.escape(al)}\b", "", query, flags=re.I).strip() or query
                        break
                if engine == plat:
                    break

        q = urllib.parse.quote_plus(cleaned_query)
        q_raw = urllib.parse.quote(cleaned_query.lstrip("@"))

        # Social & platform direct launchers (open in user's logged-in browser)
        social_urls = {
            "instagram": f"https://www.instagram.com/{q_raw}/" if (" " not in cleaned_query and cleaned_query.startswith("@")) else f"https://www.instagram.com/explore/search/keyword/?q={q}",
            "ig": f"https://www.instagram.com/{q_raw}/" if (" " not in cleaned_query and cleaned_query.startswith("@")) else f"https://www.instagram.com/explore/search/keyword/?q={q}",
            "facebook": f"https://www.facebook.com/search/top/?q={q}",
            "fb": f"https://www.facebook.com/search/top/?q={q}",
            "tiktok": f"https://www.tiktok.com/search?q={q}",
            "x": f"https://x.com/search?q={q}",
            "twitter": f"https://x.com/search?q={q}",
            "reddit": f"https://www.reddit.com/search/?q={q}",
            "linkedin": f"https://www.linkedin.com/search/results/all/?keywords={q}",
            "youtube": f"https://www.youtube.com/results?search_query={q}",
            "github": f"https://github.com/search?q={q}",
        }
        if engine in social_urls:
            url = social_urls[engine]
            webbrowser.open(url)
            return {"ok": True, "url": url, "message": f"Opened {engine} for '{cleaned_query}'"}

        # Parallel live web search (<1.7s deadline so ESP32 2s socket timeout never fires)
        def _fetch_ddg_ia():
            req = urllib.request.Request(
                f"https://api.duckduckgo.com/?q={q}&format=json&no_html=1&skip_disambig=1",
                headers={"User-Agent": "Hala-Companion/1.0"},
            )
            with urllib.request.urlopen(req, timeout=1.65) as resp:
                ia = json.loads(resp.read().decode("utf-8", errors="ignore"))
            return str(ia.get("AbstractText") or ia.get("Answer") or "").strip()[:260]

        def _fetch_ddg_lite():
            req = urllib.request.Request(
                "https://lite.duckduckgo.com/lite/",
                data=f"q={q}".encode("utf-8"),
                headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                    "Content-Type": "application/x-www-form-urlencoded",
                },
            )
            with urllib.request.urlopen(req, timeout=1.65) as resp:
                html_txt = resp.read().decode("utf-8", errors="ignore")
            links = re.findall(
                r'<a[^>]+href=["\']([^"\']+)["\'][^>]*class=["\']result-link["\'][^>]*>(.*?)</a>',
                html_txt,
                flags=re.S,
            )
            if not links:
                links = re.findall(
                    r'<a[^>]+class=["\']result-link["\'][^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>',
                    html_txt,
                    flags=re.S,
                )
            snips = re.findall(
                r'class=["\']result-snippet["\'][^>]*>(.*?)</td>',
                html_txt,
                flags=re.S,
            )
            out = []
            for idx, (href, title_raw) in enumerate(links[:3]):
                title = re.sub(r"<[^>]+>", "", _html.unescape(title_raw)).strip()[:85]
                snippet = re.sub(r"<[^>]+>", "", _html.unescape(snips[idx])).strip()[:130] if idx < len(snips) else ""
                if "uddg=" in href:
                    qs_h = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
                    href = qs_h.get("uddg", [href])[0]
                if title:
                    out.append({"title": title, "url": href[:120], "snippet": snippet})
            return out

        def _fetch_wiki():
            req = urllib.request.Request(
                f"https://en.wikipedia.org/w/api.php?action=query&list=search&srsearch={q}&format=json&srlimit=2",
                headers={"User-Agent": "Hala-Companion/1.0"},
            )
            with urllib.request.urlopen(req, timeout=1.65) as resp:
                wj = json.loads(resp.read().decode("utf-8", errors="ignore"))
            hits = (wj.get("query") or {}).get("search") or []
            if not hits:
                return ""
            top = hits[0]
            snip = re.sub(r"<[^>]+>", "", _html.unescape(str(top.get("snippet") or ""))).strip()
            return f"{top.get('title', '')}: {snip}"[:260]

        abstract = ""
        results = []
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=3)
        f_ia = pool.submit(_fetch_ddg_ia)
        f_lite = pool.submit(_fetch_ddg_lite)
        f_wiki = pool.submit(_fetch_wiki)
        done, _ = concurrent.futures.wait([f_ia, f_lite, f_wiki], timeout=1.7)
        pool.shutdown(wait=False, cancel_futures=True)
        if f_ia in done:
            try:
                abstract = f_ia.result() or ""
            except Exception:
                pass
        if not abstract and f_wiki in done:
            try:
                abstract = f_wiki.result() or ""
            except Exception:
                pass
        if f_lite in done:
            try:
                results = f_lite.result() or []
            except Exception:
                pass

        if engine in ("bing", "google_open", "browser"):
            url = f"https://www.bing.com/search?q={q}" if engine == "bing" else f"https://www.google.com/search?q={q}"
            webbrowser.open(url)
        return {
            "ok": True,
            "query": cleaned_query,
            "summary": abstract,
            "results": results,
        }

    if action == "open_app":
        app = str(cmd.get("app", "")).strip()
        key = app.lower()
        target = BUILTIN_APPS.get(key)
        if not target and sys.platform == "win32":
            target = find_start_menu_shortcut(key)
        if not target:
            return {"ok": False, "error": f"App '{app}' not found in built-in apps or Start Menu"}
        try:
            os.startfile(target)
            return {"ok": True, "message": f"Launched {app}"}
        except OSError as exc:
            return {"ok": False, "error": str(exc)}

    if action == "play_music":
        query = str(cmd.get("query", "")).strip()
        app = str(cmd.get("app", "youtube")).strip().lower()
        if not query:
            return {"ok": False, "error": "Missing music query"}
        if app == "anghami":
            url = f"https://play.anghami.com/search/{urllib.parse.quote(query)}"
            webbrowser.open(url)
            return {"ok": True, "message": f"Opened Anghami search for '{query}'"}
        if app == "spotify":
            uri = f"spotify:search:{urllib.parse.quote(query)}"
            try:
                os.startfile(uri)
                return {"ok": True, "message": f"Opened Spotify search for '{query}'"}
            except OSError as exc:
                return {"ok": False, "error": str(exc)}

        def _async_play_music() -> None:
            # Check in-memory 30-min cache first for instant replay
            cache = getattr(handle_pc_command, "_song_cache", None)
            if cache is None:
                cache = {}
                handle_pc_command._song_cache = cache
            ck = query.lower()
            cached_hit = cache.get(ck)
            if cached_hit and (time.monotonic() - cached_hit[2]) < 1800:
                stream_url, title, _, abr = cached_hit
                with RADIO_LOCK:
                    RADIO_STATE["playing"] = True
                    RADIO_STATE["name"] = title
                    RADIO_STATE["url"] = stream_url
                    RADIO_STATE["country"] = "YouTube"
                    RADIO_STATE["bitrate"] = abr
                    RADIO_STATE["seq"] += 1
                start_local_radio_proc(stream_url)
                return

            # Try direct online audio stream via yt-dlp (plays in Hala Hub / PC speakers)
            class _QuietYdlLogger:
                def debug(self, msg): pass
                def warning(self, msg): pass
                def error(self, msg): pass

            cookie_candidates = [
                Path(sys.executable).resolve().parent / "cookies.txt",
                Path(__file__).resolve().parent / "cookies.txt",
            ]
            cookie_file = next((str(p) for p in cookie_candidates if p.is_file()), None)

            def _try_ytdlp(extra_opts: dict) -> bool:
                import yt_dlp
                ydl_opts = {
                    "quiet": True,
                    "no_warnings": True,
                    "noplaylist": True,
                    "format": "bestaudio[ext=m4a]/bestaudio[ext=mp3]/bestaudio/best",
                    "default_search": "ytsearch1",
                    "extract_flat": False,
                    "socket_timeout": 5,
                    "logger": _QuietYdlLogger(),
                    **extra_opts,
                }
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    info = ydl.extract_info(f"ytsearch1:{query}", download=False)
                    entry = info["entries"][0] if isinstance(info, dict) and info.get("entries") else info
                    stream_url = str((entry or {}).get("url") or "").strip()
                    title = str((entry or {}).get("title") or query).strip()[:60]
                    abr = int((entry or {}).get("abr") or 128)
                    if stream_url.startswith(("http://", "https://")):
                        cache[ck] = (stream_url, title, time.monotonic(), abr)
                        with RADIO_LOCK:
                            RADIO_STATE["playing"] = True
                            RADIO_STATE["name"] = title
                            RADIO_STATE["url"] = stream_url
                            RADIO_STATE["country"] = "YouTube"
                            RADIO_STATE["bitrate"] = abr
                            RADIO_STATE["seq"] += 1
                        start_local_radio_proc(stream_url)
                        return True
                return False

            attempts = []
            if cookie_file:
                attempts.append({"cookiefile": cookie_file})
            attempts.append({})
            attempts.append({"cookiesfrombrowser": ("firefox",)})
            for extra in attempts:
                try:
                    if _try_ytdlp(extra):
                        return
                except Exception:
                    continue

            # Fallback: extract first YouTube videoId directly and open watch URL to auto-play
            q = urllib.parse.quote_plus(query)
            try:
                req = urllib.request.Request(
                    f"https://www.youtube.com/results?search_query={q}",
                    headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
                )
                with urllib.request.urlopen(req, timeout=6) as resp:
                    html_txt = resp.read().decode("utf-8", errors="ignore")
                m = re.search(r'"videoId":"([a-zA-Z0-9_-]{11})"', html_txt)
                if m:
                    webbrowser.open(f"https://www.youtube.com/watch?v={m.group(1)}")
                    return
            except Exception:
                pass

            url = f"https://music.youtube.com/search?q={q}" if app in ("youtube_music", "ytmusic", "yt music") else f"https://www.youtube.com/results?search_query={q}"
            webbrowser.open(url)

        threading.Thread(target=_async_play_music, daemon=True).start()
        return {"ok": True, "playing": True, "message": f"Finding and playing '{query}' now."}

    if action == "library_list":
        return {"ok": True, "items": list_library_items()[:30]}

    if action == "library_read":
        name = str(cmd.get("name", ""))
        req_page = int(cmd.get("page", 0))
        num_pages = max(1, min(5, int(cmd.get("num_pages", 3))))
        search = str(cmd.get("search", "")).strip()
        p = resolve_library_file(name)
        if not p:
            return {"ok": False, "error": f"File '{name}' not found in Hala Library"}
        text = read_document_text(p)
        total_pages = max(1, (len(text) + PAGE_CHARS - 1) // PAGE_CHARS)

        bookmarks = {}
        if BOOKMARKS_FILE.exists():
            try:
                bookmarks = json.loads(BOOKMARKS_FILE.read_text(encoding="utf-8"))
            except Exception:
                bookmarks = {}

        if search:
            idx = text.lower().find(search.lower())
            page = (idx // PAGE_CHARS) + 1 if idx >= 0 else 1
        elif req_page <= 0:
            page = min(total_pages, int(bookmarks.get(p.name, 0)) + 1)
        else:
            page = min(req_page, total_pages)

        end_page = min(total_pages, page + num_pages - 1)
        start = (page - 1) * PAGE_CHARS
        end = end_page * PAGE_CHARS

        bookmarks[p.name] = end_page
        try:
            BOOKMARKS_FILE.write_text(json.dumps(bookmarks, indent=2), encoding="utf-8")
        except Exception:
            pass

        res = {
            "ok": True,
            "name": p.name,
            "page": page,
            "end_page": end_page,
            "total_pages": total_pages,
            "has_more": end_page < total_pages,
            "next_page": (end_page + 1) if end_page < total_pages else None,
            "instruction": (
                "Read this text aloud continuously. Do NOT stop to ask the user for confirmation "
                "or permission to continue. If has_more is true, immediately call library_read "
                "with page=next_page to keep reading seamlessly until the end or until stopped. "
                "Only when has_more is false (the entire book/file is finished), briefly let the "
                "user know you finished and ask a short follow-up question (e.g., if they want "
                "another book or anything else) so the conversation stays open."
            ),
            "content": text[start:end],
        }
        with SLEEP_LOCK:
            if SLEEP_STATE["mode"] != "off":
                res["style_hint"] = (
                    "Sleep mode is active: read this calmly and gently in a soothing, "
                    "relaxed bedtime tone at a slightly slower pace."
                )
        return res

    if action == "library_play":
        name = str(cmd.get("name", ""))
        p = resolve_library_file(name)
        if not p:
            return {"ok": False, "error": f"Audio '{name}' not found in Hala Library"}
        if sys.platform == "win32":
            os.startfile(str(p))
        return {"ok": True, "message": f"Playing {p.name}"}

    if action == "read_webpage":
        url = str(cmd.get("url", "")).strip()
        page = max(1, int(cmd.get("page", 1)))
        if not url:
            return {"ok": False, "error": "Missing url"}
        try:
            text = fetch_webpage_text(url)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        total_pages = max(1, (len(text) + PAGE_CHARS - 1) // PAGE_CHARS)
        page = min(page, total_pages)
        start = (page - 1) * PAGE_CHARS
        has_more = page < total_pages
        return {
            "ok": True,
            "page": page,
            "total_pages": total_pages,
            "has_more": has_more,
            "next_page": (page + 1) if has_more else None,
            "instruction": (
                "Read this webpage aloud continuously. If has_more is true, immediately call "
                "read_webpage with page=next_page without asking for confirmation. When "
                "has_more is false, briefly let the user know you finished and ask if they want anything else."
            ),
            "content": text[start:start + PAGE_CHARS],
        }

    if action == "ask_qwen":
        prompt = str(cmd.get("prompt", "")).strip()
        if not prompt:
            return {"ok": False, "error": "Missing prompt"}
        cfg_file = LIBRARY_DIR / "_qwen_config.json"
        base_url = "https://tidy-pigs-add.loca.lt/v1"
        model_name = "qwen2.5:32b"
        if cfg_file.is_file():
            try:
                cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
                base_url = str(cfg.get("base_url") or base_url).rstrip("/")
                model_name = str(cfg.get("model") or model_name)
            except Exception:
                pass
        payload = json.dumps({
            "model": model_name,
            "messages": [
                {"role": "system", "content": "Be concise, clear, and easy to read aloud."},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.6,
        }).encode("utf-8")
        req = urllib.request.Request(
            f"{base_url}/chat/completions",
            data=payload,
            headers={
                "Content-Type": "application/json",
                "bypass-tunnel-reminder": "true",
                "User-Agent": "Hala-Companion/1.0",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            answer = data["choices"][0]["message"]["content"].strip()
            return {"ok": True, "model": model_name, "answer": answer}
        except Exception as exc:
            return {"ok": False, "error": f"Qwen request failed: {exc}"}

    if action == "prayer_times":
        city = str(cmd.get("city", "")).strip()
        country = str(cmd.get("country", "")).strip()
        try:
            return fetch_prayer_times(city, country)
        except Exception as exc:
            return {"ok": False, "error": f"Prayer times lookup failed: {exc}"}

    if action == "azkar_mode":
        mode = str(cmd.get("mode", "auto")).strip().lower()
        if mode in ("off", "stop", "0", "none"):
            AZKAR_STATE["mode"] = "off"
            return {"ok": True, "mode": "off", "message": "Azkar mode turned off."}
        if mode == "auto" or mode not in AZKAR_TEXTS:
            hr = time.localtime().tm_hour
            if 4 <= hr < 15:
                mode = "morning"
            elif 15 <= hr < 22:
                mode = "evening"
            else:
                mode = "sleep"
        AZKAR_STATE["mode"] = mode
        return {
            "ok": True,
            "mode": mode,
            "azkar": AZKAR_TEXTS[mode],
            "instruction": (
                f"Azkar mode ({mode}) is now ON. Recite these {mode} Azkar calmly and clearly "
                "one by one with their counts, pausing gently between each dhikr."
            ),
        }

    if action == "radio":
        ctrl = str(cmd.get("control", "status")).strip().lower()
        query = str(cmd.get("query", "")).strip()
        if ctrl == "stop":
            stop_local_radio_proc()
            with RADIO_LOCK:
                RADIO_STATE["playing"] = False
                RADIO_STATE["seq"] += 1
            return {"ok": True, "playing": False, "message": "Radio stopped."}
        if ctrl == "status":
            with RADIO_LOCK:
                return {"ok": True, **RADIO_STATE}
        if ctrl == "search":
            if not query:
                return {"ok": False, "error": "Missing radio search query"}
            stations = search_radio_stations(query)
            return {"ok": bool(stations), "stations": stations, "count": len(stations)}
        if ctrl == "play":
            if not query:
                return {"ok": False, "error": "Missing radio query or station name"}
            stations = search_radio_stations(query)
            if not stations:
                return {"ok": False, "error": f"No live radio stream found for '{query}'"}
            st = stations[0]
            with RADIO_LOCK:
                RADIO_STATE["playing"] = True
                RADIO_STATE["name"] = st["name"]
                RADIO_STATE["url"] = st["url"]
                RADIO_STATE["country"] = st["country"]
                RADIO_STATE["bitrate"] = st["bitrate"]
                RADIO_STATE["seq"] += 1
            start_local_radio_proc(st["url"])
            return {
                "ok": True,
                "playing": True,
                "station": st["name"],
                "country": st["country"],
                "bitrate": st["bitrate"],
                "message": f"Streaming {st['name']} now. Press BOOT button anytime to stop.",
            }
        return {"ok": False, "error": f"Unknown radio control: {ctrl}"}

    if action == "voice_fx":
        vfx = str(cmd.get("voice_fx", "")).strip().lower()
        fx_mix = int(cmd.get("fx_mix", -1))
        voice_pace = int(cmd.get("voice_pace", -1))
        sleep_vol = int(cmd.get("sleep_vol", -1))
        tone_hz = int(cmd.get("tone_hz", -1))
        with SLEEP_LOCK:
            if vfx in ("normal", "calm", "radio", "telephone", "dreamy", "lofi"):
                SLEEP_STATE["voice_fx"] = vfx
            if 0 <= fx_mix <= 100:
                SLEEP_STATE["fx_mix"] = fx_mix
            if 75 <= voice_pace <= 115:
                SLEEP_STATE["pace"] = round(voice_pace / 100.0, 2)
            if 0 <= sleep_vol <= 100:
                SLEEP_STATE["sleep_vol"] = sleep_vol
            if 180 <= tone_hz <= 3500:
                SLEEP_STATE["tone_hz"] = tone_hz
            SLEEP_STATE["fx_seq"] += 1
            snap = {
                "voice_fx": SLEEP_STATE["voice_fx"],
                "fx_mix": SLEEP_STATE["fx_mix"],
                "pace": SLEEP_STATE["pace"],
                "sleep_vol": SLEEP_STATE["sleep_vol"],
                "tone_hz": SLEEP_STATE["tone_hz"],
            }
        return {"ok": True, "fx": snap}

    if action == "sleep_mode":
        mode = str(cmd.get("mode", "1")).strip().lower()
        minutes = max(0, int(cmd.get("minutes", 30)))
        voice_fx = str(cmd.get("voice_fx", "")).strip().lower()
        with SLEEP_LOCK:
            if mode in ("off", "stop", "0", "none"):
                SLEEP_STATE["mode"] = "off"
                SLEEP_STATE["until"] = 0.0
                return {"ok": True, "message": "Sleep mode stopped"}
            if mode == "custom" and not SLEEP_CUSTOM_FILE.exists() and not list_sleep_sounds():
                return {"ok": False, "error": "No custom sleep sound uploaded yet. Upload an audio file or use modes 1-6."}
            SLEEP_STATE["mode"] = mode
            SLEEP_STATE["until"] = (time.monotonic() + minutes * 60.0) if minutes > 0 else 0.0
            if voice_fx in ("normal", "calm", "radio", "telephone"):
                SLEEP_STATE["voice_fx"] = voice_fx
        return {
            "ok": True,
            "message": f"Sleep mode {mode} started ({minutes} min)",
            "style_hint": "Sleep mode is now ON. Speak in a calm, soft, soothing voice at a slightly slower pace, and you can read books from the library while the background sound plays.",
        }

    if action == "clipboard":
        ctrl = str(cmd.get("control", "")).strip().lower()
        if ctrl == "get":
            res = subprocess.run(["powershell", "-NoProfile", "-Command", "Get-Clipboard"], capture_output=True, text=True, timeout=5)
            return {"ok": True, "text": res.stdout.strip()[:1000]}
        if ctrl == "set":
            subprocess.run(["powershell", "-NoProfile", "-Command", "Set-Clipboard -Value $input"], input=str(cmd.get("text", "")), text=True, timeout=5)
            return {"ok": True, "message": "Copied to clipboard"}
        return {"ok": False, "error": f"Unknown clipboard action: {ctrl}"}

    if action == "save_note":
        title = str(cmd.get("title", "Note")).strip() or "Note"
        content = str(cmd.get("content", "")).strip()
        notes_dir = Path.home() / "Documents" / "Hala-Notes"
        notes_dir.mkdir(parents=True, exist_ok=True)
        safe = "".join(c if c.isalnum() or c in (" ", "-", "_") else "_" for c in title).strip()[:40] or "note"
        path = notes_dir / f"{time.strftime('%Y%m%d-%H%M%S')}_{safe}.md"
        path.write_text(f"# {title}\n\n{content}\n", encoding="utf-8")
        return {"ok": True, "path": str(path)}

    if action == "media_control":
        ctrl = str(cmd.get("control", "")).strip().lower()
        vk = MEDIA_VK.get(ctrl)
        if vk is None:
            return {"ok": False, "error": f"Unknown media control: {ctrl}"}
        press_combo([vk] * (4 if ctrl in ("volume_up", "volume_down") else 1))
        return {"ok": True, "message": f"Executed media control: {ctrl}"}

    if action == "system_action":
        ctrl = str(cmd.get("control", "")).strip().lower()
        if ctrl == "lock" and sys.platform == "win32":
            ctypes.windll.user32.LockWorkStation()
            return {"ok": True, "message": "Locked workstation"}
        if ctrl == "minimize_all" and sys.platform == "win32":
            press_combo([0x5B, 0x44])
            return {"ok": True, "message": "Minimized all windows"}
        if ctrl == "task_manager" and sys.platform == "win32":
            os.startfile("taskmgr.exe")
            return {"ok": True, "message": "Opened Task Manager"}
        if ctrl == "screenshot" and sys.platform == "win32":
            press_combo([0x5B, 0x10, 0x53])
            return {"ok": True, "message": "Opened Windows Snipping overlay"}
        return {"ok": False, "error": f"Unknown system action: {ctrl}"}

    if action == "window_control":
        return handle_window_control(cmd)
    if action == "mouse":
        return handle_mouse(cmd)
    if action == "keyboard":
        return handle_keyboard(cmd)
    return {"ok": False, "error": f"Unknown action: {action}"}


# --- Window, Mouse & Keyboard Win32 Helpers ---

VK_MAP = {
    "enter": 0x0D, "return": 0x0D, "space": 0x20, "tab": 0x09,
    "escape": 0x1B, "esc": 0x1B, "backspace": 0x08, "delete": 0x2E, "del": 0x2E,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
    "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22,
    "ctrl": 0x11, "control": 0x11, "alt": 0x12, "shift": 0x10,
    "win": 0x5B, "windows": 0x5B, "super": 0x5B,
    "f1": 0x70, "f2": 0x71, "f3": 0x72, "f4": 0x73, "f5": 0x74, "f6": 0x75,
    "f7": 0x76, "f8": 0x77, "f9": 0x78, "f10": 0x79, "f11": 0x7A, "f12": 0x7B,
}


def press_combo(vks: list[int]) -> None:
    if sys.platform != "win32" or not vks:
        return
    user32 = ctypes.windll.user32
    KEYEVENTF_KEYUP = 0x0002
    for vk in vks:
        user32.keybd_event(vk, 0, 0, 0)
    time.sleep(0.02)
    for vk in reversed(vks):
        user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class INPUT(ctypes.Structure):
    class _U(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT)]
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _U)]


def type_unicode_text(text: str) -> None:
    if sys.platform != "win32" or not text:
        return
    user32 = ctypes.windll.user32
    events = []
    for ch in text:
        code = ord(ch)
        events.append(INPUT(type=1, ki=KEYBDINPUT(0, code, 0x0004, 0, 0)))
        events.append(INPUT(type=1, ki=KEYBDINPUT(0, code, 0x0006, 0, 0)))
    arr = (INPUT * len(events))(*events)
    user32.SendInput(len(events), arr, ctypes.sizeof(INPUT))


def enum_visible_windows() -> list[tuple[int, str]]:
    if sys.platform != "win32":
        return []
    user32 = ctypes.windll.user32
    result: list[tuple[int, str]] = []
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def cb(hwnd, lparam):
        if user32.IsWindowVisible(hwnd):
            length = user32.GetWindowTextLengthW(hwnd)
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                title = buf.value.strip()
                if title and title not in ("Program Manager", "Windows Input Experience"):
                    result.append((hwnd, title))
        return True

    user32.EnumWindows(WNDENUMPROC(cb), 0)
    return result


def resolve_window(title_query: str) -> tuple[int | None, str]:
    user32 = ctypes.windll.user32
    if not title_query:
        hwnd = user32.GetForegroundWindow()
        length = user32.GetWindowTextLengthW(hwnd)
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        return hwnd, buf.value
    needle = title_query.lower()
    for hwnd, title in enum_visible_windows():
        if needle in title.lower():
            return hwnd, title
    return None, ""


def handle_window_control(cmd: dict) -> dict:
    if sys.platform != "win32":
        return {"ok": False, "error": "Windows only"}
    user32 = ctypes.windll.user32
    ctrl = str(cmd.get("control", "")).strip().lower()
    title_q = str(cmd.get("title", "")).strip()
    if ctrl == "list":
        return {"ok": True, "windows": [t for _, t in enum_visible_windows()[:20]]}
    if ctrl == "switch":
        press_combo([0x12, 0x09])
        return {"ok": True, "message": "Switched window (Alt+Tab)"}
    hwnd, title = resolve_window(title_q)
    if not hwnd:
        return {"ok": False, "error": f"Window not found: '{title_q}'"}
    if ctrl in ("focus", "restore"):
        user32.ShowWindow(hwnd, 9)
        user32.SetForegroundWindow(hwnd)
        return {"ok": True, "message": f"Focused '{title}'"}
    if ctrl == "maximize":
        user32.ShowWindow(hwnd, 3)
        user32.SetForegroundWindow(hwnd)
        return {"ok": True, "message": f"Maximized '{title}'"}
    if ctrl == "minimize":
        user32.ShowWindow(hwnd, 6)
        return {"ok": True, "message": f"Minimized '{title}'"}
    if ctrl == "close":
        user32.PostMessageW(hwnd, 0x0010, 0, 0)
        return {"ok": True, "message": f"Closed '{title}'"}
    if ctrl == "fullscreen":
        user32.SetForegroundWindow(hwnd)
        press_combo([0x7A])
        return {"ok": True, "message": f"Toggled fullscreen on '{title}'"}
    if ctrl == "snap_left":
        user32.SetForegroundWindow(hwnd)
        press_combo([0x5B, 0x25])
        return {"ok": True, "message": f"Snapped '{title}' left"}
    if ctrl == "snap_right":
        user32.SetForegroundWindow(hwnd)
        press_combo([0x5B, 0x27])
        return {"ok": True, "message": f"Snapped '{title}' right"}
    return {"ok": False, "error": f"Unknown window action: {ctrl}"}


def handle_mouse(cmd: dict) -> dict:
    if sys.platform != "win32":
        return {"ok": False, "error": "Windows only"}
    user32 = ctypes.windll.user32
    ctrl = str(cmd.get("control", "")).strip().lower()
    x, y, delta = int(cmd.get("x", -1)), int(cmd.get("y", -1)), int(cmd.get("delta", 0))
    pt = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    w, h = user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
    if ctrl == "info":
        _, fg = resolve_window("")
        return {"ok": True, "width": w, "height": h, "x": pt.x, "y": pt.y, "active_window": fg}
    if ctrl == "move":
        if x < 0 or y < 0:
            return {"ok": False, "error": "move requires non-negative x and y"}
        user32.SetCursorPos(x, y)
        return {"ok": True, "x": x, "y": y}
    if ctrl == "move_by":
        nx, ny = max(0, min(w - 1, pt.x + x)), max(0, min(h - 1, pt.y + y))
        user32.SetCursorPos(nx, ny)
        return {"ok": True, "x": nx, "y": ny}
    if x >= 0 and y >= 0:
        user32.SetCursorPos(x, y)
    if ctrl == "click":
        user32.mouse_event(0x0002, 0, 0, 0, 0)
        user32.mouse_event(0x0004, 0, 0, 0, 0)
        return {"ok": True, "message": "Left clicked"}
    if ctrl == "double_click":
        for _ in range(2):
            user32.mouse_event(0x0002, 0, 0, 0, 0)
            user32.mouse_event(0x0004, 0, 0, 0, 0)
            time.sleep(0.05)
        return {"ok": True, "message": "Double clicked"}
    if ctrl == "right_click":
        user32.mouse_event(0x0008, 0, 0, 0, 0)
        user32.mouse_event(0x0010, 0, 0, 0, 0)
        return {"ok": True, "message": "Right clicked"}
    if ctrl == "scroll":
        clicks = delta if delta != 0 else -3
        user32.mouse_event(0x0800, 0, 0, clicks * 120, 0)
        return {"ok": True, "message": f"Scrolled {clicks}"}
    return {"ok": False, "error": f"Unknown mouse action: {ctrl}"}


def parse_vk(token: str) -> int | None:
    t = token.strip().lower()
    if t in VK_MAP:
        return VK_MAP[t]
    if len(t) == 1 and t.isalnum():
        return ord(t.upper())
    return None


def handle_keyboard(cmd: dict) -> dict:
    if sys.platform != "win32":
        return {"ok": False, "error": "Windows only"}
    ctrl = str(cmd.get("control", "")).strip().lower()
    text = str(cmd.get("text", ""))
    keys = str(cmd.get("keys", "")).strip()
    if ctrl == "type":
        if not text:
            return {"ok": False, "error": "Missing text"}
        type_unicode_text(text)
        return {"ok": True, "message": f"Typed {len(text)} chars"}
    if ctrl in ("press", "hotkey"):
        parts = [p for p in keys.replace("-", "+").split("+") if p.strip()]
        vks = [parse_vk(p) for p in parts]
        if not vks or any(v is None for v in vks):
            return {"ok": False, "error": f"Unknown or missing key in: {keys}"}
        press_combo([v for v in vks if v is not None])
        return {"ok": True, "message": f"Pressed {keys}"}
    return {"ok": False, "error": f"Unknown keyboard action: {ctrl}"}


HTML_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#090d16">
<title>Hala Hub • @whereishassan</title>
<style>
  :root {
    --bg: #070b14;
    --surface: rgba(15, 23, 42, 0.78);
    --surface-2: rgba(30, 41, 59, 0.65);
    --border: rgba(148, 163, 184, 0.14);
    --border-accent: rgba(56, 189, 248, 0.35);
    --text: #f8fafc;
    --muted: #94a3b8;
    --cyan: #38bdf8;
    --violet: #8b5cf6;
    --pink: #ec4899;
    --green: #34d399;
    --radius: 20px;
  }
  * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
  html { scroll-behavior: smooth; }
  body {
    font-family: 'Inter', ui-sans-serif, system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
    background:
      radial-gradient(900px 500px at 10% -10%, rgba(56, 189, 248, 0.14), transparent 60%),
      radial-gradient(800px 500px at 90% 0%, rgba(139, 92, 246, 0.16), transparent 60%),
      var(--bg);
    color: var(--text);
    margin: 0;
    padding: 0 1rem 5.5rem;
    min-height: 100dvh;
    line-height: 1.45;
  }
  .topbar {
    position: sticky; top: 0; z-index: 30;
    margin: 0 -1rem 1.15rem; padding: .75rem 1.25rem;
    background: rgba(7, 11, 20, 0.82); backdrop-filter: blur(18px);
    border-bottom: 1px solid var(--border);
  }
  .topbar-inner {
    max-width: 1120px; margin: 0 auto;
    display: flex; align-items: center; justify-content: space-between; gap: .75rem; flex-wrap: wrap;
  }
  .brand { display: flex; align-items: center; gap: .65rem; }
  .orb {
    width: 34px; height: 34px; border-radius: 11px;
    background: linear-gradient(135deg, var(--cyan), var(--violet), var(--pink));
    display: grid; place-items: center; font-weight: 800; font-size: .95rem; color: #020617;
    box-shadow: 0 0 20px rgba(56, 189, 248, 0.35);
  }
  .brand-title { font-weight: 800; font-size: 1.05rem; letter-spacing: -.01em; }
  .brand-sub { font-size: .74rem; color: var(--muted); }
  .top-pills { display: flex; align-items: center; gap: .5rem; flex-wrap: wrap; }
  .chip {
    display: inline-flex; align-items: center; gap: .4rem;
    padding: .34rem .72rem; border-radius: 999px; font-size: .75rem; font-weight: 600;
    background: var(--surface-2); border: 1px solid var(--border); color: #e2e8f0;
  }
  .dot { width: 7px; height: 7px; border-radius: 50%; background: var(--green); box-shadow: 0 0 8px var(--green); }
  .wrap {
    max-width: 1120px; margin: 0 auto;
    display: grid; gap: 1.1rem; grid-template-columns: repeat(12, 1fr);
  }
  .card {
    grid-column: span 6;
    background: var(--surface); backdrop-filter: blur(20px);
    border: 1px solid var(--border); border-radius: var(--radius); padding: 1.35rem;
    box-shadow: 0 18px 45px rgba(0, 0, 0, .42);
    transition: border-color .2s ease;
  }
  .card:hover { border-color: rgba(148, 163, 184, 0.26); }
  .card.wide { grid-column: span 12; }
  .card-head { display: flex; align-items: flex-start; justify-content: space-between; gap: .75rem; margin-bottom: .85rem; }
  .badge {
    display: inline-flex; align-items: center; gap: .35rem;
    padding: .24rem .7rem; border-radius: 999px; font-size: .72rem; font-weight: 700;
    background: rgba(56, 189, 248, 0.14); border: 1px solid rgba(56, 189, 248, 0.35); color: #bae6fd;
  }
  h1, h2 { margin: 0; font-weight: 800; letter-spacing: -.02em; color: #f8fafc; }
  h1 { font-size: 1.45rem; }
  h2 { font-size: 1.12rem; }
  .sub { color: var(--muted); font-size: .83rem; margin: .2rem 0 0; }
  .oled-bezel {
    background: #020617; border: 1px solid rgba(56, 189, 248, 0.25);
    border-radius: 16px; padding: .9rem 1rem .65rem; margin: .65rem 0 .9rem;
    box-shadow: inset 0 0 24px rgba(56, 189, 248, 0.08);
  }
  .face-wrap { display: flex; justify-content: center; margin-bottom: .45rem; }
  svg.face { width: 108px; height: 72px; filter: drop-shadow(0 0 14px rgba(56, 189, 248, .4)); }
  .bars { display: flex; align-items: flex-end; justify-content: center; gap: 5px; height: 28px; }
  .bar { width: 5px; height: 5px; border-radius: 4px; background: linear-gradient(180deg, var(--pink), var(--cyan)); transition: height .06s linear; }
  button {
    min-height: 40px; padding: .55rem 1rem; font-size: .86rem; font-weight: 700;
    border: 1px solid transparent; border-radius: 12px; cursor: pointer; color: #fff;
    background: linear-gradient(135deg, #2563eb, #7c3aed);
    transition: transform .08s ease, box-shadow .18s ease, opacity .15s ease;
  }
  button:hover { box-shadow: 0 6px 20px rgba(59, 130, 246, .35); }
  button:active { transform: scale(0.97); }
  button.full { width: 100%; min-height: 46px; font-size: .96rem; }
  button.active, button.danger { background: linear-gradient(135deg, #ef4444, #db2777); }
  button.sec {
    min-height: 36px; background: var(--surface-2); border-color: var(--border);
    color: #e2e8f0; font-size: .8rem; padding: .4rem .78rem; font-weight: 600;
  }
  button.sec:hover { border-color: rgba(148, 163, 184, 0.35); box-shadow: none; }
  button.sec.selected {
    background: linear-gradient(135deg, rgba(14, 165, 233, .28), rgba(139, 92, 246, .32));
    border-color: var(--cyan); color: #fff; box-shadow: 0 0 14px rgba(56, 189, 248, .25);
  }
  .row { display: flex; gap: .55rem; align-items: center; margin-top: .65rem; flex-wrap: wrap; }
  .preset-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(96px, 1fr)); gap: .45rem; margin-top: .5rem; }
  input[type=text], input[type=number], select {
    flex: 1; min-width: 120px; min-height: 40px; padding: .5rem .78rem;
    border-radius: 11px; border: 1px solid var(--border);
    background: rgba(2, 6, 23, 0.72); color: var(--text); font-size: 15px;
    outline: none; transition: border-color .15s;
  }
  input:focus, select:focus { border-color: var(--cyan); }
  input[type=range] { flex: 1; accent-color: var(--cyan); cursor: pointer; height: 6px; }
  .val-lbl { min-width: 54px; text-align: right; font-variant-numeric: tabular-nums; font-size: .78rem; color: #e2e8f0; font-weight: 600; }
  .upload-btn {
    display: inline-flex; align-items: center; gap: 6px; min-height: 40px; padding: .48rem .9rem;
    border-radius: 11px; background: var(--surface-2); border: 1px dashed var(--border-accent);
    color: #bae6fd; font-size: .82rem; font-weight: 600; cursor: pointer; transition: background .15s;
  }
  .upload-btn:hover { background: rgba(56, 189, 248, 0.14); }
  .upload-btn input { display: none; }
  .tabs { display: flex; gap: .4rem; margin-top: .7rem; flex-wrap: wrap; }
  .tune-box {
    margin-top: .75rem; padding: .75rem .9rem;
    background: rgba(2, 6, 23, 0.55); border: 1px solid var(--border); border-radius: 14px;
    display: grid; gap: .45rem;
  }
  .tune-box .row { margin-top: 0; font-size: .8rem; color: #cbd5e1; }
  .tune-box .row > span:first-child { min-width: 72px; color: var(--muted); font-weight: 600; }
  .prayer-banner {
    display: flex; align-items: center; justify-content: space-between; gap: .6rem; flex-wrap: wrap;
    padding: .65rem .85rem; margin: .65rem 0; border-radius: 13px;
    background: linear-gradient(135deg, rgba(16, 185, 129, 0.12), rgba(56, 189, 248, 0.1));
    border: 1px solid rgba(52, 211, 153, 0.28);
  }
  .list { margin-top: .75rem; max-height: 250px; overflow-y: auto; display: flex; flex-direction: column; gap: .45rem; }
  .item {
    display: flex; align-items: center; justify-content: space-between; gap: .6rem;
    background: var(--surface-2); border: 1px solid var(--border);
    padding: .58rem .8rem; border-radius: 12px; font-size: .84rem;
  }
  .item .meta { display: flex; align-items: center; gap: 8px; overflow: hidden; }
  .item-name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-weight: 600; }
  .item-actions { display: flex; gap: .35rem; flex-shrink: 0; }
  .pill { font-size: .68rem; font-weight: 700; padding: 2px 8px; border-radius: 999px; background: rgba(56, 189, 248, .15); color: var(--cyan); flex-shrink: 0; }
  .pill.audio { background: rgba(236, 72, 153, .15); color: #f472b6; }
  .preview {
    margin-top: .75rem; background: #020617; border: 1px solid var(--border); border-radius: 12px;
    padding: .85rem; font-size: .83rem; color: #cbd5e1; max-height: 170px; overflow-y: auto; white-space: pre-wrap;
  }
  .status, #status, #sleepStatus { font-size: .83rem; color: var(--green); font-weight: 600; min-height: 1.1em; }
  #status, #sleepStatus { margin-top: .65rem; }
  .mob-nav { display: none; }
  #toast {
    position: fixed; bottom: 76px; right: 16px; z-index: 50;
    background: linear-gradient(135deg, #0284c7, #7c3aed);
    color: #fff; padding: .65rem 1rem; border-radius: 12px; font-size: .84rem; font-weight: 600;
    box-shadow: 0 12px 30px rgba(0,0,0,.5); opacity: 0; pointer-events: none; transition: opacity .2s;
  }
  #toast.show { opacity: 1; }
  @media (max-width: 820px) {
    .card, .card.wide { grid-column: span 12; padding: 1.1rem; border-radius: 18px; }
    .topbar { padding: .65rem 1rem; }
    .mob-nav {
      position: fixed; bottom: 0; left: 0; right: 0; z-index: 40;
      display: grid; grid-template-columns: repeat(4, 1fr); gap: .35rem;
      padding: .5rem .75rem calc(.5rem + env(safe-area-inset-bottom));
      background: rgba(7, 11, 20, 0.92); backdrop-filter: blur(18px);
      border-top: 1px solid var(--border);
    }
    .mob-nav a {
      text-align: center; text-decoration: none; color: var(--muted);
      font-size: .74rem; font-weight: 700; padding: .45rem .25rem; border-radius: 10px;
      background: rgba(30, 41, 59, 0.45);
    }
    .mob-nav a:active { color: #fff; background: rgba(56, 189, 248, 0.2); }
  }
</style>
</head>
<body>
<header class="topbar">
  <div class="topbar-inner">
    <div class="brand">
      <div class="orb">H</div>
      <div>
        <div class="brand-title">Hala Hub</div>
        <div class="brand-sub">dev by @whereishassan &bull; 24 kHz Voice &amp; Studio</div>
      </div>
    </div>
    <div class="top-pills">
      <span class="chip"><span class="dot"></span>24 kHz Live</span>
      <span class="chip">USB + Wi-Fi</span>
    </div>
  </div>
</header>

<div class="wrap">
  <section class="card" id="sec-voice" style="text-align:center">
    <div class="card-head" style="text-align:left">
      <div>
        <h1>Hala Live Voice</h1>
        <p class="sub">Real-time 24 kHz speech stream &amp; visualizer</p>
      </div>
      <span class="badge">@whereishassan</span>
    </div>
    <div class="oled-bezel">
      <div class="face-wrap">
        <svg class="face" viewBox="0 0 120 80">
          <rect x="16" y="14" width="34" height="42" rx="11" fill="#38bdf8" id="eyeL"/>
          <rect x="70" y="14" width="34" height="42" rx="11" fill="#38bdf8" id="eyeR"/>
          <circle cx="26" cy="24" r="4" fill="#0f172a" id="pupL"/>
          <circle cx="80" cy="24" r="4" fill="#0f172a" id="pupR"/>
        </svg>
      </div>
      <div class="bars" id="bars"></div>
    </div>
    <button id="btn" class="full">Start Listening</button>
    <div class="row"><span>Volume</span><input id="vol" type="range" min="0" max="2" step="0.05" value="1"></div>
    <div id="status">Idle</div>
  </section>

  <section class="card" id="sec-sleep">
    <div class="card-head">
      <div>
        <h2>Sleep &amp; Voice FX Studio</h2>
        <p class="sub">Ambient soundscapes, live voice tone, mix % &amp; pace</p>
      </div>
    </div>
    <div class="preset-grid" id="sleepBtns">
      <button class="sec" data-mode="1" onclick="setSleep('1')">1: Rain</button>
      <button class="sec" data-mode="2" onclick="setSleep('2')">2: Ocean</button>
      <button class="sec" data-mode="3" onclick="setSleep('3')">3: Night</button>
      <button class="sec" data-mode="4" onclick="setSleep('4')">4: Fireplace</button>
      <button class="sec" data-mode="5" onclick="setSleep('5')">5: Deep Hum</button>
      <button class="sec" data-mode="6" onclick="setSleep('6')">6: Forest</button>
      <button class="sec danger" data-mode="off" onclick="setSleep('off')">Stop</button>
    </div>
    <div class="row" id="customSleepList"></div>
    <div class="tune-box">
      <div class="row"><span>Sleep Vol</span><input id="sleepVol" type="range" min="0" max="1" step="0.02" value="0.35"><span id="sleepVolLbl" class="val-lbl">35%</span></div>
      <div class="row"><span>Tone Hz</span><input id="tuneFreq" type="range" min="180" max="3500" step="20" value="1100" oninput="onTuneChange()"><span id="tuneFreqLbl" class="val-lbl">1100 Hz</span></div>
      <div class="row"><span>Voice Pace</span><input id="voicePace" type="range" min="0.75" max="1.15" step="0.01" value="0.92" oninput="onPaceChange()"><span id="voicePaceLbl" class="val-lbl">0.92x</span></div>
      <div class="row"><span>FX Mix</span><input id="voiceMix" type="range" min="0" max="1" step="0.02" value="0.85" oninput="onMixChange()"><span id="voiceMixLbl" class="val-lbl">85%</span></div>
      <div class="row"><span>Timer</span><input id="sleepMin" type="number" min="0" max="480" value="30" style="max-width:74px"><span>min</span>
        <select id="voiceFx" onchange="updateVoiceFx()" style="max-width:175px;margin-left:auto">
          <option value="radio" selected>Cozy Radio (0.92x)</option>
          <option value="telephone">Telephone (0.92x)</option>
          <option value="dreamy">Dreamy Echo (0.90x)</option>
          <option value="lofi">Lo-Fi Tape (0.90x)</option>
          <option value="calm">Calm Warm (0.92x)</option>
          <option value="normal">Normal (1.0x)</option>
        </select>
      </div>
    </div>
    <div class="row">
      <input type="text" id="sleepCustomName" placeholder="Custom sound name (optional)">
      <label class="upload-btn">+ Add Sound<input type="file" id="sleepFile" accept="audio/*" onchange="uploadSleep(this)"></label>
    </div>
    <audio id="customAudio" loop style="display:none"></audio>
    <div id="sleepStatus">Sleep Mode: Off</div>
  </section>

  <section class="card wide" id="sec-radio">
    <div class="card-head">
      <div>
        <h2>Online Radio &amp; Prayer / Azkar</h2>
        <p class="sub">Search any live radio station (press <b>BOOT</b> on ESP32 to stop) &amp; prayer schedule</p>
      </div>
    </div>
    <div class="prayer-banner">
      <div class="status" id="prayerStatus">Next Prayer: loading...</div>
      <button class="sec" id="azanBtn" onclick="toggleAzanReminder()">Azan Reminder: ON</button>
    </div>
    <div class="row">
      <input type="text" id="radioQuery" placeholder="Search radio (e.g. Quran, Cairo, Lofi, Jazz, BBC)" onkeydown="if(event.key==='Enter')searchRadio()">
      <button onclick="searchRadio()">Search</button>
      <button class="sec danger" onclick="stopRadio()">Stop</button>
    </div>
    <div class="tabs">
      <button class="sec" onclick="document.getElementById('radioQuery').value='Quran';searchRadio()">Quran</button>
      <button class="sec" onclick="document.getElementById('radioQuery').value='Cairo';searchRadio()">Cairo</button>
      <button class="sec" onclick="document.getElementById('radioQuery').value='Lofi';searchRadio()">Lofi</button>
      <button class="sec" onclick="document.getElementById('radioQuery').value='Jazz';searchRadio()">Jazz</button>
    </div>
    <div class="status" id="radioStatus" style="margin-top:.55rem">Radio: Off</div>
    <audio id="radioAudio" controls style="width:100%;margin:.5rem 0;display:none"></audio>
    <div class="list" id="radioList" style="max-height:170px"></div>
  </section>

  <section class="card wide" id="sec-library">
    <div class="card-head">
      <div>
        <h2>Hala Library</h2>
        <p class="sub">Books, PDFs, saved webpages &amp; music for Hala to read or play by voice</p>
      </div>
    </div>
    <div class="row">
      <input type="text" id="libCustomName" placeholder="Custom book/song name (optional)" style="max-width:250px">
      <label class="upload-btn">+ Upload Book / Audio<input type="file" id="libFile" accept=".txt,.md,.pdf,.html,.mp3,.wav,.ogg,.m4a" onchange="uploadLib(this)"></label>
    </div>
    <div class="row">
      <input type="text" id="urlInput" placeholder="https://example.com/article (extract &amp; save webpage)">
      <button onclick="addUrl()">Save Webpage</button>
    </div>
    <div class="tabs">
      <button class="sec selected" data-tab="all" onclick="setLibTab('all')">All</button>
      <button class="sec" data-tab="book" onclick="setLibTab('book')">Books &amp; Pages</button>
      <button class="sec" data-tab="audio" onclick="setLibTab('audio')">Music &amp; Audio</button>
    </div>
    <div class="list" id="libList"></div>
    <div class="preview" id="preview" style="display:none"></div>
    <audio id="libAudio" controls style="width:100%;margin-top:.6rem;display:none"></audio>
  </section>
</div>
<nav class="mob-nav">
  <a href="#sec-voice">Voice</a>
  <a href="#sec-sleep">Sleep FX</a>
  <a href="#sec-radio">Radio</a>
  <a href="#sec-library">Library</a>
</nav>
<div id="toast"></div>

<script>
const SAMPLE_RATE = __SAMPLE_RATE__;
const btn = document.getElementById('btn');
const vol = document.getElementById('vol');
const statusEl = document.getElementById('status');
const eyeL = document.getElementById('eyeL'), eyeR = document.getElementById('eyeR');
const pupL = document.getElementById('pupL'), pupR = document.getElementById('pupR');
const barsEl = document.getElementById('bars');
const bars = Array.from({length: 16}, () => { const d = document.createElement('div'); d.className = 'bar'; barsEl.appendChild(d); return d; });

let ctx = null, gain = null, fxIn = null, analyser = null, abortCtrl = null, running = false, scriptNode = null;
let currentFxMode = 'radio', currentPace = 1.0;
let sleepCtx = null, sleepGain = null, sleepFilter = null, sleepSrc = null, customMediaSrc = null, activeSleepMode = 'off';
let libTab = 'all', libItems = [];
// Continuous ring buffer for glitch-free WebAudio playback
const RING_CAP = 24000 * 8; // 8 seconds ring buffer
const ring = new Float32Array(RING_CAP);
let ringWrite = 0, ringRead = 0.0, ringCount = 0, ringBuffering = true;
function ringAvailable() { return ringCount - (ringRead - Math.floor(ringRead)); }
function pushPcmBytes(u8) {
  const n = (u8.length & ~1) / 2;
  const view = new DataView(u8.buffer, u8.byteOffset, n * 2);
  for (let i = 0; i < n; i++) {
    if (ringCount >= RING_CAP - 1) {
      ringRead = (ringRead + 1) % RING_CAP;
      ringCount--;
    }
    ring[ringWrite] = view.getInt16(i * 2, true) / 32768.0;
    ringWrite = (ringWrite + 1) % RING_CAP;
    ringCount++;
  }
}
const sleepVol = document.getElementById('sleepVol'), customAudio = document.getElementById('customAudio');
const tuneFreq = document.getElementById('tuneFreq');
vol.oninput = () => { if (gain) gain.gain.value = parseFloat(vol.value); };

function toast(msg) {
  const el = document.getElementById('toast');
  el.textContent = msg; el.classList.add('show');
  clearTimeout(el._t); el._t = setTimeout(() => el.classList.remove('show'), 2200);
}

function makeWarmCurve(amount) {
  const n = 256, curve = new Float32Array(n);
  for (let i = 0; i < n; i++) {
    const x = (i * 2) / n - 1;
    curve[i] = ((3 + amount) * x * 20 * (Math.PI / 180)) / (Math.PI + amount * Math.abs(x));
  }
  return curve;
}

function onPaceChange() {
  const p = parseFloat(document.getElementById('voicePace').value);
  document.getElementById('voicePaceLbl').textContent = p.toFixed(2) + 'x';
  if (activeSleepMode !== 'off' && currentFxMode !== 'normal') currentPace = p;
}

let fxNodes = [], dryGain = null, wetGain = null;
function onMixChange() {
  const m = parseFloat(document.getElementById('voiceMix').value);
  document.getElementById('voiceMixLbl').textContent = Math.round(m * 100) + '%';
  if (dryGain && wetGain) {
    dryGain.gain.value = 1.0 - m;
    wetGain.gain.value = m;
  }
}

function buildVoiceChain() {
  if (!ctx || !gain || !analyser) return;
  for (const n of fxNodes) { try { n.disconnect(); } catch {} }
  fxNodes = []; dryGain = null; wetGain = null;
  const fx = (activeSleepMode !== 'off') ? currentFxMode : 'normal';
  const paceSlider = document.getElementById('voicePace');
  const mixSlider = document.getElementById('voiceMix');
  const mix = (activeSleepMode !== 'off' && fx !== 'normal') ? parseFloat(mixSlider ? mixSlider.value : '0.85') : 0.0;
  currentPace = (activeSleepMode !== 'off' && fx !== 'normal') ? parseFloat(paceSlider ? paceSlider.value : '0.92') : 1.0;

  if (fx === 'normal') {
    fxIn = gain;
    if (scriptNode) { try { scriptNode.disconnect(); } catch {} scriptNode.connect(fxIn); }
    return;
  }

  const splitter = ctx.createGain();
  dryGain = ctx.createGain(); dryGain.gain.value = 1.0 - mix;
  wetGain = ctx.createGain(); wetGain.gain.value = mix;
  splitter.connect(dryGain); dryGain.connect(gain);
  wetGain.connect(gain);
  fxIn = splitter;
  fxNodes = [splitter, dryGain, wetGain];
  if (scriptNode) { try { scriptNode.disconnect(); } catch {} scriptNode.connect(fxIn); }

  if (fx === 'calm') {
    const lp = ctx.createBiquadFilter(); lp.type = 'lowpass'; lp.frequency.value = 2200;
    splitter.connect(lp); lp.connect(wetGain);
    fxNodes.push(lp);
  } else if (fx === 'radio' || fx === 'telephone') {
    const hp = ctx.createBiquadFilter(); hp.type = 'highpass'; hp.frequency.value = (fx === 'telephone') ? 480 : 280;
    const lp = ctx.createBiquadFilter(); lp.type = 'lowpass'; lp.frequency.value = (fx === 'telephone') ? 2600 : 3200;
    lp.Q.value = (fx === 'telephone') ? 1.8 : 1.2;
    const sh = ctx.createWaveShaper(); sh.curve = makeWarmCurve(fx === 'telephone' ? 18 : 8);
    splitter.connect(hp); hp.connect(lp); lp.connect(sh); sh.connect(wetGain);
    fxNodes.push(hp, lp, sh);
  } else if (fx === 'lofi') {
    const hp = ctx.createBiquadFilter(); hp.type = 'highpass'; hp.frequency.value = 180;
    const lp = ctx.createBiquadFilter(); lp.type = 'lowpass'; lp.frequency.value = 1900;
    const sh = ctx.createWaveShaper(); sh.curve = makeWarmCurve(14);
    splitter.connect(hp); hp.connect(lp); lp.connect(sh); sh.connect(wetGain);
    fxNodes.push(hp, lp, sh);
  } else if (fx === 'dreamy') {
    const lp = ctx.createBiquadFilter(); lp.type = 'lowpass'; lp.frequency.value = 2800;
    const dly = ctx.createDelay(1.0); dly.delayTime.value = 0.24;
    const fb = ctx.createGain(); fb.gain.value = 0.28;
    const wet = ctx.createGain(); wet.gain.value = 0.45;
    splitter.connect(lp); lp.connect(wetGain);
    lp.connect(dly); dly.connect(fb); fb.connect(dly); dly.connect(wet); wet.connect(wetGain);
    fxNodes.push(lp, dly, fb, wet);
  }
}

function animateFace() {
  const t = performance.now(), blink = (Math.floor(t / 120) % 35) === 0;
  eyeL.setAttribute('height', blink ? '5' : '42'); eyeL.setAttribute('y', blink ? '32' : '14');
  eyeR.setAttribute('height', blink ? '5' : '42'); eyeR.setAttribute('y', blink ? '32' : '14');
  pupL.setAttribute('opacity', blink ? '0' : '1'); pupR.setAttribute('opacity', blink ? '0' : '1');
  let level = 0;
  if (analyser && running) {
    const data = new Uint8Array(analyser.frequencyBinCount);
    analyser.getByteFrequencyData(data);
    for (let i = 0; i < bars.length; i++) { const v = data[i * 2] || 0; level += v; bars[i].style.height = Math.max(5, Math.round(v / 255 * 28)) + 'px'; }
    level /= bars.length * 255;
  } else { bars.forEach(b => b.style.height = '6px'); }
  const targetSleepVol = parseFloat(sleepVol.value) * (level > 0.04 ? 0.4 : 1.0);
  if (sleepGain) sleepGain.gain.value += (targetSleepVol - sleepGain.gain.value) * 0.15;
  customAudio.volume = targetSleepVol;
  const b = Math.round(level * 6);
  if (!blink) { eyeL.setAttribute('y', String(14 - b)); eyeR.setAttribute('y', String(14 - b)); pupL.setAttribute('cy', String(24 - b)); pupR.setAttribute('cy', String(24 - b)); }
  requestAnimationFrame(animateFace);
}
animateFace();

async function start() {
  running = true; btn.textContent = 'Stop Listening'; btn.classList.add('active');
  ctx = new (window.AudioContext || window.webkitAudioContext)({ sampleRate: SAMPLE_RATE });
  await ctx.resume();
  if (!sleepCtx) sleepCtx = new (window.AudioContext || window.webkitAudioContext)();
  if (sleepCtx.state === 'suspended') await sleepCtx.resume();
  gain = ctx.createGain(); gain.gain.value = parseFloat(vol.value);
  analyser = ctx.createAnalyser(); analyser.fftSize = 64;
  gain.connect(analyser); analyser.connect(ctx.destination);
  buildVoiceChain();

  // Continuous ring-buffer audio pump (zero scheduling seams/cuts)
  ringWrite = 0; ringRead = 0.0; ringCount = 0; ringBuffering = true;
  const PREBUF_SAMPLES = Math.round(SAMPLE_RATE * 0.55); // 550 ms pre-buffer
  let emptySamples = 0;
  scriptNode = ctx.createScriptProcessor(2048, 0, 1);
  scriptNode.onaudioprocess = (ev) => {
    const out = ev.outputBuffer.getChannelData(0);
    if (ringBuffering) {
      if (ringCount >= PREBUF_SAMPLES) {
        ringBuffering = false;
        emptySamples = 0;
      } else {
        out.fill(0);
        return;
      }
    }
    const pace = currentPace;
    for (let i = 0; i < out.length; i++) {
      if (ringCount < 2) {
        out[i] = 0;
        emptySamples++;
        if (emptySamples > SAMPLE_RATE * 0.8) {
          ringBuffering = true;
        }
      } else {
        emptySamples = 0;
        const idx0 = Math.floor(ringRead) % RING_CAP;
        const idx1 = (idx0 + 1) % RING_CAP;
        const frac = ringRead - Math.floor(ringRead);
        out[i] = ring[idx0] * (1 - frac) + ring[idx1] * frac;
        const prevFloor = Math.floor(ringRead);
        ringRead += pace;
        const step = Math.floor(ringRead) - prevFloor;
        if (step > 0) {
          ringCount = Math.max(0, ringCount - step);
        }
        if (ringRead >= RING_CAP) ringRead -= RING_CAP;
      }
    }
  };
  scriptNode.connect(fxIn || gain);

  abortCtrl = new AbortController(); statusEl.textContent = 'Connecting...';
  let leftover = new Uint8Array(0);
  try {
    const resp = await fetch('/stream', { signal: abortCtrl.signal });
    statusEl.textContent = 'Live • Hala';
    toast('Connected to Hala Live Voice');
    const reader = resp.body.getReader();
    while (running) {
      const { value, done } = await reader.read();
      if (done) break;
      const merged = new Uint8Array(leftover.length + value.length);
      merged.set(leftover, 0); merged.set(value, leftover.length);
      const evenLen = merged.length & ~1;
      leftover = merged.slice(evenLen);
      if (evenLen > 0) pushPcmBytes(merged.subarray(0, evenLen));
    }
  } catch (e) { if (running) statusEl.textContent = 'Disconnected: ' + e.message; }
  finally { stop(); }
}
function stop() {
  running = false;
  if (abortCtrl) { abortCtrl.abort(); abortCtrl = null; }
  if (scriptNode) { try { scriptNode.disconnect(); } catch {} scriptNode = null; }
  if (ctx) { ctx.close(); ctx = null; gain = null; analyser = null; }
  btn.textContent = 'Start Listening'; btn.classList.remove('active');
  if (statusEl.textContent.startsWith('Live') || statusEl.textContent === 'Connecting...') statusEl.textContent = 'Stopped';
}
btn.onclick = () => running ? stop() : start();

// --- Sleep Mode Audio Engine ---
const DEFAULT_FREQ = { '1': 1100, '2': 650, '3': 420, '4': 900, '5': 190, '6': 1600 };
sleepVol.oninput = () => {
  document.getElementById('sleepVolLbl').textContent = Math.round(parseFloat(sleepVol.value) * 100) + '%';
  if (sleepGain) sleepGain.gain.value = parseFloat(sleepVol.value);
  customAudio.volume = parseFloat(sleepVol.value);
};
function onTuneChange() {
  const hz = parseInt(tuneFreq.value, 10);
  document.getElementById('tuneFreqLbl').textContent = hz + ' Hz';
  if (sleepFilter) sleepFilter.frequency.value = hz;
  if (activeSleepMode !== 'off') localStorage.setItem('hala_freq_' + activeSleepMode, String(hz));
}

function highlightSleepBtn(mode) {
  document.querySelectorAll('#sleepBtns button[data-mode], #customSleepList button[data-mode]').forEach(b => {
    b.classList.toggle('selected', b.dataset.mode === mode);
  });
}

function stopLocalSleep() {
  if (sleepSrc) { try { sleepSrc.stop(); } catch {} sleepSrc = null; }
  if (sleepFilter) { try { sleepFilter.disconnect(); } catch {} sleepFilter = null; }
  if (sleepGain) { try { sleepGain.disconnect(); } catch {} sleepGain = null; }
  customAudio.pause();
  activeSleepMode = 'off';
  highlightSleepBtn('off');
  buildVoiceChain();
}

function startLocalSleep(mode, fromUser = false) {
  if (mode === activeSleepMode && !fromUser) {
    if (sleepCtx && sleepCtx.state === 'suspended') sleepCtx.resume().catch(() => {});
    return;
  }
  stopLocalSleep();
  activeSleepMode = mode;
  highlightSleepBtn(mode);
  buildVoiceChain();
  if (mode === 'off') return;
  if (!sleepCtx) sleepCtx = new (window.AudioContext || window.webkitAudioContext)();
  if (sleepCtx.state === 'suspended') sleepCtx.resume().catch(() => {});

  const savedHz = localStorage.getItem('hala_freq_' + mode);
  const hz = savedHz ? parseInt(savedHz, 10) : (DEFAULT_FREQ[mode] || 1100);
  tuneFreq.value = String(hz);
  document.getElementById('tuneFreqLbl').textContent = hz + ' Hz';

  sleepGain = sleepCtx.createGain();
  sleepGain.gain.value = parseFloat(sleepVol.value);
  sleepGain.connect(sleepCtx.destination);
  sleepFilter = sleepCtx.createBiquadFilter();
  sleepFilter.type = (mode === '1' || mode === '6') ? 'bandpass' : 'lowpass';
  sleepFilter.frequency.value = hz;
  sleepFilter.Q.value = (mode === '1' || mode === '6') ? 1.5 : 1.8;
  sleepFilter.connect(sleepGain);

  if (mode.startsWith('file:') || mode === 'custom') {
    const srcUrl = mode.startsWith('file:')
      ? ('/api/sleep/file?name=' + encodeURIComponent(mode.slice(5)) + '&t=' + Date.now())
      : ('/api/sleep/custom?' + Date.now());
    customAudio.src = srcUrl;
    customAudio.volume = 1.0;
    if (!customMediaSrc) {
      customMediaSrc = sleepCtx.createMediaElementSource(customAudio);
    }
    try { customMediaSrc.disconnect(); } catch {}
    customMediaSrc.connect(sleepFilter);
    customAudio.play().catch(() => toast('Click again to play'));
    return;
  }

  const sr = sleepCtx.sampleRate, len = sr * 4, buf = sleepCtx.createBuffer(1, len, sr), d = buf.getChannelData(0);
  let b0=0,b1=0,b2=0,b3=0,b4=0,b5=0,b6=0;
  for (let i = 0; i < len; i++) {
    const w = Math.random() * 2 - 1;
    b0 = 0.99886*b0 + w*0.0555179; b1 = 0.99332*b1 + w*0.0750759; b2 = 0.96900*b2 + w*0.1538520;
    b3 = 0.86650*b3 + w*0.3104856; b4 = 0.55000*b4 + w*0.5329522; b5 = -0.7616*b5 - w*0.0168980;
    let pink = (b0+b1+b2+b3+b4+b5+b6+w*0.5362) * 0.45; b6 = w * 0.115926;
    if (mode === '2') pink *= 0.45 + 0.55 * Math.sin(2 * Math.PI * (i / len));
    else if (mode === '4') pink = pink * 0.6 + (Math.random() < 0.002 ? (Math.random()*0.7) : 0);
    else if (mode === '6') pink = pink * 0.55 + Math.sin(2 * Math.PI * 528 * i / sr) * 0.02 * (0.5 + 0.5*Math.sin(2*Math.PI*i/len));
    d[i] = Math.max(-0.95, Math.min(0.95, pink));
  }
  sleepSrc = sleepCtx.createBufferSource(); sleepSrc.buffer = buf; sleepSrc.loop = true;
  sleepSrc.connect(sleepFilter);
  sleepSrc.start();
}

function updateVoiceFx() {
  currentFxMode = document.getElementById('voiceFx').value;
  buildVoiceChain();
  toast('Voice FX: ' + currentFxMode);
}

async function setSleep(mode) {
  if (mode === 'off') { stopLocalSleep(); toast('Sleep Mode stopped'); }
  else { startLocalSleep(mode, true); toast('Sleep Mode ' + mode + ' active'); }
  const mins = parseInt(document.getElementById('sleepMin').value || '30', 10);
  const fx = document.getElementById('voiceFx').value;
  await fetch('/api/sleep', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({mode, minutes: mins, voice_fx: fx}) });
  pollState();
}

async function uploadSleep(input) {
  const f = input.files[0]; if (!f) return;
  const custom = document.getElementById('sleepCustomName').value.trim();
  const ext = f.name.includes('.') ? f.name.slice(f.name.lastIndexOf('.')) : '.mp3';
  const targetName = custom ? (custom.includes('.') ? custom : custom + ext) : f.name;
  toast('Uploading ' + targetName + '...');
  await fetch('/api/sleep/upload', { method: 'POST', headers: {'X-Filename': encodeURIComponent(targetName)}, body: f });
  input.value = '';
  document.getElementById('sleepCustomName').value = '';
  await refreshSleepSounds();
  setSleep('file:' + targetName);
}

async function refreshSleepSounds() {
  const r = await (await fetch('/api/sleep/list')).json();
  renderSleepSounds(r.files || []);
}

function renderSleepSounds(files) {
  const box = document.getElementById('customSleepList'); box.innerHTML = '';
  for (const name of files) {
    const wrap = document.createElement('div');
    wrap.style.cssText = 'display:inline-flex;align-items:center;gap:2px;';
    const b = document.createElement('button');
    b.className = 'sec' + (activeSleepMode === ('file:' + name) ? ' selected' : '');
    b.dataset.mode = 'file:' + name;
    b.textContent = '♪ ' + name;
    b.onclick = () => setSleep('file:' + name);
    const del = document.createElement('button');
    del.className = 'sec danger';
    del.textContent = '×';
    del.title = 'Remove ' + name;
    del.onclick = async () => {
      if (activeSleepMode === ('file:' + name)) await setSleep('off');
      await fetch('/api/sleep/file?name=' + encodeURIComponent(name), { method: 'DELETE' });
      toast('Removed ' + name);
      refreshSleepSounds();
    };
    wrap.appendChild(b);
    wrap.appendChild(del);
    box.appendChild(wrap);
  }
}

let lastStateSig = '';
let lastFxSeq = 0;
let lastRadioSeq = 0;
const radioAudio = document.getElementById('radioAudio');

function applyRadioState(rad) {
  if (!rad) return;
  document.getElementById('radioStatus').textContent = rad.playing
    ? `Now Playing: ${rad.name}${rad.country ? ' (' + rad.country + ')' : ''}`
    : 'Radio: Off';
  if (rad.seq !== lastRadioSeq) {
    lastRadioSeq = rad.seq;
    if (rad.playing && rad.url) {
      radioAudio.style.display = 'block';
      radioAudio.src = '/api/radio/stream?seq=' + rad.seq;
      radioAudio.play().catch(() => {});
    } else {
      radioAudio.pause();
      radioAudio.removeAttribute('src');
      radioAudio.style.display = 'none';
    }
  }
}

async function searchRadio() {
  const q = document.getElementById('radioQuery').value.trim();
  if (!q) return;
  toast('Searching radio...');
  const r = await (await fetch('/api/radio', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({control: 'search', query: q})
  })).json();
  const list = document.getElementById('radioList');
  list.innerHTML = '';
  (r.stations || []).forEach(st => {
    const row = document.createElement('div');
    row.className = 'item';
    row.innerHTML = `<div class="item-name">${st.name} <span class="badge">${st.bitrate || '?'}k</span></div>
      <div class="item-actions"><button class="sec" onclick='playRadioStation(${JSON.stringify(st.name)})'>Stream</button></div>`;
    list.appendChild(row);
  });
  if (!r.stations || !r.stations.length) toast('No stations found');
}

async function playRadioStation(name) {
  await fetch('/api/radio', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({control: 'play', query: name})
  });
  pollState();
}

async function stopRadio() {
  await fetch('/api/radio', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({control: 'stop'})
  });
  pollState();
}

let lastPrayerAlertSeq = 0;
function playAzanChime() {
  try {
    if (!ctx) ctx = new (window.AudioContext || window.webkitAudioContext)();
    if (ctx.state === 'suspended') ctx.resume();
    const notes = [293.66, 329.63, 369.99, 440.0, 369.99, 329.63, 293.66];
    notes.forEach((f, idx) => {
      const o = ctx.createOscillator(), g = ctx.createGain();
      o.type = 'sine';
      o.frequency.value = f;
      const t0 = ctx.currentTime + idx * 0.42;
      g.gain.setValueAtTime(0.0001, t0);
      g.gain.exponentialRampToValueAtTime(0.18, t0 + 0.08);
      g.gain.exponentialRampToValueAtTime(0.0001, t0 + 0.85);
      o.connect(g); g.connect(ctx.destination);
      o.start(t0); o.stop(t0 + 0.9);
    });
  } catch {}
}

async function toggleAzanReminder() {
  await fetch('/api/prayer/toggle', { method: 'POST' });
  pollState();
}

async function pollState() {
  try {
    const r = await (await fetch('/api/state')).json();
    applyRadioState(r.radio);
    if (r.prayer) {
      const pEl = document.getElementById('prayerStatus');
      const aBtn = document.getElementById('azanBtn');
      if (pEl) {
        pEl.textContent = r.prayer.next_prayer
          ? `Next Prayer: ${r.prayer.next_prayer} at ${r.prayer.next_time} (${r.prayer.time_until})`
          : 'Next Prayer: unavailable';
      }
      if (aBtn) aBtn.textContent = 'Azan Reminder: ' + (r.prayer.enabled ? 'ON' : 'OFF');
      if (r.prayer.alert_seq && r.prayer.alert_seq !== lastPrayerAlertSeq) {
        if (lastPrayerAlertSeq !== 0) {
          toast(`Prayer Time: ${r.prayer.alert_prayer} (${r.prayer.alert_time})`);
          playAzanChime();
        }
        lastPrayerAlertSeq = r.prayer.alert_seq;
      }
    }
    document.getElementById('sleepStatus').textContent = r.sleep.mode === 'off' ? 'Sleep Mode: Off' :
      `Sleep Mode ${r.sleep.mode} active` + (r.sleep.remaining_min > 0 ? ` (${r.sleep.remaining_min} min left)` : '');
    if (r.sleep.mode !== activeSleepMode) {
      if (r.sleep.mode === 'off') stopLocalSleep(); else startLocalSleep(r.sleep.mode);
    }
    if (r.fx && r.fx.fx_seq !== lastFxSeq) {
      lastFxSeq = r.fx.fx_seq;
      const vfxEl = document.getElementById('voiceFx');
      if (vfxEl && r.fx.voice_fx) { vfxEl.value = r.fx.voice_fx; updateVoiceFx(); }
      const paceEl = document.getElementById('voicePace');
      if (paceEl && r.fx.pace != null) { paceEl.value = r.fx.pace; onPaceChange(); }
      const mixEl = document.getElementById('voiceMix');
      if (mixEl && r.fx.fx_mix != null) { mixEl.value = (r.fx.fx_mix / 100).toFixed(2); onMixChange(); }
      const svEl = document.getElementById('sleepVol');
      if (svEl && r.fx.sleep_vol != null) {
        svEl.value = (r.fx.sleep_vol / 100).toFixed(2);
        document.getElementById('sleepVolLbl').textContent = r.fx.sleep_vol + '%';
        if (sleepGain) sleepGain.gain.value = parseFloat(svEl.value);
        customAudio.volume = parseFloat(svEl.value);
      }
      const tfEl = document.getElementById('tuneFreq');
      if (tfEl && r.fx.tone_hz != null) { tfEl.value = r.fx.tone_hz; onTuneChange(); }
    }
    const sig = JSON.stringify({ lib: r.library, sl: r.sleep_files });
    if (sig !== lastStateSig) {
      lastStateSig = sig;
      if (r.library) { libItems = r.library; renderLib(); }
      if (r.sleep_files) { renderSleepSounds(r.sleep_files); }
    }
  } catch {}
}
setInterval(pollState, 800);
pollState();

// --- Hala Organized Library ---
function setLibTab(tab) {
  libTab = tab;
  document.querySelectorAll('.tabs button[data-tab]').forEach(b => b.classList.toggle('selected', b.dataset.tab === tab));
  renderLib();
}

function fmtSize(bytes) {
  if (bytes < 1024) return bytes + ' B';
  if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB';
  return (bytes / (1024 * 1024)).toFixed(1) + ' MB';
}

function renderLib() {
  const el = document.getElementById('libList'); el.innerHTML = '';
  const filtered = libItems.filter(it => libTab === 'all' || it.kind === libTab);
  if (!filtered.length) {
    el.innerHTML = '<div class="item" style="color:#94a3b8">No items in this category yet.</div>';
    return;
  }
  for (const it of filtered) {
    const row = document.createElement('div'); row.className = 'item';
    const meta = document.createElement('div'); meta.className = 'meta';
    const pill = document.createElement('span'); pill.className = 'pill' + (it.kind === 'audio' ? ' audio' : '');
    pill.textContent = it.kind === 'audio' ? 'AUDIO' : 'BOOK';
    const name = document.createElement('span'); name.className = 'name';
    name.textContent = it.name + ' (' + fmtSize(it.size) + (it.bookmark ? ', p.' + it.bookmark : '') + ')';
    meta.appendChild(pill); meta.appendChild(name);

    const acts = document.createElement('div'); acts.style.display = 'flex'; acts.style.gap = '4px';
    if (it.kind === 'audio') {
      const pb = document.createElement('button'); pb.className = 'sec'; pb.textContent = 'Play';
      pb.onclick = () => {
        const a = document.getElementById('libAudio'); a.style.display='block';
        a.src='/api/library/file?name='+encodeURIComponent(it.name); a.play();
        toast('Playing ' + it.name);
      };
      acts.appendChild(pb);
    } else {
      const rb = document.createElement('button'); rb.className = 'sec'; rb.textContent = 'Read';
      rb.onclick = async () => {
        const d = await (await fetch('/api/library/read?name=' + encodeURIComponent(it.name) + '&page=' + (it.bookmark || 1))).json();
        const pv = document.getElementById('preview'); pv.style.display = 'block';
        pv.textContent = `${d.name} (Page ${d.page}/${d.total_pages}):\n\n${d.content}`;
        toast(`Opened ${d.name} p.${d.page}`);
      };
      acts.appendChild(rb);
    }
    const rb2 = document.createElement('button'); rb2.className = 'sec'; rb2.textContent = 'Rename';
    rb2.onclick = async () => {
      const nn = prompt('New name for ' + it.name + ':', it.name);
      if (!nn || nn.trim() === it.name) return;
      await fetch('/api/library/rename', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({old_name: it.name, new_name: nn.trim()}) });
      toast('Renamed to ' + nn.trim()); refreshLib();
    };
    acts.appendChild(rb2);
    const db = document.createElement('button'); db.className = 'sec danger'; db.textContent = 'Del';
    db.onclick = async () => {
      await fetch('/api/library?name=' + encodeURIComponent(it.name), { method: 'DELETE' });
      toast('Deleted ' + it.name); refreshLib();
    };
    acts.appendChild(db); row.appendChild(meta); row.appendChild(acts); el.appendChild(row);
  }
}

async function refreshLib() {
  const r = await (await fetch('/api/library')).json();
  libItems = r.items || [];
  renderLib();
}

async function uploadLib(input) {
  const f = input.files[0]; if (!f) return;
  const custom = document.getElementById('libCustomName').value.trim();
  const ext = f.name.includes('.') ? f.name.slice(f.name.lastIndexOf('.')) : '';
  const targetName = custom ? (custom.includes('.') ? custom : custom + ext) : f.name;
  toast('Uploading ' + targetName + '...');
  await fetch('/api/library/upload', { method: 'POST', headers: {'X-Filename': encodeURIComponent(targetName)}, body: f });
  input.value = '';
  document.getElementById('libCustomName').value = '';
  toast('Added ' + targetName + ' to Hala Library');
  refreshLib();
}

async function addUrl() {
  const url = document.getElementById('urlInput').value.trim();
  if (!url) return;
  toast('Saving webpage...');
  await fetch('/api/library/add_url', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({url}) });
  document.getElementById('urlInput').value = '';
  toast('Webpage saved to Hala Library');
  refreshLib();
}
refreshLib();
</script>
</body>
</html>
"""


def main() -> None:
    parser = argparse.ArgumentParser(description="Hala TCP audio player, Hala Hub web server, and PC remote controller.")
    parser.add_argument("--esp-ip", default=None, help="ESP32 IP address (auto-discovers on LAN if omitted)")
    parser.add_argument("--port", "-p", type=int, default=8001, help="ESP32 audio TCP port (default: 8001)")
    parser.add_argument("--usb-port", default="auto", help="Native USB-CDC COM port for audio: auto (VID_303A&PID_1001), COMx, or off")
    parser.add_argument("--ctrl-port", type=int, default=8002, help="ESP32 PC-control TCP port (default: 8002)")
    parser.add_argument("--web-port", "-w", type=int, default=8080, help="Local web server port, 0 to disable (default: 8080)")
    parser.add_argument("--no-local", action="store_true", help="Disable local laptop speaker playback (web + PC control only)")
    parser.add_argument("--samplerate", "-s", type=int, default=24000, help="Sample rate Hz (default: 24000)")
    parser.add_argument("--channels", "-c", type=int, default=1, help="Channels (default: 1)")
    parser.add_argument("--buffer-ms", "-b", type=int, default=350, help="Local jitter pre-buffer in ms (default: 350)")
    args = parser.parse_args()

    bytes_per_sec = args.samplerate * args.channels * 2
    prebuffer_bytes = max(2880, int(bytes_per_sec * args.buffer_ms / 1000)) & ~1
    player = None if args.no_local else create_player(args.samplerate, args.channels)

    rx_queue: deque[bytes] = deque()
    rx_lock = threading.Lock()
    stop_event = threading.Event()
    last_rx_time = [0.0]
    discovered_ip = [args.esp_ip]
    web_clients: dict[int, deque[bytes]] = {}
    web_lock = threading.Lock()

    if args.web_port > 0:
        html_bytes = HTML_PAGE.replace("__SAMPLE_RATE__", str(args.samplerate)).encode("utf-8")

        class AudioHttpHandler(BaseHTTPRequestHandler):
            def _send_json(self, obj: dict, code: int = 200) -> None:
                body = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                if parsed.path in ("/", "/index.html"):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(html_bytes)))
                    self.end_headers()
                    self.wfile.write(html_bytes)
                elif parsed.path == "/stream":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    q: deque[bytes] = deque(maxlen=256)
                    q_id = id(q)
                    with web_lock:
                        web_clients[q_id] = q
                    try:
                        while not stop_event.is_set():
                            chunk = None
                            with web_lock:
                                if q:
                                    chunk = q.popleft()
                            if chunk is None:
                                time.sleep(0.01)
                                continue
                            self.wfile.write(chunk)
                            self.wfile.flush()
                    except OSError:
                        pass
                    finally:
                        with web_lock:
                            web_clients.pop(q_id, None)
                elif parsed.path == "/api/state":
                    with SLEEP_LOCK:
                        if SLEEP_STATE["until"] > 0 and time.monotonic() >= SLEEP_STATE["until"]:
                            SLEEP_STATE["mode"] = "off"
                            SLEEP_STATE["until"] = 0.0
                        rem = max(0, int((SLEEP_STATE["until"] - time.monotonic()) // 60)) if SLEEP_STATE["until"] > 0 else 0
                        sleep_obj = {"mode": SLEEP_STATE["mode"], "remaining_min": rem}
                        fx_obj = {
                            "voice_fx": SLEEP_STATE["voice_fx"],
                            "pace": SLEEP_STATE["pace"],
                            "fx_mix": SLEEP_STATE["fx_mix"],
                            "sleep_vol": SLEEP_STATE["sleep_vol"],
                            "tone_hz": SLEEP_STATE["tone_hz"],
                            "fx_seq": SLEEP_STATE["fx_seq"],
                        }
                    with RADIO_LOCK:
                        RADIO_STATE["last_web_poll"] = time.monotonic()
                        rad_obj = dict(RADIO_STATE)
                    with PRAYER_LOCK:
                        prayer_obj = dict(PRAYER_REMINDER)
                    self._send_json({
                        "sleep": sleep_obj,
                        "fx": fx_obj,
                        "radio": rad_obj,
                        "azkar": AZKAR_STATE,
                        "prayer": prayer_obj,
                        "library": list_library_items(),
                        "sleep_files": list_sleep_sounds(),
                    })
                elif parsed.path.startswith("/xiaozhi/ota"):
                    lan_ip = get_local_ip()
                    self._send_json({
                        "server_time": {
                            "timestamp": int(time.time() * 1000),
                            "timezone_offset": int(-time.timezone // 60),
                        },
                        "firmware": {"version": "2.6.0", "url": ""},
                        "websocket": {
                            "url": f"ws://{lan_ip}:8000",
                            "token": "hala-qwen",
                        },
                    })
                elif parsed.path == "/api/radio/stream":
                    with RADIO_LOCK:
                        stream_url = RADIO_STATE["url"] if RADIO_STATE["playing"] else ""
                    if not stream_url:
                        self.send_error(404)
                        return
                    try:
                        req = urllib.request.Request(stream_url, headers={"User-Agent": "Hala-Companion/1.0"})
                        upstream = urllib.request.urlopen(req, timeout=10)
                        ctype = upstream.headers.get("Content-Type", "audio/mpeg")
                        self.send_response(200)
                        self.send_header("Content-Type", ctype)
                        self.send_header("Cache-Control", "no-store")
                        self.end_headers()
                        while not stop_event.is_set():
                            with RADIO_LOCK:
                                still_on = RADIO_STATE["playing"] and RADIO_STATE["url"] == stream_url
                            if not still_on:
                                break
                            blk = upstream.read(8192)
                            if not blk:
                                break
                            self.wfile.write(blk)
                    except Exception:
                        pass
                elif parsed.path == "/api/library":
                    self._send_json({"ok": True, "items": list_library_items()})
                elif parsed.path == "/api/library/read":
                    name = qs.get("name", [""])[0]
                    page = int(qs.get("page", ["1"])[0])
                    self._send_json(handle_pc_command({"action": "library_read", "name": name, "page": page}))
                elif parsed.path == "/api/library/file":
                    name = qs.get("name", [""])[0]
                    p = resolve_library_file(name)
                    if not p:
                        self.send_error(404)
                        return
                    data = p.read_bytes()
                    ctype = mimetypes.guess_type(str(p))[0] or "application/octet-stream"
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                elif parsed.path == "/api/sleep/list":
                    self._send_json({"ok": True, "files": list_sleep_sounds()})
                elif parsed.path == "/api/sleep/file":
                    name = Path(qs.get("name", [""])[0]).name
                    p = SLEEP_SOUNDS_DIR / name
                    if not name or not p.is_file():
                        self.send_error(404)
                        return
                    data = p.read_bytes()
                    ctype = mimetypes.guess_type(str(p))[0] or "audio/mpeg"
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                elif parsed.path == "/api/sleep/upload":
                    raw_name = urllib.parse.unquote(self.headers.get("X-Filename", "sleep.mp3"))
                    safe_name = Path(raw_name).name or "sleep.mp3"
                    SLEEP_SOUNDS_DIR.mkdir(parents=True, exist_ok=True)
                    (SLEEP_SOUNDS_DIR / safe_name).write_bytes(body)
                    self._send_json({"ok": True, "name": safe_name})
                elif parsed.path == "/api/sleep/custom":
                    if not SLEEP_CUSTOM_FILE.exists():
                        self.send_error(404)
                        return
                    data = SLEEP_CUSTOM_FILE.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "audio/mpeg")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                else:
                    self.send_error(404)

            def do_POST(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length) if length > 0 else b""
                if parsed.path == "/api/sleep":
                    data = json.loads(body.decode("utf-8"))
                    self._send_json(handle_pc_command({"action": "sleep_mode", **data}))
                elif parsed.path == "/api/radio":
                    data = json.loads(body.decode("utf-8"))
                    self._send_json(handle_pc_command({"action": "radio", **data}))
                elif parsed.path == "/api/prayer/toggle":
                    with PRAYER_LOCK:
                        PRAYER_REMINDER["enabled"] = not PRAYER_REMINDER["enabled"]
                        en = PRAYER_REMINDER["enabled"]
                    self._send_json({"ok": True, "enabled": en})
                elif parsed.path.startswith("/xiaozhi/ota"):
                    lan_ip = get_local_ip()
                    self._send_json({
                        "server_time": {
                            "timestamp": int(time.time() * 1000),
                            "timezone_offset": int(-time.timezone // 60),
                        },
                        "firmware": {"version": "2.6.0", "url": ""},
                        "websocket": {
                            "url": f"ws://{lan_ip}:8000",
                            "token": "hala-qwen",
                        },
                    })
                elif parsed.path == "/api/sleep/list":
                    self._send_json({"ok": True, "files": list_sleep_sounds()})
                elif parsed.path == "/api/sleep/file":
                    name = Path(qs.get("name", [""])[0]).name
                    p = SLEEP_SOUNDS_DIR / name
                    if not name or not p.is_file():
                        self.send_error(404)
                        return
                    data = p.read_bytes()
                    ctype = mimetypes.guess_type(str(p))[0] or "audio/mpeg"
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                elif parsed.path == "/api/sleep/upload":
                    raw_name = urllib.parse.unquote(self.headers.get("X-Filename", "sleep.mp3"))
                    safe_name = Path(raw_name).name or "sleep.mp3"
                    SLEEP_SOUNDS_DIR.mkdir(parents=True, exist_ok=True)
                    (SLEEP_SOUNDS_DIR / safe_name).write_bytes(body)
                    self._send_json({"ok": True, "name": safe_name})
                elif parsed.path == "/api/sleep/custom":
                    LIBRARY_DIR.mkdir(parents=True, exist_ok=True)
                    SLEEP_CUSTOM_FILE.write_bytes(body)
                    self._send_json({"ok": True})
                elif parsed.path == "/api/library/upload":
                    raw_name = urllib.parse.unquote(self.headers.get("X-Filename", "upload.txt"))
                    safe_name = Path(raw_name).name
                    if not safe_name or safe_name.startswith("_"):
                        safe_name = "upload.txt"
                    LIBRARY_DIR.mkdir(parents=True, exist_ok=True)
                    (LIBRARY_DIR / safe_name).write_bytes(body)
                    self._send_json({"ok": True, "name": safe_name})
                elif parsed.path == "/api/library/rename":
                    d = json.loads(body.decode("utf-8"))
                    p = resolve_library_file(d.get("old_name", ""))
                    new_name = Path(d.get("new_name", "")).name
                    if p and new_name and not new_name.startswith("_"):
                        if "." not in new_name and p.suffix:
                            new_name += p.suffix
                        p.rename(LIBRARY_DIR / new_name)
                        self._send_json({"ok": True, "name": new_name})
                    else:
                        self._send_json({"ok": False, "error": "Invalid name"}, 400)
                elif parsed.path == "/api/library/add_url":
                    url = json.loads(body.decode("utf-8")).get("url", "").strip()
                    text = fetch_webpage_text(url)
                    host = re.sub(r"[^a-zA-Z0-9._-]", "_", urllib.parse.urlparse(url).netloc or "page")
                    fname = f"{host}_{time.strftime('%H%M%S')}.txt"
                    LIBRARY_DIR.mkdir(parents=True, exist_ok=True)
                    (LIBRARY_DIR / fname).write_text(f"URL: {url}\n\n{text}", encoding="utf-8")
                    self._send_json({"ok": True, "name": fname})
                else:
                    self.send_error(404)

            def do_DELETE(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                if parsed.path == "/api/library":
                    p = resolve_library_file(qs.get("name", [""])[0])
                    if p:
                        p.unlink(missing_ok=True)
                    self._send_json({"ok": True})
                elif parsed.path == "/api/sleep/file":
                    name = Path(qs.get("name", [""])[0]).name
                    p = SLEEP_SOUNDS_DIR / name
                    if name and p.is_file():
                        p.unlink(missing_ok=True)
                    self._send_json({"ok": True})
                else:
                    self.send_error(404)

            def log_message(self, format: str, *log_args) -> None:
                pass

        httpd = ThreadingHTTPServer(("0.0.0.0", args.web_port), AudioHttpHandler)
        httpd.daemon_threads = True
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        lan_ip = get_local_ip()
        print(f"Hala Hub ready: http://{lan_ip}:{args.web_port}/ (or http://localhost:{args.web_port}/)")
    else:
        httpd = None

    print(f"Hala bridge starting ({args.esp_ip or 'auto-discover on LAN'}, audio:{args.port}, control:{args.ctrl_port})...")
    print(f"Hala Library folder: {LIBRARY_DIR}")

    def get_target_ip() -> str | None:
        if args.esp_ip:
            return args.esp_ip
        if discovered_ip[0]:
            return discovered_ip[0]
        ip = discover_esp_ip((args.port,))
        if ip:
            discovered_ip[0] = ip
            print(f"Auto-discovered Hala ESP32 at {ip}")
        return ip

    usb_active = threading.Event()
    usb_epoch = [0]

    if sys.platform == "win32":
        _k32_cfg = ctypes.windll.kernel32
        _k32_cfg.CreateFileW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
            ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        _k32_cfg.CreateFileW.restype = wintypes.HANDLE
        _k32_cfg.CloseHandle.argtypes = [wintypes.HANDLE]
        _k32_cfg.CloseHandle.restype = wintypes.BOOL
        _k32_cfg.SetupComm.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD]
        _k32_cfg.SetupComm.restype = wintypes.BOOL
        _k32_cfg.SetCommTimeouts.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
        _k32_cfg.SetCommTimeouts.restype = wintypes.BOOL
        _k32_cfg.EscapeCommFunction.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        _k32_cfg.EscapeCommFunction.restype = wintypes.BOOL
        _k32_cfg.ReadFile.argtypes = [
            wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
            ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p,
        ]
        _k32_cfg.ReadFile.restype = wintypes.BOOL

    def find_esp_usb_port() -> str | None:
        if args.usb_port.lower() == "off":
            return None
        if args.usb_port.lower() != "auto":
            return args.usb_port
        if sys.platform != "win32":
            return None
        try:
            import winreg
            usb_root = r"SYSTEM\CurrentControlSet\Enum\USB"
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, usb_root) as root_k:
                idx_usb = 0
                while True:
                    try:
                        dev_key = winreg.EnumKey(root_k, idx_usb)
                        idx_usb += 1
                    except OSError:
                        break
                    if not dev_key.upper().startswith("VID_303A&PID_1001"):
                        continue
                    try:
                        with winreg.OpenKey(root_k, dev_key) as k:
                            i = 0
                            while True:
                                try:
                                    sub = winreg.EnumKey(k, i)
                                    i += 1
                                except OSError:
                                    break
                                try:
                                    with winreg.OpenKey(k, sub + r"\Device Parameters") as dp:
                                        port_name, _ = winreg.QueryValueEx(dp, "PortName")
                                    if port_name and str(port_name).upper().startswith("COM"):
                                        h = ctypes.windll.kernel32.CreateFileW(
                                            f"\\\\.\\{port_name}", 0x80000000, 0, None, 3, 0, None
                                        )
                                        if h != -1 and h != ctypes.c_void_p(-1).value:
                                            ctypes.windll.kernel32.CloseHandle(h)
                                            return str(port_name)
                                except OSError:
                                    pass
                    except OSError:
                        pass
        except OSError:
            pass
        return None

    class _COMMTIMEOUTS(ctypes.Structure):
        _fields_ = [
            ("ReadIntervalTimeout", ctypes.c_uint32),
            ("ReadTotalTimeoutMultiplier", ctypes.c_uint32),
            ("ReadTotalTimeoutConstant", ctypes.c_uint32),
            ("WriteTotalTimeoutMultiplier", ctypes.c_uint32),
            ("WriteTotalTimeoutConstant", ctypes.c_uint32),
        ]

    def push_audio_bytes(data: bytes) -> None:
        if not data:
            return
        if player is not None:
            with rx_lock:
                rx_queue.append(data)
                last_rx_time[0] = time.monotonic()
        with web_lock:
            for q in web_clients.values():
                q.append(data)

    def usb_rx_worker() -> None:
        if sys.platform != "win32" or args.usb_port.lower() == "off":
            return
        k32 = ctypes.windll.kernel32
        INVALID_HANDLE = ctypes.c_void_p(-1).value
        while not stop_event.is_set():
            port_name = find_esp_usb_port()
            if not port_name:
                usb_active.clear()
                time.sleep(1.5)
                continue
            handle = k32.CreateFileW(
                f"\\\\.\\{port_name}", 0xC0000000, 0, None, 3, 0, None
            )
            if handle == -1 or handle == INVALID_HANDLE:
                usb_active.clear()
                time.sleep(1.0)
                continue
            try:
                k32.SetupComm(handle, 65536, 4096)
                to = _COMMTIMEOUTS(10, 0, 100, 0, 100)
                k32.SetCommTimeouts(handle, ctypes.byref(to))
                # DTR=1, RTS=0 (avoid ESP32 reset)
                k32.EscapeCommFunction(handle, 5)  # SETDTR
                k32.EscapeCommFunction(handle, 4)  # CLRRTS
                usb_epoch[0] += 1
                usb_active.set()
                print(f"Audio connected via 12 Mbps Native USB ({port_name})!")
                buf = bytearray()
                raw = (ctypes.c_uint8 * 4096)()
                nread = ctypes.c_uint32(0)
                while not stop_event.is_set():
                    ok = k32.ReadFile(handle, raw, 4096, ctypes.byref(nread), None)
                    if not ok:
                        break
                    if nread.value > 0:
                        buf.extend(bytes(raw[:nread.value]))
                        while len(buf) >= 4:
                            if buf[0] != 0xAA or buf[1] != 0x55:
                                idx = buf.find(b"\xAA\x55", 1)
                                if idx < 0:
                                    del buf[:-1]
                                    break
                                del buf[:idx]
                                if len(buf) < 4:
                                    break
                            flen = buf[2] | (buf[3] << 8)
                            if flen == 0 or flen > 16384:
                                del buf[:2]
                                continue
                            if len(buf) < 4 + flen:
                                break
                            frame = bytes(buf[4:4 + flen])
                            del buf[:4 + flen]
                            push_audio_bytes(frame)
            finally:
                usb_active.clear()
                k32.CloseHandle(handle)
                time.sleep(0.5)

    def rx_worker() -> None:
        while not stop_event.is_set():
            if usb_active.is_set():
                time.sleep(0.25)
                continue
            esp_ip = get_target_ip()
            if not esp_ip:
                time.sleep(1.0)
                continue
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(2.0)
            try:
                sock.connect((esp_ip, args.port))
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                sock.settimeout(0.5)
                print(f"Audio connected to {esp_ip}:{args.port}!")
                while not stop_event.is_set() and not usb_active.is_set():
                    try:
                        data = sock.recv(4096)
                    except socket.timeout:
                        continue
                    if not data:
                        break
                    push_audio_bytes(data)
            except OSError:
                time.sleep(0.5)
            finally:
                sock.close()

    def ctrl_worker() -> None:
        while not stop_event.is_set():
            esp_ip = get_target_ip()
            if not esp_ip:
                time.sleep(1.0)
                continue
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(2.0)
            try:
                sock.connect((esp_ip, args.ctrl_port))
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                if hasattr(socket, "SIO_KEEPALIVE_VALS"):
                    sock.ioctl(socket.SIO_KEEPALIVE_VALS, (1, 30000, 5000))
                sock.settimeout(0.5)
                seen_usb_epoch = usb_epoch[0]
                print(f"PC control connected to {esp_ip}:{args.ctrl_port}!")
                buf = b""
                while not stop_event.is_set():
                    if usb_epoch[0] != seen_usb_epoch:
                        print("ESP32 USB reconnected (device reset) — refreshing PC control socket...")
                        break
                    try:
                        chunk = sock.recv(1024)
                    except socket.timeout:
                        continue
                    if not chunk:
                        break
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        text = line.decode("utf-8", errors="replace").strip()
                        if not text:
                            continue
                        try:
                            result = handle_pc_command(json.loads(text))
                        except Exception as exc:
                            result = {"ok": False, "error": str(exc)}
                        print(f"[Hala Control] {text} -> {result}")
                        sock.sendall((json.dumps(result) + "\n").encode("utf-8"))
            except OSError:
                time.sleep(0.5)
            finally:
                sock.close()

    def prayer_reminder_worker() -> None:
        cached = {"date": "", "data": None, "fetched_at": 0.0}
        while not stop_event.is_set():
            try:
                now = time.localtime()
                today = time.strftime("%Y-%m-%d", now)
                hhmm = time.strftime("%H:%M", now)
                if cached["data"] is None or cached["date"] != today or (time.monotonic() - cached["fetched_at"]) > 1800:
                    cached["data"] = fetch_prayer_times()
                    cached["date"] = today
                    cached["fetched_at"] = time.monotonic()
                else:
                    # Recompute countdown from cached timings
                    timings = cached["data"]["timings"]
                    now_min = now.tm_hour * 60 + now.tm_min
                    nxt_n, nxt_t, rem_s = "Fajr", timings.get("Fajr", ""), ""
                    for k in ["Fajr", "Dhuhr", "Asr", "Maghrib", "Isha"]:
                        t = timings.get(k, "")
                        if ":" in t:
                            hh, mm = map(int, t.split(":")[:2])
                            pmin = hh * 60 + mm
                            if pmin > now_min:
                                d = pmin - now_min
                                nxt_n, nxt_t, rem_s = k, t, f"{d // 60}h {d % 60}m"
                                break
                    if not rem_s and ":" in timings.get("Fajr", ""):
                        hh, mm = map(int, timings["Fajr"].split(":")[:2])
                        d = (24 * 60 - now_min) + hh * 60 + mm
                        rem_s = f"{d // 60}h {d % 60}m"
                    cached["data"]["next_prayer"] = nxt_n
                    cached["data"]["next_time"] = nxt_t
                    cached["data"]["time_until_next"] = rem_s
                info = cached["data"]
                with PRAYER_LOCK:
                    PRAYER_REMINDER["city"] = info.get("city", "")
                    PRAYER_REMINDER["next_prayer"] = info.get("next_prayer", "")
                    PRAYER_REMINDER["next_time"] = info.get("next_time", "")
                    PRAYER_REMINDER["time_until"] = info.get("time_until_next", "")
                    if PRAYER_REMINDER["enabled"]:
                        for k in ["Fajr", "Dhuhr", "Asr", "Maghrib", "Isha"]:
                            t = info["timings"].get(k, "")
                            fire_key = f"{today}:{k}"
                            if t == hhmm and PRAYER_REMINDER["last_fired"] != fire_key:
                                PRAYER_REMINDER["last_fired"] = fire_key
                                PRAYER_REMINDER["alert_prayer"] = k
                                PRAYER_REMINDER["alert_time"] = t
                                PRAYER_REMINDER["alert_seq"] += 1
                                print(f"[Prayer Reminder] It is time for {k} ({t})!")
                                if sys.platform == "win32":
                                    try:
                                        import winsound
                                        winsound.MessageBeep(winsound.MB_ICONASTERISK)
                                    except Exception:
                                        pass
                                break
            except Exception:
                pass
            stop_event.wait(20.0)

    usb_rx_thread = threading.Thread(target=usb_rx_worker, daemon=True)
    rx_thread = threading.Thread(target=rx_worker, daemon=True)
    ctrl_thread = threading.Thread(target=ctrl_worker, daemon=True)
    prayer_thread = threading.Thread(target=prayer_reminder_worker, daemon=True)
    usb_rx_thread.start()
    rx_thread.start()
    ctrl_thread.start()
    prayer_thread.start()

    pcm_buf = bytearray()
    buffering = True

    try:
        while True:
            if player is None:
                time.sleep(0.2)
                continue
            with rx_lock:
                while rx_queue:
                    pcm_buf.extend(rx_queue.popleft())
                quiet_sec = time.monotonic() - last_rx_time[0] if last_rx_time[0] > 0 else 999.0
            if buffering:
                if len(pcm_buf) >= prebuffer_bytes or (len(pcm_buf) > 0 and quiet_sec > 0.4):
                    even = len(pcm_buf) & ~1
                    if even > 0:
                        buffering = False
                        out = bytes(pcm_buf[:even])
                        del pcm_buf[:even]
                        player.write(out)
                else:
                    time.sleep(0.01)
                continue
            if len(pcm_buf) >= 2:
                even = len(pcm_buf) & ~1
                out = bytes(pcm_buf[:even])
                del pcm_buf[:even]
                player.write(out)
            else:
                if quiet_sec > 0.6:
                    buffering = True
                time.sleep(0.005)
    except KeyboardInterrupt:
        print("\nStopped.")
    except Exception as exc:
        import traceback
        tb = traceback.format_exc()
        print(f"\n[HalaCompanion] Fatal error: {exc}\n{tb}")
        try:
            log_dir = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
            (log_dir / "hala_crash.log").write_text(f"{time.strftime('%Y-%m-%d %H:%M:%S')}\n{tb}\n", encoding="utf-8")
        except Exception:
            pass
    finally:
        stop_event.set()
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        rx_thread.join(timeout=1.0)
        ctrl_thread.join(timeout=1.0)
        if player is not None:
            player.close()


if __name__ == "__main__":
    import multiprocessing
    multiprocessing.freeze_support()
    _instance_mutex = None
    if sys.platform == "win32":
        try:
            import ctypes
            _k32 = ctypes.windll.kernel32
            _instance_mutex = _k32.CreateMutexW(None, False, "Local\\HalaCompanionSingleInstance")
            if _k32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
                print("HalaCompanion is already running (http://localhost:8080).")
                sys.exit(0)
        except Exception:
            pass
    main()
