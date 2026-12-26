#!/usr/bin/env python3
"""Build and optionally FTP-upload Leonida Player song folders."""

import ftplib
import hashlib
import ipaddress
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
import difflib
import json
import os
import re
import shutil
import io
import socket
import subprocess
import tempfile
import threading
from queue import SimpleQueue
import unicodedata
import sys
import tkinter as tk
import urllib.parse
import urllib.request
import webbrowser

try:
    import keyring
except ImportError:
    keyring = None
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
from tkinter import font as tkfont
from PIL import Image, ImageDraw, ImageTk
from playback import Player, ftp_source

STATION_PLAYBACK_LIMIT = 2000  # Leonida v0.7 personal stations; advisory only.
MAX_MP3 = 64 * 1024 * 1024
INVALID = re.compile(r'[\\/:"*?<>|]')
APP_VERSION = "0.3.0"
KEYRING_SERVICE = "Leonida Media Builder FTP"
LEGACY_KEYRING_SERVICE = "Leonida MP3 Builder FTP"

def search_tracks(term):
    query = urllib.parse.urlencode({"q": term})
    request = urllib.request.Request("https://api.deezer.com/search?" + query,
                                     headers={"User-Agent": "LeonidaPlayerBuilder/1.0"})
    with urllib.request.urlopen(request, timeout=12) as response:
        payload = json.load(response)
    if "error" in payload:
        raise ValueError(f"Deezer search failed: {payload['error'].get('message', 'unknown error')}")
    return payload["data"]


class MatchChoices(ValueError):
    def __init__(self, query, choices):
        super().__init__(f"Review possible matches for {query}")
        self.choices = choices


@lru_cache(maxsize=96)
def recording_thumbnail(url):
    with urllib.request.urlopen(url, timeout=8) as response:
        data = response.read(10 * 1024 * 1024 + 1)
    if len(data) > 10 * 1024 * 1024:
        raise ValueError("Preview exceeds 10 MB.")
    with Image.open(io.BytesIO(data)) as image:
        image.thumbnail((144, 144), Image.Resampling.LANCZOS)
        return image.convert("RGB")


@lru_cache(maxsize=512)
def album_details(album_id):
    with urllib.request.urlopen(f"https://api.deezer.com/album/{int(album_id)}", timeout=8) as response:
        return json.load(response)


def find_recording(title, artist, original_query, album_hint="", review_every=False):
    def normalized(value):
        return "".join(c for c in value.casefold() if c.isalnum())

    # Album-rip names may still be in the queue in the old, unparsed format.
    segments = re.split(r"\s+[-–—]\s+", title.strip())
    if segments[0].isdigit() and len(segments) > 2:
        segments.pop(0)
    if len(segments) > 1 and re.fullmatch(r"\d{2,3}\s*kbps", segments[-1], re.I):
        segments.pop()
    album = album_hint
    if not artist and len(segments) >= 2:
        artist = segments.pop(0)
    if len(segments) >= 2 and not re.search(r"\b(remix|live|version|edit)\b", segments[-1], re.I):
        album = segments.pop()
    title = " - ".join(segments)
    clean = re.sub(r"^(?:track\s*)?\d{1,2}[\s._-]+", "", title, flags=re.I)
    clean = re.sub(r"\s*[\[( -]*(?:official (?:music )?(?:video|audio)|lyrics? video|320\s*kbps)[\]) ]*$",
                   "", clean, flags=re.I)
    parts = re.split(r"\s+[\[(]?(?:feat(?:uring)?|ft)\.?\s+", clean, maxsplit=1, flags=re.I)
    base = parts[0].strip() or title
    guests = parts[1].strip("()[] ") if len(parts) > 1 else ""
    main_artist = re.split(r"\s+[\[(]?(?:feat(?:uring)?|ft)\.?\s+", artist, maxsplit=1, flags=re.I)[0]
    attempts = [(" ".join(filter(None, (title, artist))), title)]
    if guests:
        first_guest = re.split(r"[,;&]|\s+and\s+", guests, maxsplit=1, flags=re.I)[0].split()
        for length in (2, 1):
            attempts.append((" ".join(filter(None, [base, main_artist, *first_guest[:length]])), base))
    attempts.append((" ".join(filter(None, [base, main_artist])), base))
    if main_artist:
        attempts.extend([(base, base), (main_artist, base)])
    # Downloads often end with a source tag ("-chupa"): retry without the last one.
    trimmed = re.sub(r"[-_]\s*[^-_\s]+$", "", base)
    if trimmed != base and trimmed.strip():
        attempts.extend([(f"{trimmed} {main_artist}".strip(), trimmed),
                         (f"{main_artist} {trimmed}".strip(), trimmed)])
    seen = set()
    possible = {}
    for query, expected in attempts:
        if not query or query in seen:
            continue
        seen.add(query)
        for item in search_tracks(query):
            performer = item["artist"]["name"]
            # Only insist on the parsed artist when the query actually contains it:
            # the title-only retry must be able to find the real artist.
            if (main_artist and main_artist.casefold() in query.casefold()
                    and normalized(performer) not in (normalized(artist), normalized(main_artist))):
                continue
            # "(Album Mix)" and "(Radio Edit)" suffixes should not make the real
            # artist rank below a cover with a plainer title, but a parenthetical
            # that is part of the name ("Blue (Da Ba Dee)") must stay.
            titles = [item["title"]]
            trimmed = re.sub(r"\s*[\[(][^()\[\]]*[\])]\s*$", "", item["title"])
            if trimmed and trimmed != item["title"]:
                titles.append(trimmed)
            score = max(difflib.SequenceMatcher(None, normalized(expected), normalized(option)).ratio()
                        for option in titles)
            if main_artist and normalized(performer) == normalized(main_artist):
                score = min(1.0, score + 0.05)
            if score < 0.65 or not item.get("album", {}).get("cover_xl"):
                continue
            release = item["album"]
            key = normalized(performer), normalized(item["title"]), release.get("id") or release.get("title", "")
            rank = score
            if key not in possible or rank > possible[key][0]:
                possible[key] = (rank, item)
        ranked = sorted(possible.values(), key=lambda entry: entry[0], reverse=True)
        if ranked and ranked[0][0] >= 0.90:
            best_score, best = ranked[0]
            identity = (normalized(best["artist"]["name"]), normalized(best["title"]))
            close = [item for score, item in ranked if score >= best_score - 0.03]

            def edition(option):
                return bool(re.search(r"\b(deluxe|expanded|anniversary|remaster(?:ed)?|reissue)\b",
                                      option["album"].get("title", ""), re.I))

            if album and len(close) > 1:
                # A named album in the file name is the strongest hint when
                # covers of the same song compete: trust it.
                hinted_close = [option for option in close
                                if normalized(option["album"].get("title", "")).startswith(normalized(album))]
                if hinted_close:
                    preferred = min(hinted_close, key=lambda option: (
                        edition(option), len(option["album"].get("title", ""))))
                    if review_every:
                        alternatives = [item for item in close if item is not preferred]
                        raise MatchChoices(original_query, [preferred, *alternatives[:7]])
                    return preferred
            if all((normalized(other["artist"]["name"]), normalized(other["title"])) == identity
                   or score < best_score - 0.03 for score, other in ranked[1:]):
                # Consider standard editions first, even when the source file
                # names a deluxe release. Keep alternative releases for review.
                ordered = sorted(close, key=lambda opt: (
                    edition(opt), normalized(opt["album"].get("title", "")) != normalized(album)))
                preferred = None
                hinted = [opt for opt in ordered if album and not edition(opt)
                          and normalized(opt["album"].get("title", "")) == normalized(album)]
                if len(hinted) == 1:
                    preferred = hinted[0]
                elif len(ordered) == 1 and not album:
                    preferred = ordered[0]
                else:
                    originals = []
                    for option in (hinted or ordered)[:8]:
                        if not option["album"].get("id"):
                            continue
                        try:
                            details = album_details(option["album"]["id"])
                        except (OSError, ValueError):
                            continue
                        if (details.get("record_type") == "album"
                                and normalized(details.get("artist", {}).get("name", "")) == identity[0]
                                and details.get("release_date")):
                            originals.append((edition(option), details["release_date"], option))
                    if originals:
                        preferred = min(originals, key=lambda record: record[:2])[2]
                    if preferred is None and album:
                        # The hinted release is often "Nevermind (Remastered)":
                        # keep the best-ranked artist and the plainest edition.
                        same_artist = [option for _, option in ranked
                                       if normalized(option["artist"]["name"]) == identity[0]
                                       and normalized(option["album"].get("title", "")).startswith(normalized(album))]
                        if same_artist:
                            preferred = min(same_artist, key=lambda option: (
                                edition(option), len(option["album"].get("title", ""))))
                if preferred:
                    if review_every:
                        alternatives = [item for _, item in ranked if item is not preferred]
                        raise MatchChoices(original_query, [preferred, *alternatives[:7]])
                    return preferred
    if possible:
        raise MatchChoices(original_query, [item for _, item in ranked[:8]])
    raise ValueError(f"No confident match for “{original_query}”. Try entering the main artist.")


def safe_name(value):
    # Keep readable words, but remove punctuation that creates odd folder names.
    value = re.sub(r"[^\w\s-]", "", value, flags=re.UNICODE)
    value = re.sub(r"[_]+", " ", value)
    value = re.sub(r"\s+", " ", value).strip(" .-_")
    if not value or value in {".", ".."}:
        raise ValueError("Song folder name is empty or invalid.")
    return value


TV_PLAYLIST_DIR = "/data/leonida/mods/tv/m3u"
TV_PLAYLIST = TV_PLAYLIST_DIR + "/tv.m3u"
TV_MEDIA_DIR = "/data/leonida/mods/tv/movies"
LEGACY_TV_MEDIA_DIR = "/data/leonida/tv"
VIDEO_TYPES = (".mp4", ".m4v", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".webm",
               ".mpg", ".mpeg", ".ts", ".m2ts", ".mts", ".vob", ".3gp", ".ogv")
MUSIC_STATIONS_DIR = "/data/leonida/music"
AUDIO_TYPES = (".mp3", ".flac", ".wav", ".ogg")
MAX_STATIONS = 8
NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


def sanitize_media_name(value, extension=".ts", taken=()):
    """Make an ASCII, console-safe media filename that is unique in its folder."""
    value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")
    value = re.sub(r"[^A-Za-z0-9 ._-]+", " ", value)
    value = re.sub(r"\s+", " ", value).strip(" .-_")[:64].strip(" .-_")
    reserved = {"CON", "PRN", "AUX", "NUL",
                *(f"COM{number}" for number in range(1, 10)),
                *(f"LPT{number}" for number in range(1, 10))}
    if not value or value.upper() in reserved:
        value = "TV channel"
    existing = {name.casefold() for name in taken}
    stem, number = value, 2
    while (value + extension).casefold() in existing:
        value = f"{stem} ({number})"
        number += 1
    return value + extension


def human_size(count):
    for unit in ("B", "KB", "MB", "GB"):
        if count < 1024 or unit == "GB":
            return f"{count:.0f} {unit}" if unit == "B" else f"{count:.1f} {unit}"
        count /= 1024


def natural_key(value):
    return [int(part) if part.isdigit() else part.casefold() for part in re.split(r"(\d+)", value)]


def collect_video_files(paths):
    """Expand files and folders into supported video files, in natural order."""
    files = []
    for path in paths:
        path = Path(path)
        if path.is_dir():
            files.extend(p for p in path.rglob("*") if p.is_file() and p.suffix.lower() in VIDEO_TYPES)
        elif path.is_file() and path.suffix.lower() in VIDEO_TYPES:
            files.append(path)
    return sorted(dict.fromkeys(files), key=lambda p: natural_key(str(p)))


def clean_episode_name(value):
    """Drop release tags from a display name; the media file keeps its own name."""
    name = re.sub(r"[._]+", " ", value)
    name = re.sub(r"\s*[-–]?\s*\b(?:blu-?ray|brrip|bdrip|web[- ]?dl|webrip|hdtv|dvdrip|remux|"
                  r"x26[45]|h\.?26[45]|hevc|av1|aac\d?|ac3|eac3|dts(?:-hd)?|ddp?\d?(?:\.\d)?|"
                  r"10 ?bit|8 ?bit|proper|repack)\b.*$", "", name, flags=re.I)
    name = re.sub(r"\b(?:480|576|720|1080|2160)[pi]\b.*$", "", name, flags=re.I)
    return re.sub(r"\s+", " ", name).strip(" .-_") or value


def show_name_for(folder):
    """Name a season folder after its show instead of “Season 1”."""
    folder = Path(folder)
    if re.match(r"^(?:season|series|disc|s)\s*\d+$", folder.name, re.I):
        return folder.parent.name
    return folder.name


def bundled_ffmpeg():
    """The ffmpeg shipped with the app, inside the frozen build or beside the script."""
    exe = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"
    meipass = getattr(sys, "_MEIPASS", "")
    if meipass:
        candidate = Path(meipass) / "ffmpeg" / exe
        if candidate.is_file():
            return candidate
    here = Path(__file__).resolve().parent
    for candidate in (here / "assets" / "ffmpeg" / exe, here / exe):
        if candidate.is_file():
            return candidate
    return None


def ffmpeg_path(saved=""):
    candidates = [Path(saved)] if saved else []
    bundled = bundled_ffmpeg()
    if bundled is not None:
        candidates.append(bundled)
    found = shutil.which("ffmpeg")
    if found:
        candidates.append(Path(found))
    candidates.append(Path(__file__).resolve().parent / ("ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"))
    if os.environ.get("LOCALAPPDATA"):
        local = Path(os.environ["LOCALAPPDATA"])
        candidates.append(local / "Programs" / "ffmpeg" / "bin" / "ffmpeg.exe")
        packages = local / "Microsoft" / "WinGet" / "Packages"
        candidates.extend(sorted(packages.glob("Gyan.FFmpeg*/**/bin/ffmpeg.exe"), reverse=True))
    candidates.extend((Path("C:/ffmpeg/bin/ffmpeg.exe"), Path("/usr/local/bin/ffmpeg"),
                       Path("/opt/homebrew/bin/ffmpeg")))
    return next((path for path in candidates if path.is_file()), None)


def probe_media(path, ffmpeg=None):
    ffmpeg = ffmpeg or ffmpeg_path()
    if ffmpeg is None:
        raise RuntimeError("ffmpeg is not installed.")
    result = subprocess.run(
        [str(ffmpeg), "-hide_banner", "-nostdin", "-i", str(path)], capture_output=True, text=True,
        encoding="utf-8", errors="replace", creationflags=NO_WINDOW)
    text = result.stderr
    duration = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", text)
    if not duration:
        raise ValueError(f"Could not read media info for {Path(path).name}.")
    video = re.search(r"Stream #\d+:\d+.*?: Video: (\w+).*?(\d{2,5})x(\d{2,5})", text)
    audio = re.search(r"Stream #\d+:\d+.*?: Audio: (\w+)", text)
    line = next((s for s in text.splitlines() if "Video:" in s and "Stream #" in s), "")
    sar = re.search(r"SAR (\d+):(\d+)", line)
    fps = re.search(r"([\d.]+) fps", line)
    return {"duration": int(duration[1]) * 3600 + int(duration[2]) * 60 + float(duration[3]),
            "sar": int(sar[1]) / int(sar[2]) if sar and int(sar[2]) and int(sar[1]) else 1,
            "fps": float(fps[1]) if fps else 0,
            "standard_pixels": bool(re.search(r"\byuvj?420p\b", line)),
            "video": video[1] if video else "", "width": int(video[2]) if video else 0,
            "height": int(video[3]) if video else 0, "audio": audio[1] if audio else ""}


def needs_compatibility(info):
    return info["sar"] != 1 or info["fps"] > 30 or not info["standard_pixels"]


def compatibility_options(info):
    # Fit display aspect into an even, square-pixel canvas without stretching.
    w, h = info["width"], info["height"]
    ratio = min(1, 1280 / w, 720 / h)
    w, h = max(2, int(w * ratio / 2) * 2), max(2, int(h * ratio / 2) * 2)
    dar = info["width"] * info["sar"] / info["height"]
    sw = min(w, max(2, round(h * dar / 2) * 2))
    sh = min(h, max(2, round(w / dar / 2) * 2))
    filters = f"scale={sw}:{sh}:flags=lanczos,setsar=1,pad={w}:{h}:{(w-sw)//4*2}:{(h-sh)//4*2}"
    if abs(info["fps"] - 29.97) < .01:
        filters += ",fps=30000/1001"
    else:
        filters += f",fps={min(30, info['fps'] or 30)}"
    sd = w <= 720 and h <= 480
    return ["-vf", filters, "-c:v", "libx264", "-profile:v", "baseline",
            "-level:v", "3.0" if sd else "3.1", "-pix_fmt", "yuv420p", "-preset", "veryfast",
            "-crf", "21", "-maxrate", "1800k" if sd else "3000k",
            "-bufsize", "3000k" if sd else "6000k", "-g", "30", "-bf", "0", "-refs", "1"]


def convert_for_tv(source, target, ffmpeg=None, progress=None, *, compatibility=False):
    """Convert a video to H.264/AAC MPEG-TS, copying the video when it already fits."""
    ffmpeg = ffmpeg or ffmpeg_path()
    if ffmpeg is None:
        raise RuntimeError("ffmpeg is not installed.")
    info = probe_media(source, ffmpeg)
    if not info["video"]:
        raise ValueError(f"{Path(source).name} has no video stream.")
    copy_video = (info["video"] == "h264" and info["width"] <= 1920 and info["height"] <= 1080)
    args = [str(ffmpeg), "-nostdin", "-hide_banner", "-y", "-i", str(source),
            "-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn", "-map_chapters", "-1"]
    compatibility = compatibility or needs_compatibility(info)
    if compatibility:
        args += compatibility_options(info)
    elif copy_video:
        args += ["-c:v", "copy"]
    else:
        args += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
                 "-maxrate", "8M", "-bufsize", "16M", "-pix_fmt", "yuv420p", "-vf",
                 r"scale=min(1920\,iw):min(1080\,ih):force_original_aspect_ratio=decrease:force_divisible_by=2"]
    args += ["-c:a", "aac", "-b:a", "128k" if compatibility else "192k", "-ac", "2", "-ar", "48000"]
    if compatibility:
        args += ["-muxdelay", "0"]
    args += ["-f", "mpegts", str(target)]
    target.parent.mkdir(parents=True, exist_ok=True)
    process = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.PIPE, text=True, encoding="utf-8",
                               errors="replace", creationflags=NO_WINDOW)
    tail = []
    for line in process.stderr:
        tail.append(line)
        del tail[:-8]
        stamp = re.search(r"time=(\d+):(\d+):(\d+(?:\.\d+)?)", line)
        if stamp and progress and info["duration"]:
            seconds = int(stamp[1]) * 3600 + int(stamp[2]) * 60 + float(stamp[3])
            progress(min(seconds / info["duration"], 1.0))
    process.stderr.close()
    if process.wait() != 0:
        target.unlink(missing_ok=True)
        raise ValueError("ffmpeg could not convert this file:\n" + "".join(tail).strip())
    result = probe_media(target, ffmpeg)
    if result["video"] != "h264":
        target.unlink(missing_ok=True)
        raise ValueError("The converted file is not H.264 video.")
    return target


def split_song_name(stem):
    """Split a file name, dropping track numbers wherever they sit.

    '01 Papa Roach - Infest' and 'Nevermind - 01 - Smells Like Teen Spirit'
    give ('Papa Roach', 'Infest') and ('Nevermind', 'Smells Like Teen Spirit').
    """
    parts = [part.strip() for part in re.split(r"\s+[-–—]\s+", stem) if part.strip()]
    if len(parts) < 2:
        # "04-sublime-title-chupa": a track number, the artist, then the title.
        dashed = re.fullmatch(r"\d{1,3}[-_. ]+([^-_]+)[-_](.+?)\s*", stem)
        if dashed:
            return dashed[1].strip().replace("_", " "), dashed[2].strip()
        return "", stem
    cleaned = []
    for part in parts:
        if re.fullmatch(r"\d{2,3}\s*kbps", part, re.I):
            continue
        part = re.sub(r"^\d{1,3}[.)]?(?:\s+|$)", "", part).strip()
        if part:
            cleaned.append(part)
    if not cleaned:
        return "", stem
    if len(cleaned) == 1:
        return "", cleaned[0]
    return cleaned[0], " - ".join(cleaned[1:])


def song_identity(path):
    """Artist and title without track numbers, to spot the same song twice."""
    artist, title = split_song_name(Path(path).stem)
    return artist.casefold().strip(), title.casefold().strip()


def station_audio_files(folder):
    """The songs a folder station can play, in name order."""
    if not folder.is_dir():
        return []
    return sorted((path for path in folder.iterdir()
                   if path.is_file() and path.suffix.lower() in AUDIO_TYPES),
                  key=lambda path: natural_key(path.name))


def sanitize_station_name(value, taken=()):
    value = re.sub(r"[^\w\s.'-]", "", value, flags=re.UNICODE)
    value = re.sub(r"\s+", " ", value).strip(" .-")[:40]
    if not value or value in {".", ".."}:
        raise ValueError("Station name is empty or invalid.")
    existing = {name.casefold() for name in taken}
    unique, suffix = value, 2
    while unique.casefold() in existing:
        unique = f"{value[:36]} ({suffix})"
        suffix += 1
    return unique


def parse_m3u(text):
    channels, pending = [], None
    for raw in text.lstrip("\ufeff").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.upper().startswith("#EXTINF"):
            attrs = dict(re.findall(r'([\w-]+)="([^"]*)"', line))
            title = re.match(r'^#EXTINF:(?:[^",]|"[^"]*")*,(.*)$', line, re.I)
            pending = (attrs, title[1].strip() if title else "")
        elif line.startswith("#"):
            continue
        else:
            attrs, name = pending or ({}, "")
            channels.append({"name": name or Path(urllib.parse.urlparse(line).path).stem or line,
                             "source": line, "logo": attrs.get("tvg-logo", ""),
                             "group": attrs.get("group-title", "Leonida TV")})
            pending = None
    return channels


def render_m3u(channels):
    lines = ["#EXTM3U"]
    for channel in channels:
        name = re.sub(r"[\r\n]+", " ", channel["name"]).strip() or "TV channel"
        logo = channel.get("logo", "").replace('"', "'")
        group = (channel.get("group") or "Leonida TV").replace('"', "'")
        attrs = f' group-title="{group}"' + (f' tvg-logo="{logo}"' if logo else "")
        lines += [f"#EXTINF:-1{attrs},{name}", channel["source"]]
    return "\n".join(lines) + "\n"


def jellyfin_base(address, key):
    address = address.strip().rstrip("/")
    if "://" not in address:
        parsed = urllib.parse.urlsplit("//" + address)
        try:
            ipaddress.ip_address(parsed.hostname)
            local = True
        except ValueError:
            local = parsed.hostname == "localhost"
        scheme = "http" if local else "https"
        netloc = parsed.netloc + (":8096" if local and parsed.port is None else "")
        address = urllib.parse.urlunsplit((scheme, netloc, parsed.path, parsed.query, parsed.fragment))
    base = urllib.parse.urlsplit(address)
    if (base.scheme not in ("http", "https") or not base.hostname or base.username is not None
            or base.query or base.fragment or not key.strip()):
        raise ValueError("Enter a server address without credentials or query parameters, and a separate API key.")
    return address.removesuffix("/LiveTv/Channels")


def jellyfin_pages(address, key, path, extra, check_item, progress=None):
    """Walk a paged Jellyfin list and collect the stations check_item builds."""
    stations = {}
    offset = 0
    while True:
        params = urllib.parse.urlencode({"ApiKey": key.strip(), "StartIndex": offset,
                                        "Limit": 200, **extra})
        with urllib.request.urlopen(f"{address}{path}?{params}", timeout=15) as response:
            page = json.load(response)
        if not isinstance(page, dict) or not isinstance(page.get("Items"), list):
            raise ValueError("The server did not return a Jellyfin list.")
        items = page["Items"]
        for item in items:
            if isinstance(item, dict) and item.get("Id") and item.get("Name"):
                station = check_item(item)
                if station:
                    stations[station.pop("_id")] = station
        offset += len(items)
        if progress:
            progress(offset, page.get("TotalRecordCount", offset))
        if not items or offset >= page.get("TotalRecordCount", offset):
            return list(stations.values())
        if page.get("StartIndex", offset - len(items)) != offset - len(items):
            raise ValueError("Jellyfin returned a repeated page.")


PS5_STREAM = {
    "DeviceId": "LeonidaTV", "VideoCodec": "h264", "AudioCodec": "aac",
    "VideoBitRate": 3000000, "AudioBitRate": 128000,
    "MaxHeight": 720, "MaxWidth": 1280, "MaxFramerate": 30, "MaxVideoBitDepth": 8,
    "AudioChannels": 2, "TranscodingMaxAudioChannels": 2, "AudioSampleRate": 48000,
}


def jellyfin_channels(address, key):
    address = jellyfin_base(address, key)
    playback = {"ApiKey": key.strip(), **PS5_STREAM, "SegmentContainer": "ts"}

    def station(item):
        sources = item.get("MediaSources") or [{}]
        query = urllib.parse.urlencode({**playback, "MediaSourceId": sources[0].get("Id") or item["Id"]})
        number = item.get("ChannelNumber") or item.get("Number") or ""
        return {"_id": item["Id"], "name": f"{number} {item['Name']}".strip(), "group": "Jellyfin",
                 "kind": "Stream", "category": "Live TV",
                 "source": f"{address}/Videos/{urllib.parse.quote(item['Id'], safe='')}/master.m3u8?{query}"}

    return jellyfin_pages(address, key, "/LiveTv/Channels", {"Fields": "MediaSources"}, station)


def jellyfin_library(address, key, progress=None):
    address = jellyfin_base(address, key)
    with urllib.request.urlopen(f"{address}/Users?{urllib.parse.urlencode({'ApiKey': key.strip()})}",
                                timeout=15) as response:
        users = json.load(response)
    if not isinstance(users, list) or not users or not users[0].get("Id"):
        raise ValueError("The server returned no Jellyfin users.")
    admin = next((user for user in users if (user.get("Policy") or {}).get("IsAdministrator")), users[0])
    user = admin["Id"]
    playback = {"ApiKey": key.strip(), "UserId": user, **PS5_STREAM}

    def station(item):
        sources = item.get("MediaSources") or [{}]
        query = urllib.parse.urlencode({**playback, "MediaSourceId": sources[0].get("Id") or item["Id"]})
        name = item["Name"]
        series = item.get("SeriesName")
        if series:
            season, episode = item.get("ParentIndexNumber"), item.get("IndexNumber")
            tag = (f"S{season:02d}E{episode:02d} " if isinstance(season, int)
                   and isinstance(episode, int) else "")
            name = f"{series} - {tag}{name}"
        return {"_id": item["Id"], "name": name, "group": "Jellyfin", "kind": "Stream",
                "category": "TV Shows" if series or item.get("Type") == "Episode" else "Movies",
                "source": f"{address}/Videos/{urllib.parse.quote(item['Id'], safe='')}/stream.ts?{query}"}

    return jellyfin_pages(address, key, f"/Users/{urllib.parse.quote(user, safe='')}/Items",
                          {"Recursive": "true", "IncludeItemTypes": "Movie,Episode",
                           "Fields": "MediaSources", "SortBy": "SortName"}, station, progress)


JF_VAULT = "Leonida Media Builder Jellyfin"
JF_EMPTY = "LEONIDA_KEY_REQUIRED"


def jellyfin_ref(source):
    """Identify our direct video URLs, including older live imports."""
    parsed = urllib.parse.urlsplit(source)
    plugin = re.fullmatch(r"(.*)/Leonida/Live/([\w-]+)\.ts", parsed.path, re.I)
    match = plugin or re.fullmatch(r"(.*)/Videos/([\w-]+)/(master\.m3u8|stream\.ts)", parsed.path, re.I)
    if not match or parsed.scheme not in ("http", "https") or parsed.username is not None:
        return None
    params = {k.lower(): v for k, v in urllib.parse.parse_qsl(parsed.query)}
    key = params.get("apikey") or params.get("api_key")
    if not key:
        return None
    base = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, match[1], "", ""))
    return base, match[2], key, bool(plugin) or match[3].lower() == "master.m3u8" or "livestreamid" in params


def jellyfin_draft(source):
    ref = jellyfin_ref(source)
    if not ref:
        return source
    base, item, _, live = ref
    if live:
        return f"{base}/Videos/{item}/master.m3u8?ApiKey={JF_EMPTY}"
    # Only upgrade on-demand URLs generated by this app.
    parsed = urllib.parse.urlsplit(source)
    params = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
    if params.get("DeviceId") == "LeonidaTV":
        params.update(PS5_STREAM)
        source = parsed._replace(query=urllib.parse.urlencode(params)).geturl()
    return re.sub(r"(?i)([?&]api_?key=)[^&#]*", lambda m: m[1] + JF_EMPTY, source)


def display_source(source):
    return re.sub(r"(?i)([?&](?:api_?key|livestreamid|playsessionid)=)[^&#\s]*", r"\1••••", source)


def jellyfin_request(base, key, route, params=None, body=None):
    query = urllib.parse.urlencode({**(params or {}), "ApiKey": key})
    request = urllib.request.Request(base + route + "?" + query,
                                     data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=25) as response:
        return json.loads(response.read() or b"{}")


def close_jellyfin_live(source):
    base, _, key, _ = jellyfin_ref(source)
    stream = urllib.parse.parse_qs(urllib.parse.urlsplit(source).query)["LiveStreamId"][0]
    jellyfin_request(base, key, "/LiveStreams/Close", {"LiveStreamId": stream}, {})


def jellyfin_live_user(base, key):
    users = jellyfin_request(base, key, "/Users")
    allowed = [u for u in users if u.get("Id") and (u.get("Policy") or {}).get("EnableLiveTvAccess", True)]
    if not allowed:
        raise ValueError("No Jellyfin user has live TV access.")
    return next((u for u in allowed if (u.get("Policy") or {}).get("IsAdministrator")), allowed[0])["Id"]


def discover_live_plugins(channels):
    """Verify each distinct server once, without opening any tuner."""
    found = {}
    for channel in channels:
        ref = jellyfin_ref(channel["source"])
        if not ref or not ref[3] or ref[2] == JF_EMPTY or ref[0] in found:
            continue
        base, _, key, _ = ref
        found[base] = None
        try:
            capabilities = jellyfin_request(base, key, "/Leonida/Capabilities")
            if isinstance(capabilities, dict) and capabilities.get("LeonidaLive") == 1:
                found[base] = jellyfin_live_user(base, key)
        except (OSError, ValueError, TypeError, KeyError):
            pass
    return found


def ps5_stream_url(source, plugins):
    ref = jellyfin_ref(source)
    if not ref:
        return source
    base, item, key, live = ref
    if key == JF_EMPTY:
        return None
    if not live:
        return source
    user = plugins.get(base)
    if not user:
        return None
    query = urllib.parse.urlencode({"UserId": user, "ApiKey": key})
    return f"{base}/Leonida/Live/{item}.ts?{query}"


def open_jellyfin_live(source):
    """Open a temporary session for the desktop preview only."""
    base, item, key, live = jellyfin_ref(source)
    if not live or key == JF_EMPTY:
        raise ValueError("Enter the server key via Jellyfin.")
    user = jellyfin_live_user(base, key)
    profile = {"Name": "LeonidaTV", "MaxStreamingBitrate": 3500000, "TranscodingProfiles": [
        {"Type": "Video", "Container": "ts", "Protocol": "http", "VideoCodec": "h264",
         "AudioCodec": "aac", "Context": "Streaming"}]}
    params = {"UserId": user, "AutoOpenLiveStream": "true", "IsPlayback": "true",
              "MaxStreamingBitrate": 3500000, "EnableDirectPlay": "false", "EnableDirectStream": "false"}
    info = jellyfin_request(base, key, f"/Items/{item}/PlaybackInfo", params, {"DeviceProfile": profile})
    media = next((s for s in info.get("MediaSources") or [] if s.get("LiveStreamId")), None)
    if not media:
        raise ValueError("Jellyfin did not open a tuner. Check availability and channel access.")
    query = urllib.parse.urlencode({"ApiKey": key, "LiveStreamId": media["LiveStreamId"], **PS5_STREAM})
    return f"{base}/Videos/{item}/stream.ts?{query}"


def check_ts_sample(data):
    """Probe only a bounded in-memory sample. Never pass private URLs to FFmpeg."""
    if len(data) < 564 or data[:564:188] != b"GGG":
        return "Error", ["No MPEG-TS packets received."]
    exe = bundled_ffmpeg() or ffmpeg_path()
    if not exe:
        return "Maybe", ["MPEG-TS received. FFmpeg unavailable for codec checks."]
    try:
        result = subprocess.run(
            [str(exe), "-hide_banner", "-nostdin", "-protocol_whitelist", "pipe",
             "-f", "mpegts", "-i", "pipe:0", "-frames:v", "1", "-f", "null", "-"],
            input=data, capture_output=True, timeout=7, creationflags=NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return "Maybe", ["MPEG-TS received. Could not verify codecs."]
    text = result.stderr.decode("utf-8", "replace").split("Stream mapping:")[0]
    video = re.search(r"Video: (\w+)([^\n]*)", text)
    audio = re.search(r"Audio: (\w+)([^\n]*)", text)
    if not video or not audio:
        return "Maybe", ["MPEG-TS received. Sample did not identify both tracks."]
    if video[1] != "h264" or audio[1] != "aac":
        return "Unsupported", [f"Received {video[1]} / {audio[1]}. Leonida expects H.264 / AAC."]
    size = re.search(r"\b(\d{2,5})x(\d{2,5})\b", video[2])
    fps = re.search(r"([\d.]+) fps", video[2])
    stereo = "stereo" in audio[2]
    label = "H.264 · " + (size[0] if size else "unknown size")
    if fps:
        label += f" · {fps[0]}"
    label += " · AAC" + (" stereo" if stereo else "") + " · MPEG-TS"
    if (result.returncode or not size or not fps or not stereo or not re.search(r"\byuv420p\b", video[2])
            or int(size[1]) > 1280 or int(size[2]) > 720 or float(fps[1]) > 30.1):
        return "Maybe", [label, "Could not confirm the full 720p30 stereo playback profile."]
    return "OK", [label]


def check_live(source):
    direct = None
    try:
        direct = open_jellyfin_live(source)
        with urllib.request.urlopen(direct, timeout=25) as response:
            data = response.read(768 * 1024)
        return check_ts_sample(data)
    except urllib.error.HTTPError as error:
        if error.code in (401, 403):
            return "Login", ["Jellyfin rejected this key. Update it via Jellyfin."]
        return "Error", [f"Jellyfin HTTP {error.code}. Check tuner availability and channel access."]
    except (OSError, ValueError, KeyError, TypeError):
        return "Error", ["Could not open the channel. Check the server, key and tuner."]
    finally:
        if direct:
            try:
                close_jellyfin_live(direct)
            except (OSError, ValueError):
                return "Error", ["The tuner could not be released. Check active sessions in Jellyfin."]


def check_stream(source, timeout=8, *, lineup=None):
    """Return (status, notes) describing whether the TV menu can likely play an entry."""
    ref = jellyfin_ref(source)
    if ref and ref[2] == JF_EMPTY:
        return "Login", ["Enter your API key via Jellyfin."]
    if ref and ref[3] and "/Leonida/Live/" not in urllib.parse.urlsplit(source).path:
        return check_live(source)
    parsed = urllib.parse.urlparse(source)
    if parsed.scheme in ("", "file"):
        return "Local", ["A console path, not a URL: the TV menu only opens http(s) addresses from "
                         "tv.m3u. Local videos belong in mods/tv/movies."]
    if parsed.scheme not in ("http", "https"):
        return "Maybe", [f"{parsed.scheme} is not documented; the TV menu supports HLS and MPEG-TS over HTTP."]
    if parsed.path.lower().endswith(".mpd"):
        return "Unsupported", ["DASH (.mpd) is not supported by the TV menu."]
    request = urllib.request.Request(source, headers={"User-Agent": "LeonidaPlayerBuilder/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=max(timeout, 25) if ref else timeout) as response:
            if ref:
                return check_ts_sample(response.read(768 * 1024))
            content_type = response.headers.get_content_type()
            data = response.read(64 * 1024)
            if data.removeprefix(b"\xef\xbb\xbf").startswith(b"#EXTM3U") and b"#EXT-X-" not in data:
                limit = 8 * 1024 * 1024
                data += response.read(limit + 1 - len(data))
                if len(data) > limit:
                    return "Error", ["Playlist exceeds the 8 MiB import limit."]
                if b"#EXT-X-" not in data:
                    if lineup is not None:
                        for channel in parse_m3u(data.decode("utf-8-sig", "replace")):
                            url = urllib.parse.urljoin(response.geturl(), channel["source"])
                            if urllib.parse.urlsplit(url).scheme in ("http", "https"):
                                lineup.append({**channel, "source": url, "kind": "Stream"})
                    return "Channel list", ["Use + Stream with this URL to choose individual channels."]
    except urllib.error.HTTPError as error:
        if error.code in (401, 403):
            return "Login", [f"The server answered {error.code}: it needs a login or blocks the request."]
        return "Error", [f"The server answered HTTP {error.code}."]
    except OSError as error:
        return "Error", [f"Could not open the stream: {error}"]
    text = data.decode("utf-8", "replace")
    if text.lstrip("\ufeff").startswith("#EXTM3U"):
        keys = re.findall(r"#EXT-X-KEY:([^\n]*)", text)
        if any("METHOD=NONE" not in key for key in keys):
            return "Encrypted", ["This HLS stream is encrypted; the TV menu cannot play it."]
        codecs = " ".join(re.findall(r'CODECS="([^"]*)"', text, re.I)).lower()
        if re.search(r"hvc1|hev1|dvh|av01|vp0?9", codecs):
            return "Unsupported", ["The stream is not H.264; the TV menu plays H.264 video."]
        if parsed.path.endswith("/master.m3u8") and "ApiKey" in urllib.parse.parse_qs(parsed.query):
            try:
                for stage in ("media playlist", "video segment"):
                    child = next(line.strip() for line in text.splitlines() if line.strip()
                                 and not line.lstrip().startswith("#"))
                    source = urllib.parse.urljoin(source, child)
                    if urllib.parse.urlsplit(source).netloc != parsed.netloc:
                        return "Maybe", ["Jellyfin returned media on another host; playback unverified."]
                    with urllib.request.urlopen(source, timeout=timeout) as child_response:
                        data = child_response.read(65536 if stage == "media playlist" else 564)
                    if stage == "media playlist":
                        text = data.decode("utf-8-sig", "replace")
                        if not text.startswith("#EXTM3U"):
                            return "Error", ["Jellyfin did not return a media playlist."]
                if len(data) <= 376 or data[0] != 71 or data[188] != 71 or data[376] != 71:
                    return "Maybe", ["Jellyfin responded, but MPEG-TS video was not confirmed."]
            except urllib.error.HTTPError as error:
                if stage == "media playlist" and error.code in (401, 403, 500, 503):
                    return "Unsupported", [
                        f"Jellyfin answered HTTP {error.code}: live TV needs an open tuner session that "
                        "the TV menu cannot create. Use Jellyfin Movies and episodes instead."]
                return "Error", [f"Jellyfin {stage}: HTTP {error.code}. Check the server's Live TV playback log."]
            except (OSError, ValueError, StopIteration):
                return "Error", [f"Could not read the Jellyfin {stage}."]
        return "OK", ["HLS playlist" + (f" ({codecs})" if codecs else "") + "."]
    if (content_type == "video/mp2t" or parsed.path.lower().endswith((".ts", ".m2ts"))
            or (len(data) > 377 and data[0] == 0x47 and data[188] == 0x47 and data[376] == 0x47)):
        return "OK", ["MPEG-TS stream reachable. Video codec and PS5 playback are unverified."]
    if content_type.startswith("video/"):
        return "Maybe", [f"{content_type} is not MPEG-TS or HLS; the TV menu plays those two."]
    return "Maybe", [f"Unexpected content type {content_type}; could not confirm it is a video stream."]


def write_cover(data, target):
    """Keep compatible images byte-for-byte; convert only when necessary."""
    output_format = "PNG" if target.suffix.lower() == ".png" else "JPEG"
    with Image.open(io.BytesIO(data), formats=("JPEG", "PNG")) as image:
        image.load()
        if (image.format != output_format or max(image.size) > 2048
                or image.info.get("progressive") or image.info.get("progression")):
            image.thumbnail((2048, 2048), Image.Resampling.LANCZOS)
            encoded = io.BytesIO()
            if output_format == "JPEG":
                image.convert("RGB").save(encoded, "JPEG", quality=92, progressive=False)
            else:
                image.save(encoded, "PNG")
            data = encoded.getvalue()
    if target.exists() and target.read_bytes() == data:
        return
    tmp = tempfile.NamedTemporaryFile(dir=target.parent, delete=False)
    temp_path = Path(tmp.name)
    try:
        with tmp:
            tmp.write(data)
        os.replace(temp_path, target)
    finally:
        temp_path.unlink(missing_ok=True)


class App(tk.Tk):
    def __init__(self):
        if sys.platform == "win32":
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Gr33k.LeonidaMP3Builder")
        super().__init__()
        if sys.platform == "win32":
            for name in ("TkDefaultFont", "TkTextFont", "TkHeadingFont"):
                tkfont.nametofont(name).configure(family="Segoe UI", size=10)
        icon = Path(__file__).resolve().parent / "assets" / "leonida.ico"
        with Image.open(icon) as artwork:
            self.brand = ImageTk.PhotoImage(artwork.resize((32, 32), Image.Resampling.LANCZOS), master=self)
            self.caption_icon = ImageTk.PhotoImage(artwork.resize((16, 16), Image.Resampling.LANCZOS), master=self)
            self.iconphoto(True, self.brand, self.caption_icon)
            self.iconphoto(False, self.brand, self.caption_icon)
        self.title("Leonida Media Builder")
        self.geometry("980x620")
        self.minsize(820, 600)
        self.songs = []
        self.selected_song_path = None
        self.editing_song_path = None
        self.config_path = Path.home() / ".leonida_player" / "settings.json"
        self.saved_settings = self.load_settings()
        self.jf_keys = {}
        self.live_plugins = {}
        self.synced_streams = None
        self.jf_working = False
        self.player = None
        self.preview_volume = 55
        legacy_key = self.saved_settings.pop("jellyfin_api_key", "")
        if self.saved_settings.get("jellyfin_server"):
            server = self.saved_settings["jellyfin_server"]
            try:
                server = jellyfin_base(server, "validate")
                self.saved_settings["jellyfin_server"] = server
                stored = keyring.get_password(JF_VAULT, server) if keyring else None
                if not stored and keyring:
                    stored = keyring.get_password(KEYRING_SERVICE, "jellyfin-api-key")
                if stored or legacy_key:
                    self.jf_keys[server] = stored or legacy_key
            except Exception:
                pass
        self.last_output_dir = self.load_output_dir()
        self.upload_state_path = self.config_path.parent / "uploads.json"
        self.upload_state = self.load_upload_state()
        self.tv_playlist_path = self.config_path.parent / "tv.m3u"
        self.tv_media_dir = Path(self.saved_settings.get(
            "tv_output_dir", Path.home() / "Documents" / "LeonidaTV"))
        self.station_dir = Path(self.saved_settings.get(
            "station_output_dir", Path.home() / "Documents" / "LeonidaStations"))
        self.build_target = tk.StringVar(value=self.saved_settings.get("build_target", "Leonida Play"))
        self.review_every = tk.BooleanVar(value=self.saved_settings.get("review_every", False))
        self.tv_status = tk.StringVar(value="Ready")
        self.queues = {self.build_target.get(): self.songs}
        self.tv_channels = []
        if self.last_output_dir is None:
            self.last_output_dir = Path(self.saved_settings.get("output_dir", Path.home() / "Documents" / "LeonidaPlayer"))
        self.saved_host = self.saved_settings.get("ps5_host", "")
        self.host = tk.StringVar(value=self.saved_host)
        self.port = int(self.saved_settings.get("ftp_port", 2121))
        self.remote_path = tk.StringVar(value=self.saved_settings.get("remote_path", "/data/leonida/player"))
        self.login = self.saved_login(self.saved_host, self.port) or {}
        self.only_new = tk.BooleanVar(value=self.saved_settings.get("only_new", False))
        self.songs = self.load_target_songs(self.build_target.get())
        self.queues[self.build_target.get()] = self.songs
        self.remote_tracks = {}
        self.remote_movies = None
        self.station_buttons = {}
        self._ui()
        self.refresh_targets()
        self.refresh()
        self.protocol("WM_DELETE_WINDOW", self.close_app)
        if self.saved_host and self.saved_settings.get("check_startup", True):
            self.after_idle(self.startup_sync)

    def load_settings(self):
        try:
            return json.loads(self.config_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return {}

    def load_output_dir(self):
        value = self.saved_settings.get("output_dir")
        return Path(value) if value else None

    def save_output_dir(self, path):
        self.last_output_dir = Path(path)
        self.save_settings()

    def save_settings(self):
        self.saved_settings["output_dir"] = str(self.last_output_dir)
        self.saved_settings.update(ftp_port=self.port, remote_path=self.remote_path.get())
        self.saved_settings.update(only_new=self.only_new.get(), auto_match=self.auto_match.get())
        self.saved_settings["build_target"] = self.build_target.get()
        self.saved_settings["review_every"] = self.review_every.get()
        self.saved_settings["ps5_host"] = self.host.get().strip() if hasattr(self, "host") else self.saved_host
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self.config_path.write_text(
            json.dumps(self.saved_settings, indent=2), encoding="utf-8")

    def close_app(self):
        if self.jf_working:
            self.tv_status.set("Wait for the Jellyfin operation to finish before closing.")
            return
        if getattr(self, "_busy", False):
            self.status.set("Wait for the transfer to finish before closing.")
            return
        def finish():
            self.save_settings()
            self.destroy()
        if self.player:
            self.withdraw()
            self.player.close(finish)
        else:
            finish()

    def load_upload_state(self):
        try:
            return json.loads(self.upload_state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def save_upload_state(self):
        self.upload_state_path.parent.mkdir(parents=True, exist_ok=True)
        self.upload_state_path.write_text(
            json.dumps(self.upload_state, indent=2), encoding="utf-8")

    def _ui(self):
        bg, panel, bar, ink, coral = "#14141e", "#201d2a", "#24202f", "#f5eff2", "#ff9b90"
        self.configure(bg=bg)
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure(".", background=bg, foreground=ink, fieldbackground=bg,
                        bordercolor="#463c50", lightcolor=bg, darkcolor=bg)
        style.configure("TButton", background="#393141", padding=(9, 5), borderwidth=0)
        style.map("TButton", background=[("active", "#52465d")])
        style.configure("TV.TMenubutton", background="#393141", foreground=ink,
                        arrowcolor="#ffb5ab", arrowsize=10, borderwidth=0, padding=(10, 5))
        style.map("TV.TMenubutton", background=[("active", "#52465d")])
        style.configure("Accent.TButton", background=coral, foreground="#291b22")
        style.map("Accent.TButton", background=[("active", "#ffb5ab")])
        style.configure("TEntry", fieldbackground=bg, insertcolor=ink, padding=5)
        style.configure("Treeview", background=bg, fieldbackground=bg, rowheight=26,
                        borderwidth=0, relief="flat")
        style.map("Treeview", background=[("selected", "#553549")], foreground=[("selected", "white")])
        style.configure("Treeview.Heading", background=bar, foreground="#c8bdce", padding=5, relief="flat")
        style.configure("Library.Treeview", rowheight=26, indent=0)
        style.layout("Library.Treeview.Item", [("Treeitem.image", {"side": "left", "sticky": ""})])
        style.configure("LibraryLink.TButton", background=bg, foreground="#ffafa3", padding=(2, 2),
                        relief="flat", borderwidth=0)
        style.map("LibraryLink.TButton", background=[("active", "#302333")])
        style.configure("Danger.TButton", background="#472833", foreground="#ffc5cb")
        style.map("Danger.TButton", background=[("active", "#643343")])
        style.configure("Vertical.TScrollbar", background="#504455", troughcolor=bg,
                        arrowcolor="#c8bdce", borderwidth=0)
        checks = self.clean_checks()
        style.element_create("Clean.Checkbutton.indicator", "image", checks[False],
                             ("selected", checks[True]), sticky="")
        style.layout("TCheckbutton", [("Checkbutton.padding", {"sticky": "nswe", "children": [
            ("Clean.Checkbutton.indicator", {"side": "left", "sticky": ""}),
            ("Checkbutton.focus", {"side": "left", "sticky": "w", "children": [
                ("Checkbutton.label", {"sticky": "nswe"})]})]})])
        style.configure("TCheckbutton", background=panel, foreground=ink, indicatormargin=(0, 0, 6, 0))
        style.map("TCheckbutton", background=[("active", panel)])

        def label(frame, text, **kwargs):
            return tk.Label(frame, text=text, bg=frame["bg"], fg=ink, **kwargs)

        header = tk.Frame(self, bg=bar, padx=14, pady=8)
        header.pack(fill="x")
        tk.Label(header, image=self.brand, bg=bar).pack(side="left")
        label(header, "Leonida Media Builder", font=("", 14, "bold")).pack(side="left", padx=8)
        ttk.Button(header, text="⚙ Settings", command=self.settings).pack(side="right")
        nav = tk.Frame(self, bg=bar, padx=14, pady=4)
        nav.pack(fill="x")
        self.nav_buttons = {}
        for text, cmd in (("Radio Stations", lambda: self.switch_view("queue")),
                          ("TV Stations", lambda: self.switch_view("tv"))):
            button = tk.Button(nav, text=text, command=cmd, relief="flat", bg=bar, fg=ink,
                               padx=10, pady=3, activebackground=panel, activeforeground=ink,
                               cursor="hand2")
            button.pack(side="left", padx=(0, 4))
            self.nav_buttons[text] = button
        self.mark_nav("queue")
        ttk.Button(nav, text="⇅ Sync all", style="Accent.TButton",
                   command=self.sync_all).pack(side="right")
        ttk.Button(nav, text="Sync TV", command=lambda: self.sync_all(scope="tv")).pack(side="right", padx=6)
        ttk.Button(nav, text="Sync radio", command=lambda: self.sync_all(scope="radio")).pack(side="right")

        self.status = self.tv_status
        status_bar = tk.Frame(self, bg=bg)
        status_bar.pack(side="bottom", fill="x")
        ttk.Label(status_bar, textvariable=self.status, padding=(14, 3)).pack(side="left")
        tk.Label(status_bar, text=f"v{APP_VERSION}", bg=bg, fg="#8f8597",
                 padx=12).pack(side="right")
        footer = tk.Frame(self, bg=bar, padx=12, pady=8)
        self.radio_footer = footer
        footer.pack(side="bottom", fill="x")
        self.destination = tk.StringVar()
        self.update_destination()
        tk.Button(footer, textvariable=self.destination, command=self.settings, justify="left",
                  anchor="w", bg=bar, fg=ink, relief="flat").pack(side="left")
        upload = tk.Frame(footer, bg=coral)
        upload.pack(side="right")
        split_style = dict(bg=coral, fg="#291b22", activebackground="#ffb4ab",
                           activeforeground="#291b22", relief="flat", borderwidth=0,
                           highlightthickness=1, highlightbackground=coral,
                           highlightcolor="#713d46", takefocus=True, cursor="hand2")
        tk.Button(upload, text="Build + upload", command=self.build_upload,
                  padx=10, pady=4, **split_style).pack(side="left")
        tk.Frame(upload, width=1, bg="#b76560").pack(side="left", fill="y", pady=6)
        options = tk.Menubutton(upload, text="⌄", indicatoron=False, direction="above",
                                padx=6, pady=4, **split_style)
        menu = tk.Menu(options, tearoff=False)
        menu.add_command(label="Upload new and changed files", command=lambda: self.build_upload("changed"))
        menu.add_command(label="Re-upload all built songs…", command=lambda: self.build_upload("all"))
        options.configure(menu=menu)
        options.pack(side="left", fill="y")
        ttk.Button(footer, text="Build locally", command=self.build).pack(side="right", padx=8)

        self.view_area = tk.Frame(self, bg=bg)
        self.view_area.pack(fill="both", expand=True)
        work = tk.Frame(self.view_area, bg=bg)
        work.pack(fill="both", expand=True)
        self.queue_view = work
        work.columnconfigure(0, weight=14, uniform="work")
        work.columnconfigure(1, weight=10, uniform="work")
        work.rowconfigure(0, weight=1)
        queue = tk.Frame(work, bg=bg, padx=14, pady=12)
        queue.grid(row=0, column=0, sticky="nsew")
        heading = tk.Frame(queue, bg=bg)
        heading.pack(fill="x")
        tk.Label(heading, text="Stations", bg=bg, fg=ink, font=("", 14, "bold")).pack(side="left")
        ttk.Button(heading, text="Station options ▾", command=lambda: self.station_menu(
            self.build_target.get())).pack(side="right")
        ttk.Button(heading, text="＋ New station", command=self.new_station_inline).pack(side="right", padx=5)
        self.tab_row = tk.Frame(queue, bg=bg)
        self.tab_row.pack(fill="x", pady=(5, 0))
        self.queue_heading = tk.StringVar(value="0 tracks")
        self.activity = tk.StringVar(value=self.build_target.get())
        tk.Label(queue, textvariable=self.activity, bg=bg, fg="#d9c6d3", anchor="w").pack(fill="x")
        style.configure("Queue.Horizontal.TProgressbar", background=coral, troughcolor=panel,
                        borderwidth=0, thickness=4)
        self.meter = ttk.Progressbar(queue, style="Queue.Horizontal.TProgressbar")
        self.meter.place(in_=queue, relx=0, rely=1, anchor="sw", relwidth=1, height=3)
        tools = tk.Frame(queue, bg=bg)
        tools.pack(anchor="w", pady=6)
        ttk.Button(tools, text="▶ Play", width=7, style="Accent.TButton",
                   command=self.play_song).pack(side="left", padx=(0, 5))
        for text, cmd in (("＋ Add audio", self.add_songs), ("Remove", self.remove_selected),
                          ("Compare with PS5", self.show_remote_compare)):
            ttk.Button(tools, text=text, command=cmd).pack(side="left", padx=(0, 5))
        filters = tk.Frame(queue, bg=bg)
        filters.pack(fill="x", pady=(0, 5))
        tk.Label(filters, textvariable=self.queue_heading, bg=panel, fg="#c8bdce",
                 padx=8, pady=3).pack(side="right", padx=(6, 0))
        label(filters, "Filter").pack(side="left", padx=(0, 6))
        self.filter = tk.StringVar()
        ttk.Entry(filters, textvariable=self.filter).pack(fill="x")
        self.filter.trace_add("write", lambda *_: self.refresh())
        scroll = ttk.Scrollbar(queue)
        scroll.pack(side="right", fill="y")
        self.sort_col = None
        self.sort_reverse = False
        self.table = ttk.Treeview(queue, columns=("title", "artist", "cover"), show="headings",
                                  selectmode="browse", height=5, yscrollcommand=scroll.set)
        scroll.configure(command=self.table.yview)
        self.table.tag_configure("remote", foreground="#a7e0da")
        for col, text, width in (("title", "Title", 190), ("artist", "Artist", 115), ("cover", "Art / PS5", 72)):
            self.table.heading(col, text=text, anchor="w", command=lambda c=col: self.sort_queue(c))
            self.table.column(col, width=width, anchor="w", stretch=col != "cover")
        self.table.pack(fill="both", expand=True)
        self.table.bind("<<TreeviewSelect>>", self.select_song)
        self.table.bind("<Return>", self.play_song)
        self.table.bind("<Double-1>", self.play_song)

        edit = tk.Frame(work, bg=panel, padx=14, pady=12)
        edit.grid(row=0, column=1, sticky="nsew")
        tk.Label(edit, text="SELECTED TRACK", fg=coral, bg=panel).pack(anchor="w")
        hero = tk.Frame(edit, bg=panel)
        hero.pack(fill="x", pady=10)
        artbox = tk.Frame(hero, width=84, height=84, bg=panel)
        artbox.pack(side="left", padx=(0, 10))
        self.art = tk.Label(artbox, text="No cover", bg="#38303f", fg=coral)
        self.art.place(relwidth=1, relheight=1)
        self.track_name = tk.StringVar(value="Select a track")
        self.track_artist = tk.StringVar()
        tk.Label(hero, textvariable=self.track_name, wraplength=180, justify="left", bg=panel,
                 fg=ink, font=("", 12, "bold")).pack(anchor="w")
        tk.Label(hero, textvariable=self.track_artist, bg=panel, fg="#c8bdce").pack(anchor="w")
        self.remote_info = tk.Frame(edit, bg=panel)
        tk.Label(self.remote_info, text="PS5 only", fg="#a7e0da", bg=panel,
                 font=("", 11, "bold")).pack(anchor="w")
        self.remote_filename = tk.Label(self.remote_info, bg=panel, fg=ink, justify="left", wraplength=275)
        self.remote_filename.pack(anchor="w", pady=6)
        label(self.remote_info, "Download a copy to edit tags or artwork.", wraplength=270,
              justify="left").pack(anchor="w", pady=(4, 10))
        ttk.Button(self.remote_info, text="Compare with PS5", style="Accent.TButton",
                   command=self.show_remote_compare).pack(anchor="w")
        self.editor_fields = tk.Frame(edit, bg=panel)
        self.editor_fields.pack(fill="both", expand=True)
        edit = self.editor_fields
        self.title_var, self.artist_var, self.cover_var = tk.StringVar(), tk.StringVar(), tk.StringVar()
        self.auto_match = tk.BooleanVar(value=self.saved_settings.get("auto_match", True))
        for text, var in (("Search title", self.title_var), ("Search artist", self.artist_var)):
            label(edit, text).pack(anchor="w")
            entry = ttk.Entry(edit, textvariable=var)
            entry.pack(fill="x", pady=(2, 7))
            entry.bind("<FocusIn>", self.remember_edit_target)
            entry.bind("<KeyRelease>", self.capture_edit_draft)
            entry.bind("<FocusOut>", self.capture_edit_draft)
        matches = tk.Frame(edit, bg=panel)
        matches.pack(anchor="w", pady=4)
        ttk.Button(matches, text="Find metadata + cover", style="Accent.TButton",
                   command=self.fetch_cover).pack(side="left")
        ttk.Button(matches, text="Match all", command=self.lookup_all).pack(side="left", padx=5)
        ttk.Checkbutton(edit, text="Review every match", variable=self.review_every).pack(anchor="w")
        images = tk.Frame(edit, bg=panel)
        images.pack(anchor="w", pady=(4, 0))
        ttk.Button(images, text="Choose image…", command=self.choose_cover).pack(side="left")
        ttk.Button(images, text="Remove cover", command=self.clear_cover).pack(side="left", padx=5)
        label(edit, "Edit the search fields, then find a match.\nBuild also saves your manual edits.").pack(anchor="w", pady=7)
        self.cover_var.trace_add("write", lambda *_: self.draw_cover())

    def clean_checks(self, size=14):
        """Checkbox pictures: a soft dark box, coral with a tick when selected."""
        images = {}
        scale = 4
        for selected in (False, True):
            big = Image.new("RGBA", (size * scale, size * scale), (0, 0, 0, 0))
            draw = ImageDraw.Draw(big)
            box = (scale, scale, size * scale - scale, size * scale - scale)
            if selected:
                draw.rounded_rectangle(box, radius=3 * scale, fill="#ff9b90")
                draw.line([(4 * scale, 7 * scale), (6.2 * scale, 9.4 * scale), (10.4 * scale, 4.6 * scale)],
                          fill="#291b22", width=int(1.7 * scale), joint="curve")
            else:
                draw.rounded_rectangle(box, radius=3 * scale, fill="#2c2734", outline="#5a4d63",
                                       width=scale)
            images[selected] = ImageTk.PhotoImage(
                big.resize((size, size), Image.Resampling.LANCZOS), master=self)
        self.check_photos = images
        return images

    def draw_cover(self):
        self.cover_photo = None
        if self.cover_var.get():
            try:
                with Image.open(self.cover_var.get()) as image:
                    image.thumbnail((84, 84), Image.Resampling.LANCZOS)
                    self.cover_photo = ImageTk.PhotoImage(image.copy())
            except (ValueError, OSError):
                pass
        self.art.configure(image=self.cover_photo or "", text="" if self.cover_photo else "No cover")

    def sort_queue(self, column):
        self.sort_reverse = self.sort_col == column and not self.sort_reverse
        self.sort_col = column
        self.refresh()

    def mark_nav(self, name):
        for text, button in getattr(self, "nav_buttons", {}).items():
            active = (text == "TV Stations") if name == "tv" else (text == "Radio Stations")
            button.configure(bg="#3a3446" if active else "#24202f", fg="#ffaaa1" if active else "#f5eff2")

    def switch_view(self, name):
        """Show the radio stations or TV channels inside the main window."""
        if self.jf_working:
            self.tv_status.set("Jellyfin is working. Wait for it to finish before switching views.")
            return
        self.mark_nav(name)
        if self.status.get().startswith("PS5 only ·"):
            self.status.set("Ready")
        view = getattr(self, "view_tv", None)
        if view is not None:
            view.destroy()
            self.view_tv = None
        for child in self.view_area.winfo_children():
            child.pack_forget()
        if name == "tv":
            self.radio_footer.pack_forget()
            self.view_tv = self.tv_view()
            self.view_tv.pack(fill="both", expand=True)
        else:
            self.radio_footer.pack(side="bottom", fill="x", before=self.view_area)
            self.queue_view.pack(fill="both", expand=True)

    def update_destination(self):
        user = self.login.get("username") or "Anonymous"
        server = f"PS5 FTP   {self.host.get() or 'Set up connection'}:{self.port} · {user}\n"
        station = self.build_target.get()
        if station != "Leonida Play":
            self.destination.set(server + f"Radio station   {MUSIC_STATIONS_DIR}/{station}")
        else:
            self.destination.set(server + self.remote_path.get())

    def target_choices(self):
        names = self.station_names()
        if self.build_target.get() not in ["Leonida Play"] + names:
            self.build_target.set("Leonida Play")
        return ["Leonida Play"] + names

    def refresh_targets(self):
        if hasattr(self, "tab_row"):
            self.draw_target_tabs()
        self.update_destination()

    def station_card_counts(self, path, name):
        if name in self.queues:
            return len(self.queues[name]) + len(self.remote_only(name))
        files = ([p / "song.mp3" for p in path.iterdir() if (p / "song.mp3").is_file()]
                 if name == "Leonida Play" and path.is_dir() else station_audio_files(path))
        return len(set(files) | set(self.remote_tracks.get(name, {})))

    def update_station_card(self, name, total, width=None):
        button = self.station_buttons.get(name)
        if button is None:
            return
        self.station_counts[name] = total
        width = width or button.winfo_width()
        suffix = f"   ·   {total} track{'s' if total != 1 else ''}" if width >= 200 else f"  ·  {total}"
        prefix = "●  " if name == self.build_target.get() else ""
        short = name
        for length in range(len(name), 4, -1):
            if self.tk.call("font", "measure", button["font"], prefix + short + suffix) <= width - 25:
                break
            short = name[:length-4] + "…" + name[-2:]
        button.configure(text=prefix + short + suffix)

    def draw_target_tabs(self):
        """Keep the track list visible even with all eight stations."""
        row = self.tab_row
        for child in row.winfo_children():
            child.destroy()
        bg, panel, ink, coral = "#14141e", "#201d2a", "#f5eff2", "#ffaaa1"
        active = self.build_target.get()
        cards = tk.Frame(row, bg=bg)
        cards.pack(fill="x")
        names = self.station_names()
        columns = 3 if len(names) >= 6 else 2
        for col in range(columns):
            cards.columnconfigure(col, weight=1, uniform="station")
        self.station_buttons = {}
        self.station_counts = {}

        def button_for(name, path, index):
            self.station_counts[name] = self.station_card_counts(path, name)
            chosen = name == active
            button = tk.Button(cards, width=1, relief="flat", anchor="w", padx=6, pady=2,
                               bg="#3a3446" if chosen else panel,
                               fg=coral if chosen else "#c8bdce", activebackground="#4b425a",
                               activeforeground=ink, cursor="hand2",
                               command=lambda chosen_name=name: self.pick_target(chosen_name))
            button.grid(row=index // columns, column=index % columns, sticky="ew", padx=(0, 6), pady=(0, 4))
            self.station_buttons[name] = button
            button.bind("<Configure>", lambda event: self.update_station_card(
                name, self.station_counts[name], event.width))
            button.bind("<Button-3>", lambda event, chosen_name=name: self.station_menu(chosen_name, event))

        button_for("Leonida Play", self.last_output_dir, 0)
        for index, name in enumerate(names, 1):
            button_for(name, self.station_dir / name, index)

    def station_menu(self, name, event=None):
        self.pick_target(name)
        if hasattr(self, "_station_menu"):
            self._station_menu.destroy()
        self._station_menu = menu = tk.Menu(self, tearoff=False)
        folder = self.last_output_dir if name == "Leonida Play" else self.station_dir / name
        if name != "Leonida Play" and folder.is_dir():
            menu.add_command(label="Rename…", command=self.rename_station_inline)
            menu.add_command(label="Delete…", command=self.delete_station_inline)
            menu.add_command(label="Artwork…", command=self.artwork_inline)
            menu.add_separator()
        if name == "Leonida Play":
            menu.add_command(label="Open builds", command=self.show_local_library)
        menu.add_command(label="Add audio folder…", command=self.add_audio_folder)
        menu.add_command(label="Refresh PS5 listings", command=self.startup_sync)
        menu.add_command(label="Reload from folder", command=self.reload_target)
        menu.add_command(label="Sync to PS5", command=lambda: self.sync_target_inline("up"))
        menu.add_command(label="Pull from PS5", command=lambda: self.sync_target_inline("down"))
        menu.add_command(label="Compare with PS5…", command=self.show_remote_compare)
        menu.add_command(label="Open folder", command=lambda: self.open_folder(folder))
        menu.tk_popup(*(self.winfo_pointerxy() if event is None else (event.x_root, event.y_root)))

    def pick_target(self, name):
        if name == self.build_target.get():
            return
        self.queues[self.build_target.get()] = self.songs
        self.build_target.set(name)
        if name not in self.queues:
            self.queues[name] = self.load_target_songs(name)
        self.songs = self.queues[name]
        self.selected_song_path = None
        self.editing_song_path = None
        self.filter.set("")
        self.refresh_targets()
        self.activity.set(name)
        if self.status.get().startswith("PS5 only ·"):
            self.status.set("Ready")
        self.save_settings()

    def load_target_songs(self, name):
        """The songs already in a target, so each tab shows only its own."""
        songs = []
        if name == "Leonida Play":
            root = self.last_output_dir
            for folder in sorted(root.iterdir()) if root.is_dir() else []:
                if not (folder.is_dir() and (folder / "song.mp3").is_file()):
                    continue
                try:
                    info = json.loads((folder / "info.json").read_text(encoding="utf-8"))
                except (OSError, ValueError, TypeError):
                    info = {}
                if not isinstance(info, dict):
                    info = {}
                cover = next((p for p in (folder / "cover.jpg", folder / "cover.jpeg", folder / "cover.png")
                              if p.is_file()), None)
                songs.append(dict(path=folder / "song.mp3", title=info.get("title") or folder.name,
                                  artist=info.get("artist") or "", cover=str(cover) if cover else "",
                                  matched=True))
        else:
            files = sorted(station_audio_files(self.station_dir / name),
                           key=lambda p: (p.suffix.lower() != ".mp3", p.name.casefold()))
            seen = set()
            for path in files:
                identity = song_identity(path)
                if identity in seen:
                    continue
                seen.add(identity)
                artist, title = split_song_name(path.stem)
                songs.append(dict(path=path, title=title or path.stem, artist=artist, cover="",
                                  matched=True))
        return songs

    def reload_target(self):
        name = self.build_target.get()
        self.queues[name] = self.load_target_songs(name)
        self.songs = self.queues[name]
        self.selected_song_path = None
        self.refresh()
        self.refresh_targets()

    def station_names(self):
        names = {path.name.casefold(): path.name for path in self.station_folders()}
        for name in self.remote_tracks:
            names.setdefault(name.casefold(), name)
        names.pop("leonida play", None)
        return sorted(names.values(), key=str.casefold)

    def station_folders(self):
        return ([p for p in sorted(self.station_dir.iterdir(), key=lambda p: p.name.casefold())
                 if p.is_dir() and not p.name.startswith(".")] if self.station_dir.is_dir() else [])

    def new_station_inline(self):
        if len(self.station_names()) >= MAX_STATIONS:
            messagebox.showinfo("Station limit", f"The mod shows up to {MAX_STATIONS} stations.")
            return
        name = simpledialog.askstring("New station", "Station name:", parent=self)
        if not name:
            return
        try:
            name = sanitize_station_name(name, self.station_names())
        except ValueError as error:
            messagebox.showerror("Station name", str(error))
            return
        (self.station_dir / name).mkdir(parents=True, exist_ok=True)
        self.pick_target(name)

    def rename_station_inline(self):
        current = self.build_target.get()
        if current == "Leonida Play":
            return
        name = simpledialog.askstring("Rename station", "Station name:", initialvalue=current, parent=self)
        if not name or name == current:
            return
        try:
            name = sanitize_station_name(name, [n for n in self.station_names() if n != current])
        except ValueError as error:
            messagebox.showerror("Station name", str(error))
            return
        (self.station_dir / current).rename(self.station_dir / name)
        if current in self.queues:
            self.queues[name] = self.queues.pop(current)
        self.build_target.set(name)
        self.refresh_targets()
        self.save_settings()

    def delete_station_inline(self):
        current = self.build_target.get()
        if current == "Leonida Play":
            return
        folder = self.station_dir / current
        if messagebox.askyesno(
                "Delete station", f"Delete “{current}” and its {len(station_audio_files(folder))} "
                "song(s) from this PC?\n\nThe PS5 copy is kept.", parent=self) if folder.is_dir() else True:
            shutil.rmtree(folder, ignore_errors=True)
            self.queues.pop(current, None)
            self.build_target.set("Leonida Play")
            self.songs = self.queues.setdefault("Leonida Play", [])
            self.refresh()
            self.refresh_targets()
            self.save_settings()

    def artwork_inline(self):
        current = self.build_target.get()
        if current == "Leonida Play":
            return
        path = filedialog.askopenfilename(
            parent=self, title="Station artwork (the wheel tile)",
            filetypes=[("Pictures", "*.png *.jpg *.jpeg *.gif *.webp"), ("All files", "*.*")])
        if not path:
            return
        try:
            write_cover(Path(path).read_bytes(), self.station_dir / current / "station.png")
        except (OSError, ValueError) as error:
            messagebox.showerror("Artwork failed", str(error))
            return
        self.status.set(f"Saved station artwork for {current}.")

    def set_aside_duplicate(self, folder, path):
        backup = self.station_dir / ".Duplicates" / folder.name
        backup.mkdir(parents=True, exist_ok=True)
        target, number = backup / path.name, 2
        while target.exists():
            target = backup / f"{path.stem} ({number}){path.suffix}"
            number += 1
        shutil.move(str(path), target)
        return target

    def show_remote_compare(self):
        """List the PS5's files for the selected tab, without downloading them."""
        target = self.build_target.get()
        if target == "Leonida Play":
            folder, remote_root = self.last_output_dir, self.remote_path.get().strip()
        else:
            folder, remote_root = self.station_dir / target, f"{MUSIC_STATIONS_DIR}/{target}"
        host = self.host.get().strip()
        if not host:
            self.settings()
            host = self.host.get().strip()
        if not host:
            return
        user, password = self.login.get("username", ""), self.login.get("password", "")
        try:
            with self.ftp_login(host, user, password, self.port) as ftp:
                remote = self.remote_files(ftp, remote_root)
        except Exception as error:
            messagebox.showerror("Could not read the PS5", str(error))
            return
        local = ({path.relative_to(folder).as_posix(): path.stat().st_size
                  for path in Path(folder).rglob("*") if path.is_file()}
                 if Path(folder).is_dir() else {})
        dialog = tk.Toplevel(self)
        dialog.title(f"PS5 files · {target}")
        dialog.configure(bg="#14141e")
        dialog.geometry("720x460")
        dialog.transient(self)
        bg, bar, ink = "#14141e", "#24202f", "#f5eff2"
        head = tk.Frame(dialog, bg=bar, padx=16, pady=10)
        head.pack(fill="x")
        tk.Label(head, text=f"{target} on {host}", fg=ink, bg=bar,
                 font=("Segoe UI", 13, "bold")).pack(anchor="w")
        tk.Label(head, text=f"{remote_root} · {len(remote)} file(s). Nothing is downloaded until you ask.",
                 fg="#c8bdce", bg=bar).pack(anchor="w")
        listing = tk.Frame(dialog, bg=bg, padx=14, pady=10)
        listing.pack(fill="both", expand=True)
        table = ttk.Treeview(listing, columns=("file", "size", "local"), show="headings",
                             selectmode="extended")
        for name, text, width in (("file", "File", 420), ("size", "Size", 90), ("local", "On this PC", 110)):
            table.heading(name, text=text, anchor="w")
            table.column(name, width=width, anchor="w", stretch=name == "file")
        scroll = ttk.Scrollbar(listing, command=table.yview)
        table.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        table.pack(fill="both", expand=True)
        for name in sorted(remote):
            state = ("In sync" if local.get(name) == remote[name]
                     else "Changed" if name in local else "On PS5 only")
            table.insert("", "end", iid=name, values=(name, human_size(remote[name]), state))
        buttons = tk.Frame(dialog, bg=bg, padx=14, pady=8)
        buttons.pack(fill="x")

        def download():
            names = set(table.selection())
            if not names:
                return
            try:
                with self.ftp_login(host, user, password, self.port) as ftp:
                    got, skipped = self.sync_library_down(ftp, remote_root, folder, only=names)
            except Exception as error:
                messagebox.showerror("Download failed", str(error))
                return
            dialog.destroy()
            self.reload_target()
            self.status.set(f"Downloaded {got} file(s); {skipped} were already up to date.")

        def delete():
            names = list(table.selection())
            if not names or not messagebox.askyesno(
                    "Delete from the PS5", f"Permanently delete {len(names)} file(s) from\n{remote_root}?",
                    parent=dialog):
                return
            deleted = 0
            try:
                with self.ftp_login(host, user, password, self.port) as ftp:
                    for name in names:
                        parts = name.split("/")
                        ftp.cwd(remote_root)
                        for part in parts[:-1]:
                            ftp.cwd(part)
                        ftp.delete(parts[-1])
                        deleted += 1
            except Exception as error:
                messagebox.showerror("Delete failed", str(error))
                return
            dialog.destroy()
            self.status.set(f"Deleted {deleted} file(s) from the PS5.")
            self.startup_sync()

        ttk.Button(buttons, text="Download selected", style="Accent.TButton",
                   command=download).pack(side="left")
        ttk.Button(buttons, text="Delete selected from PS5…", style="Danger.TButton",
                   command=delete).pack(side="left", padx=6)
        ttk.Button(buttons, text="Close", command=dialog.destroy).pack(side="right")

    def local_sizes(self, folder):
        folder = Path(folder)
        if not folder.is_dir():
            return {}
        return {path.relative_to(folder).as_posix(): path.stat().st_size
                for path in folder.rglob("*") if path.is_file()}

    @staticmethod
    def remote_station_names(ftp):
        try:
            ftp.cwd(MUSIC_STATIONS_DIR)
            entries = ftp.nlst()
        except ftplib.error_perm:
            return []
        names = []
        for entry in entries:
            name = entry.rstrip("/").split("/")[-1]
            if (not name or name.startswith(".") or name.casefold() == "leonida play"
                    or re.search(r'[\\:*?"<>|\x00-\x1f]', name) or name.endswith((" ", "."))):
                continue
            try:
                ftp.cwd(f"{MUSIC_STATIONS_DIR}/{name}")
            except ftplib.error_perm:
                continue
            names.append(name)
        return names

    def remote_only(self, name):
        local = {s["path"] for s in self.queues.get(name, [])}
        return [s for path, s in self.remote_tracks.get(name, {}).items() if path not in local]

    def startup_sync(self):
        """Read directory listings only. The worker never calls Tk or transfers media."""
        host = self.host.get().strip()
        if not host or getattr(self, "_busy", False) or getattr(self, "_listing", False):
            return
        result = SimpleQueue()
        self._listing = True
        user, password = self.login.get("username", ""), self.login.get("password", "")
        port, player, root = self.port, self.remote_path.get().strip(), self.last_output_dir
        self.status.set("Checking the PS5…")

        def work():
            tracks, movies = {}, None
            try:
                with self.ftp_login(host, user, password, port) as ftp:
                    for name in self.remote_station_names(ftp):
                        ftp.cwd(f"{MUSIC_STATIONS_DIR}/{name}")
                        tracks[name] = {}
                        for entry in sorted(ftp.nlst(), key=natural_key):
                            filename = entry.split("/")[-1]
                            path = self.station_dir / name / filename
                            if path.suffix.lower() in AUDIO_TYPES and not filename.startswith("."):
                                artist, title = split_song_name(path.stem)
                                tracks[name][path] = dict(title=title, artist=artist, cover="", path=path)
                    movies = {n: size for n, size in self.remote_files(ftp, TV_MEDIA_DIR).items()
                              if "/" not in n and Path(n).suffix.lower() in VIDEO_TYPES}
                    tracks["Leonida Play"] = {}
                    for relative in sorted(self.remote_files(ftp, player), key=natural_key):
                        if relative.lower().endswith("/song.mp3"):
                            path = root / relative
                            tracks["Leonida Play"][path] = dict(title=path.parent.name, artist="",
                                                                cover="", path=path)
            except Exception:
                result.put(None)
            else:
                result.put((tracks, movies))

        def apply():
            if result.empty():
                self.after(30, apply)
                return
            self._listing = False
            if (host, port, player, root) != (self.host.get().strip(), self.port,
                                               self.remote_path.get().strip(), self.last_output_dir):
                return
            data = result.get()
            if data is not None:
                self.remote_tracks, self.remote_movies = data
                self.refresh_targets()
                self.refresh()
                if getattr(self, "view_tv", None) is not None:
                    self.view_tv.event_generate("<<TvSyncRefresh>>")
            if self.status.get() == "Checking the PS5…":
                self.status.set("PS5 unavailable · showing PC files" if data is None else
                                f"PS5 checked · {len(self.station_buttons)} stations · "
                                f"{len(self.remote_movies)} movies on PS5")

        threading.Thread(target=work, daemon=True).start()
        self.after(30, apply)

    def sync_all(self, quiet=False, scope="all"):
        """Use the same radio and TV operations individually or together."""
        if getattr(self, "_busy", False) or self.jf_working:
            self.status.set("Still working on the last action…")
            return
        host = self.host.get().strip()
        if not host:
            self.settings()
            host = self.host.get().strip()
        if not host:
            return
        radio, tv = scope != "tv", scope != "radio"
        entries, blocked = [], []
        if tv:
            if not self.tv_channels:
                self.load_tv_channels()
            streams = [dict(c) for c in self.tv_channels if c["source"].startswith(("http://", "https://"))]
        def confirm_playlist():
            if quiet:
                return False
            warning = ("The PS5 needs your saved Jellyfin key to play these streams directly. "
                       "FTP sends it unencrypted and the playlist stores it in plain text. "
                       "Only continue on a trusted network.\n\n"
                       if any(jellyfin_ref(c["source"]) for c in entries) else "")
            def ask():
                return messagebox.askyesno("Update PS5 channels?",
                    f"Update {len(entries)} stream(s) in {TV_PLAYLIST}?\n"
                    + (f"Skipped: {', '.join(c['name'] for c in blocked[:8])}"
                       + ("…" if len(blocked) > 8 else "") + ".\n"
                       "Check the Leonida Live plugin and Jellyfin key.\n" if blocked else "")
                    + "\n" + warning + "No keeps the current playlist. Movie sync continues.", parent=self)
            if threading.current_thread() is threading.main_thread():
                return ask()
            answer = SimpleQueue()
            def prompt():
                approved = False
                try:
                    approved = ask()
                finally:
                    answer.put(approved)
            self.after(0, prompt)
            return answer.get()
        self._busy = True
        self.configure(cursor="watch")
        def status(text):
            self.status.set(text)
        status("Connecting to the PS5…")
        self.update_idletasks()
        user, password = self.login.get("username", ""), self.login.get("password", "")

        def report(text, done, total):
            if threading.current_thread() is not threading.main_thread():
                self.after(0, lambda: report(text, done, total))
                return
            status(text)
            if tv and getattr(self, "view_tv", None) and total:
                self.tv_meter.configure(value=100 * done / total)
            self.progress(text, done, total)

        targets = [("Leonida Play", self.last_output_dir, self.remote_path.get().strip())]
        targets += [(path.name, path, f"{MUSIC_STATIONS_DIR}/{path.name}")
                    for path in self.station_folders()]

        def work():
            summary, errors = [], []
            if radio:
                try:
                    up = down = 0
                    with self.ftp_login(host, user, password, self.port) as ftp:
                        known = {label.casefold() for label, _, _ in targets}
                        targets.extend((n, self.station_dir / n, f"{MUSIC_STATIONS_DIR}/{n}")
                                       for n in self.remote_station_names(ftp) if n.casefold() not in known)
                        for label, folder, remote in targets:
                            report(f"Syncing {label}…", 0, 1)
                            sent, _ = self.sync_library_up(ftp, folder, remote, report)
                            got, _ = self.sync_library_down(ftp, remote, folder, report)
                            up += sent
                            down += got
                    summary.append(f"Radio: {up} sent, {down} received")
                except Exception as error:
                    errors.append(f"Radio: {error}")
                    summary.append("Radio failed")
            if tv:
                step = "connecting"
                try:
                    report("Checking Jellyfin live TV support…", 0, 1)
                    self.live_plugins = discover_live_plugins(streams)
                    entries.extend(self.playback_playlist(streams))
                    blocked.extend(c for c in streams if not ps5_stream_url(c["source"], self.live_plugins))
                    report("Syncing TV…", 0, 1)
                    approved = False
                    previous = None
                    if entries:
                        step = "checking playlist"
                        with self.ftp_login(host, user, password, self.port) as ftp:
                            previous = self.read_tv_playlist(ftp)
                        if blocked and b"/Leonida/Live/" in (previous or b""):
                            raise ValueError("Existing live links kept. Check Jellyfin and the Leonida Live plugin.")
                        # Do not leave an FTP session idle while the confirmation is open.
                        if previous != render_m3u(entries).encode("utf-8"):
                            approved = confirm_playlist()
                    step = "reconnecting" if entries else "connecting"
                    with self.ftp_login(host, user, password, self.port) as ftp:
                        step = "reading TV folders"
                        def tv_progress(text, done, total):
                            nonlocal step
                            step = text
                            report(text, done, total)
                        sent, got = self.sync_tv_media(ftp, tv_progress, entries,
                                                       lambda data: approved and data == previous)
                    summary.append(f"TV: {sent} sent, {got} received")
                    if entries:
                        summary.append("Playlist kept" if self.playlist_declined else
                                       f"{len(entries)} in playlist")
                except Exception as error:
                    reason = str(error) or type(error).__name__
                    errors.append(f"TV: {step}\n{reason}")
                    summary.append(f"TV: {step} failed ({reason[:45]})")
                if blocked:
                    live_count = sum(1 for c in blocked if (ref := jellyfin_ref(c["source"])) and ref[2] != JF_EMPTY)
                    if live_count:
                        summary.append(f"{live_count} live: plugin unavailable")
                    if len(blocked) > live_count:
                        summary.append(f"{len(blocked) - live_count} need a key")

            def done():
                self.finish_sync()
                message = " · ".join(summary)
                status(message)
                self.progress(message, 0 if errors else 1, 1)
                if tv and getattr(self, "view_tv", None):
                    self.tv_meter.configure(value=0 if errors else 100)
                if errors and not quiet:
                    messagebox.showerror("Sync incomplete", "\n".join(errors))
            self.after(0, done)

        threading.Thread(target=work, daemon=True).start()
        return True

    def finish_sync(self):
        self._busy = False
        self.configure(cursor="")
        self.update_idletasks()
        for name, songs in self.queues.items():
            known = {song["path"] for song in songs}
            songs.extend(song for song in self.load_target_songs(name) if song["path"] not in known)
        self.refresh_targets()
        self.refresh()
        self.load_tv_channels()
        if getattr(self, "view_tv", None) is not None:
            self.view_tv.event_generate("<<TvSyncRefresh>>")

    def sync_tv_media(self, ftp, progress=None, entries=(), confirm=None):
        """Sync missing movies both ways and publish the confirmed stream list."""
        self.tv_media_dir.mkdir(parents=True, exist_ok=True)
        self.playlist_declined = False
        # A local copy already in the queue's library folder is the same file;
        # don't download it a second time into the TV folder.
        already = {path.name: path.stat().st_size
                   for base in (self.last_output_dir,)
                   if base.is_dir() for path in base.glob("*.ts") if path.is_file()}
        remote_playlist = {}
        data = self.read_tv_playlist(ftp, legacy=not entries and not self.tv_playlist_path.exists())
        if data is not None:
            remote_playlist = {"tv.m3u": len(data)}
        remote = self.remote_files(ftp, TV_MEDIA_DIR)
        remote = {n: size for n, size in remote.items() if "/" not in n and Path(n).suffix.lower() in VIDEO_TYPES}
        remote.update(remote_playlist)
        local = {p.name: p.stat().st_size for p in self.tv_media_dir.iterdir()
                 if p.is_file() and p.suffix.lower() == ".ts"}
        for name, size in already.items():
            local.setdefault(name, size)
        local_playlist = self.tv_playlist_path
        if entries:
            local["tv.m3u"] = 0
        got = sent = 0
        excluded = self.removed_tv_videos()
        names = sorted((n for n in set(remote) | set(local) if n.casefold() not in excluded),
                       key=lambda n: (n != "tv.m3u", n))
        conflicts = []
        for index, name in enumerate(names):
            if name == "tv.m3u":
                if progress:
                    progress("TV playlist", index, len(names))
                if entries:
                    payload = render_m3u(entries).encode("utf-8")
                    if payload != data:
                        if not confirm or not confirm(data):
                            self.playlist_declined = True
                            self.synced_streams = set((data or b"").decode("utf-8", "replace").splitlines())
                            continue
                        if progress:
                            progress("creating m3u folder", index, len(names))
                        self.ensure_remote_folder(ftp, TV_PLAYLIST_DIR)
                        if progress:
                            progress("uploading tv.m3u", index, len(names))
                        ftp.storbinary("STOR tv.m3u", io.BytesIO(payload))
                        if ftp.size("tv.m3u") != len(payload):
                            raise OSError("Incomplete playlist upload")
                        sent += 1
                    self.synced_streams = {c["source"] for c in entries}
                    continue
                self.synced_streams = set(data.decode("utf-8", "replace").splitlines())
                if not local_playlist.exists():
                    local_playlist.parent.mkdir(parents=True, exist_ok=True)
                    text = data.decode("utf-8", "replace")
                    local_playlist.write_text("\n".join(jellyfin_draft(line) for line in text.split("\n")),
                                              encoding="utf-8")
                    got += 1
                continue
            size = remote.get(name)
            local_file = self.tv_media_dir / Path(name)
            if not local_file.is_file() and name in already and size is None:
                local_file = self.last_output_dir / name
            if progress:
                progress(f"TV: {name}", index, len(names))
            if size is None:
                if local_file.is_file():
                    self.ensure_remote_folder(ftp, TV_MEDIA_DIR)
                    with local_file.open("rb") as stream:
                        ftp.storbinary(f"STOR {name}", stream, blocksize=256 * 1024)
                    sent += 1
            elif (not local_file.is_file() or local_file.stat().st_size != size) \
                    and already.get(Path(name).name) != size:
                if local_file.exists() or name in already:
                    conflicts.append(name)
                    continue
                local_file.parent.mkdir(parents=True, exist_ok=True)
                ftp.cwd(TV_MEDIA_DIR)
                with tempfile.TemporaryDirectory(dir=local_file.parent) as temp:
                    partial = Path(temp) / "download.part"
                    with partial.open("wb") as stream:
                        ftp.retrbinary(f"RETR {Path(name).name}", stream.write)
                    if partial.stat().st_size != size:
                        raise OSError(f"Incomplete download: {name}")
                    partial.rename(local_file)
                got += 1
        self.remote_movies = {n: remote.get(n, local.get(n)) for n in set(names) | set(remote)
                              if n != "tv.m3u"}
        if conflicts:
            raise ValueError("Different movie sizes. Both copies kept: " + ", ".join(conflicts[:5]))
        return sent, got

    @staticmethod
    def read_tv_playlist(ftp, legacy=False):
        for folder in ([TV_PLAYLIST_DIR, "/data/leonida"] if legacy else [TV_PLAYLIST_DIR]):
            try:
                ftp.cwd(folder)
                data = io.BytesIO()
                ftp.retrbinary("RETR tv.m3u", data.write)
                return data.getvalue()
            except ftplib.error_perm as error:
                if not str(error).startswith("550"):
                    raise
        return None

    def auto_sync_status(self):
        """Quietly compare the selected tab with the PS5 and say how it stands."""
        host = self.host.get().strip()
        if not host:
            return
        target = self.build_target.get()
        if target == "Leonida Play":
            folder, remote_root = self.last_output_dir, self.remote_path.get().strip()
        else:
            folder, remote_root = self.station_dir / target, f"{MUSIC_STATIONS_DIR}/{target}"
        user, password = self.login.get("username", ""), self.login.get("password", "")
        ticket = getattr(self, "_sync_ticket", 0) + 1
        self._sync_ticket = ticket

        def show(message):
            if ticket == self._sync_ticket:
                self.status.set(message)

        def work():
            try:
                with self.ftp_login(host, user, password, self.port) as ftp:
                    remote = self.remote_files(ftp, remote_root)
            except Exception:
                self.after(0, lambda: show(f"PS5 unreachable · {host}:{self.port}"))
                return
            local = self.local_sizes(folder)
            changed = sum(1 for name, size in local.items() if remote.get(name) != size)
            extra = sum(1 for name in remote if name not in local)
            if changed or extra:
                parts = ([f"{changed} to send"] if changed else []) + \
                        ([f"{extra} only on the PS5"] if extra else [])
                message = f"{target} · " + ", ".join(parts)
            else:
                message = f"{target} · in sync with the PS5"
            self.after(0, lambda: show(message))

        threading.Thread(target=work, daemon=True).start()

    def open_folder(self, path):
        path.mkdir(parents=True, exist_ok=True)
        if hasattr(os, "startfile"):
            os.startfile(path)
        else:
            webbrowser.open(path.as_uri())

    def sync_target_inline(self, direction):
        if getattr(self, "_busy", False):
            self.status.set("Still working on the last action…")
            return
        self._busy = True
        self.configure(cursor="watch")
        self.update_idletasks()
        try:
            self._sync_target_inline(direction)
        finally:
            self._busy = False
            self.configure(cursor="")

    def _sync_target_inline(self, direction):
        current = self.build_target.get()
        if current == "Leonida Play":
            folder, remote = self.last_output_dir, self.remote_path.get().strip()
        else:
            folder, remote = self.station_dir / current, f"{MUSIC_STATIONS_DIR}/{current}"
        host = self.host.get().strip()
        if not host:
            self.settings()
            host = self.host.get().strip()
        if not host:
            return
        user, password = self.login.get("username", ""), self.login.get("password", "")
        report = lambda text, done, total: self.progress(f"{current}: {text}", done, total)
        try:
            with self.ftp_login(host, user, password, self.port) as ftp:
                if direction == "up":
                    sent, skipped = self.sync_library_up(ftp, folder, remote, report)
                    self.status.set(f"{current}: {sent} file(s) sent, {skipped} already up to date.")
                else:
                    got, skipped = self.sync_library_down(ftp, remote, folder, report)
                    self.status.set(f"{current}: {got} file(s) downloaded, {skipped} already up to date.")
                    self.reload_target()
        except Exception as error:
            self.status.set("Sync failed.")
            messagebox.showerror("Sync failed", str(error))

    def settings(self):
        dialog = tk.Toplevel(self)
        dialog.title("Settings · Leonida Media Builder")
        dialog.configure(bg="#14141e")
        dialog.transient(self)
        form = ttk.Frame(dialog, padding=16)
        form.pack(fill="both", expand=True)
        form.columnconfigure(1, weight=1)
        ttk.Label(form, text="PS5 FTP", font=("", 14, "bold")).grid(row=0, column=0, sticky="w")
        def field(row, text, value, column=0, width=34, **options):
            var = tk.StringVar(dialog, value=value)
            ttk.Label(form, text=text).grid(row=row, column=column, sticky="w", padx=6)
            entry = ttk.Entry(form, textvariable=var, width=width, **options)
            entry.grid(row=row, column=column+1, sticky="ew", pady=3)
            return var, entry

        host, _ = field(1, "PS5 IP", self.host.get())
        port, _ = field(1, "Port", str(self.port), column=2, width=6)
        user, user_box = field(4, "Username", self.login.get("username", ""))
        password, _ = field(5, "Password", self.login.get("password", ""), show="•")
        anon = tk.BooleanVar(value=not user.get())
        def login_mode():
            user_box.configure(state="disabled" if anon.get() else "normal")
        ttk.Checkbutton(form, text="Use anonymous login", variable=anon, command=login_mode).grid(row=3, column=1, sticky="w")
        login_mode()
        remember = tk.BooleanVar(value=bool(self.saved_login(host.get(), self.port)))
        ttk.Checkbutton(form, text="Remember login securely", variable=remember,
                        state="normal" if keyring else "disabled").grid(row=6, column=1, sticky="w")
        # Never carry one console's password into a different endpoint.
        def endpoint_changed(*_):
            password.set("")
            remember.set(False)
        host.trace_add("write", endpoint_changed)
        port.trace_add("write", endpoint_changed)
        target, _ = field(7, "Remote music folder", self.remote_path.get())
        output, _ = field(8, "Local build folder", str(self.last_output_dir))
        def browse():
            path = filedialog.askdirectory(parent=dialog, initialdir=output.get())
            if path:
                output.set(path)
        ttk.Button(form, text="Browse…", command=browse).grid(row=8, column=2)
        auto = tk.BooleanVar(value=self.auto_match.get())
        new = tk.BooleanVar(value=self.only_new.get())
        ttk.Checkbutton(form, text="Auto-match during build", variable=auto).grid(row=9, column=1, sticky="w")
        ttk.Checkbutton(form, text="Upload missing files only", variable=new).grid(row=10, column=1, sticky="w")
        check = tk.BooleanVar(value=self.saved_settings.get("check_startup", True))
        ttk.Checkbutton(form, text="List PS5 media at startup", variable=check).grid(row=2, column=1, sticky="w")

        def apply(test=False):
            try:
                address = host.get().strip()
                number = int(port.get())
                folder = target.get().strip()
                if not 1 <= number <= 65535 or not folder.startswith("/") or not output.get().strip():
                    raise ValueError("Enter a valid port, absolute FTP path and local build folder.")
                name = "" if anon.get() else user.get().strip()
                if not anon.get() and not name:
                    raise ValueError("Enter a username or select anonymous login.")
                if (test or remember.get()) and not address:
                    raise ValueError("Enter the PS5 IP first.")
                if test:
                    with self.ftp_login(address, name, password.get(), number) as ftp:
                        ftp.cwd(folder)
                    messagebox.showinfo("Connection successful", f"Opened {folder} on {address}:{number}.", parent=dialog)
                    return
                login = {"username": name, "password": password.get()}
                account = self.account_key(address, number)
                if remember.get():
                    keyring.set_password(KEYRING_SERVICE, account, json.dumps(login))
                elif address and self.saved_login(address, number):
                    keyring.delete_password(KEYRING_SERVICE, account)
                self.host.set(address)
                self.port, self.login = number, login
                self.remote_path.set(folder)
                self.auto_match.set(auto.get())
                self.only_new.set(new.get())
                self.saved_settings["check_startup"] = check.get()
                self.save_output_dir(output.get().strip())
                self.update_destination()
                dialog.destroy()
                self.startup_sync()
            except Exception as e:
                messagebox.showerror("Connection test failed" if test else "Settings not saved", str(e), parent=dialog)

        buttons = ttk.Frame(form)
        buttons.grid(row=11, column=0, columnspan=3, sticky="ew", pady=(12, 0))
        ttk.Button(buttons, text="Test connection", command=lambda: apply(True)).pack(side="left")
        ttk.Button(buttons, text="Save settings", style="Accent.TButton", command=apply).pack(side="right")
        ttk.Button(buttons, text="Cancel", command=dialog.destroy).pack(side="right", padx=5)
        ttk.Separator(form).grid(row=12, column=0, columnspan=4, sticky="ew", pady=(12, 6))
        about = ttk.Frame(form)
        about.grid(row=13, column=0, columnspan=4, sticky="ew")
        ttk.Label(about, text="Made by: Gr33k").pack(side="left")
        ttk.Button(about, text="View on GitHub", style="LibraryLink.TButton", cursor="hand2",
                   command=lambda: webbrowser.open_new_tab("https://github.com/gr33k/Leonida-Media-Builder")
                   ).pack(side="right")
        dialog.grab_set()
        self.wait_window(dialog)

    def add_songs(self):
        paths = filedialog.askopenfilenames(
            title="Select songs",
            filetypes=[("Audio files", " ".join("*" + ext for ext in AUDIO_TYPES)), ("MP3 audio", "*.mp3")])
        self.add_audio_paths(paths)

    def add_audio_folder(self):
        folder = filedialog.askdirectory(title="Add audio from this folder and its subfolders")
        if folder:
            types = {".mp3"} if self.build_target.get() == "Leonida Play" else AUDIO_TYPES
            self.add_audio_paths(sorted(p for p in Path(folder).rglob("*")
                                        if p.suffix.lower() in types and p.is_file()))

    def add_audio_paths(self, paths):
        queued = {s["path"] for s in self.songs}
        for raw in paths:
            p = Path(raw)
            if p.suffix.lower() not in AUDIO_TYPES or p in queued:
                continue
            queued.add(p)
            artist, title = split_song_name(p.stem)
            generic = {"downloads", "music", "desktop", "documents", "videos", "audio", "temp", ""}
            parent = p.parent.name if p.parent != Path(p.anchor) else ""
            self.songs.append({"path": p, "title": safe_name(title) or "Untitled",
                               "artist": artist, "cover": "", "matched": False,
                               "album_hint": "" if parent.casefold() in generic else parent})
        self.refresh()

    def remove_selected(self):
        i = self.current()
        if i is None:
            return
        removed_path = self.songs[i]["path"].resolve()
        del self.songs[i]
        if self.selected_song_path is not None and self.selected_song_path.resolve() == removed_path:
            self.selected_song_path = None
        self.refresh()
        self.title_var.set("")
        self.artist_var.set("")
        self.cover_var.set("")

    def refresh(self):
        self.table.delete(*self.table.get_children())
        term = self.filter.get().casefold().strip()
        rows = [(i, s) for i, s in enumerate(self.songs)
                if term in f"{s['title']} {s['artist']}".casefold()]
        name = self.build_target.get()
        self.ps5_rows = {f"ps5-{i}": s for i, s in enumerate(self.remote_only(name))}
        rows.extend((i, s) for i, s in self.ps5_rows.items()
                    if term in f"{s['title']} {s['artist']}".casefold())
        total = len(self.songs) + len(self.ps5_rows)
        if self.station_counts.get(name) != total:
            self.update_station_card(name, total)
        if self.sort_col:
            rows.sort(key=lambda row: (bool(row[1]["cover"]) if self.sort_col == "cover"
                                       else row[1][self.sort_col].casefold()), reverse=self.sort_reverse)
        heading = f"{len(rows)} of {total} tracks" if term else f"{total} track{'s' if total != 1 else ''}"
        if name != "Leonida Play" and total > STATION_PLAYBACK_LIMIT:
            heading += f" · PS5 max {STATION_PLAYBACK_LIMIT:,}"
        self.queue_heading.set(heading)
        if self.songs and self.activity.get().startswith("Add MP3s"):
            self.activity.set("Ready to match, build or upload")
        for i, s in rows:
            remote = i in self.ps5_rows
            self.table.insert("", "end", iid=str(i), tags=("remote",) if remote else (), values=(
                s["title"], s["artist"], "PS5 only" if remote else "✓" if s["cover"] else "—"))
        if self.selected_song_path is not None:
            for i, song in enumerate(self.songs):
                if song["path"].resolve() == self.selected_song_path and self.table.exists(str(i)):
                    self.table.selection_set(str(i))
                    self.table.focus(str(i))
                    break
        self.select_song()

    def preview(self, item, **options):
        def start():
            self.player = Player(self, item, **options)
        if self.player:
            self.player.close(start)
        else:
            start()

    def ps5_preview_url(self, path):
        return ftp_source(self.host.get().strip(), self.port, self.login, path)

    def play_song(self, event=None):
        if event and event.num == 1 and not self.table.identify_row(event.y):
            return
        rows = self.table.get_children()
        if not rows:
            self.status.set("Select a station with tracks first.")
            return
        station = self.build_target.get()
        player = station == "Leonida Play"
        base = self.last_output_dir if player else self.station_dir / station
        remote = self.remote_path.get().rstrip("/") if player else f"{MUSIC_STATIONS_DIR}/{station}"
        songs = [self.ps5_rows[row] if row in self.ps5_rows else self.songs[int(row)] for row in rows]
        index = rows.index((self.table.selection() or rows)[0])

        def step(offset):
            nonlocal index
            index = (index + offset) % len(rows)
            song = songs[index]
            path = song["path"]
            if path.is_file():
                source = path.resolve().as_uri()
            elif rows[index].startswith("ps5-"):
                try:
                    source = self.ps5_preview_url(remote + "/" + path.relative_to(base).as_posix())
                except ValueError:
                    self.status.set("Check your PS5 connection settings.")
                    return
            else:
                self.status.set("Audio file missing. Reload the station folder.")
                return
            if station == self.build_target.get() and self.table.exists(rows[index]):
                self.table.selection_set(rows[index])
                self.table.see(rows[index])
            self.preview({**song, "station": station, "source": source}, step=step)
        step(0)

    def play_tv(self, channel):
        source = channel["source"]
        options = {}
        if not source.lower().startswith(("http://", "https://")):
            local = self.tv_local_file(channel)
            if local and local.is_file():
                source = local.resolve().as_uri()
            elif self.remote_movies and Path(source).name in self.remote_movies:
                try:
                    source = self.ps5_preview_url(f"{TV_MEDIA_DIR}/{Path(source).name}")
                except ValueError:
                    self.tv_status.set("Check your PS5 connection settings.")
                    return
            else:
                self.tv_status.set("Video unavailable. Check the media folder or PS5 connection.")
                return
        ref = jellyfin_ref(source)
        if ref and ref[2] == JF_EMPTY:
            self.tv_status.set("Enter your API key via Jellyfin first.")
            return
        if ref and ref[3]:
            options.update(tune=open_jellyfin_live, release=close_jellyfin_live)
        elif ref:
            # VLC can seek the original file with HTTP Range requests. Keep
            # the PS5 transcode as a fallback when direct playback is denied.
            base, item, key, _ = ref
            options["fallback"] = source
            query = urllib.parse.urlencode({"Static": "true", "ApiKey": key})
            source = f"{base}/Videos/{item}/stream?{query}"
        self.preview({"title": channel["name"], "source": source}, video=True,
                     replay=lambda: self.play_tv(channel), **options)

    def current(self):
        selected = self.table.selection()
        if selected and selected[0].isdigit():
            index = int(selected[0])
            if 0 <= index < len(self.songs):
                self.selected_song_path = self.songs[index]["path"].resolve()
                return index
        return None

    def select_song(self, _event=None):
        i = self.current()
        selected = self.table.selection()
        if selected and selected[0] in self.ps5_rows:
            song = self.ps5_rows[selected[0]]
            self.editor_fields.pack_forget()
            self.remote_info.pack(fill="both", expand=True)
            self.remote_filename.configure(text=song["path"].name)
            self.selected_song_path = self.editing_song_path = None
            self.track_name.set(song["title"])
            self.track_artist.set(song["artist"])
            self.title_var.set("")
            self.artist_var.set("")
            self.cover_var.set("")
            self.status.set("PS5 only · Use Compare with PS5 to download this track for editing.")
            return
        self.remote_info.pack_forget()
        self.editor_fields.pack(fill="both", expand=True)
        if self.status.get().startswith("PS5 only ·"):
            self.status.set("Ready")
        if i is not None:
            s = self.songs[i]
            self.title_var.set(s.get("_draft_title", s["title"]))
            self.artist_var.set(s.get("_draft_artist", s["artist"]))
            self.cover_var.set(s["cover"])
            self.track_name.set(s["title"])
            self.track_artist.set(s["artist"])
        else:
            self.track_name.set("Select a track")
            self.track_artist.set("")
            self.title_var.set("")
            self.artist_var.set("")
            self.cover_var.set("")

    def sync_selected_editor(self):
        i = self.current()
        if i is not None:
            song = self.songs[i]
            self.title_var.set(song.get("_draft_title", song["title"]))
            self.artist_var.set(song.get("_draft_artist", song["artist"]))
            self.cover_var.set(song["cover"])

    def remember_edit_target(self, _event=None):
        i = self.current()
        if i is not None:
            self.editing_song_path = self.songs[i]["path"].resolve()

    def capture_edit_draft(self, _event=None):
        if self.editing_song_path is None:
            return
        selected = self.table.selection()
        if selected and selected[0].isdigit():
            selected_path = self.songs[int(selected[0])]["path"].resolve()
            if selected_path != self.editing_song_path:
                return
        for song in self.songs:
            if song["path"].resolve() == self.editing_song_path:
                song["_draft_title"] = self.title_var.get()
                song["_draft_artist"] = self.artist_var.get()
                return

    def save_edit(self, _event=None):
        """Commit pending title/artist drafts when building, not while typing."""
        selected_index = self.current()
        if selected_index is not None:
            self.songs[selected_index]["_draft_title"] = self.title_var.get()
            self.songs[selected_index]["_draft_artist"] = self.artist_var.get()
        for i, song in enumerate(self.songs):
            if "_draft_title" not in song and "_draft_artist" not in song:
                continue
            title = song.pop("_draft_title", song["title"])
            artist = song.pop("_draft_artist", song["artist"])
            song["title"] = safe_name(title) if title.strip() else song["title"]
            song["artist"] = artist.strip()
            item = str(i)
            if self.table.exists(item):
                self.table.set(item, "title", song["title"])
                self.table.set(item, "artist", song["artist"])
        i = self.current()
        if i is not None:
            self.title_var.set(self.songs[i]["title"])
            self.artist_var.set(self.songs[i]["artist"])
            self.editing_song_path = self.songs[i]["path"].resolve()

    def choose_cover(self):
        i = self.current()
        if i is None:
            messagebox.showinfo("Select a song", "Select a song first.")
            return
        p = filedialog.askopenfilename(filetypes=[("Cover images", "*.jpg *.jpeg *.png")])
        if p:
            self.songs[i]["cover"] = p
            self.cover_var.set(p)
            self.table.set(str(i), "cover", "✓")

    def clear_cover(self):
        i = self.current()
        if i is not None:
            if not self.songs[i].get("cover"):
                self.status.set("This song has no cover assigned.")
                return
            if not messagebox.askyesno(
                    "Remove cover",
                    "Remove this song's cover?\n\nThe original image file will not be deleted. "
                    "Build + Upload will remove the generated/PS5 cover (unless Only upload new songs is enabled).",
                    parent=self):
                return
            self.songs[i]["cover"] = ""
            self.cover_var.set("")
            self.table.set(str(i), "cover", "—")
            self.status.set(f"Removed cover assignment for {self.songs[i]['title']}.")

    def progress(self, text, done=0, total=1):
        if threading.current_thread() is not threading.main_thread():
            self.after(0, lambda: self.progress(text, done, total))
            return
        self.activity.set(text)
        self.meter.configure(maximum=max(total, 1), value=done)
        self.update_idletasks()

    def fetch_cover(self):
        i = self.current()
        if i is None:
            messagebox.showinfo("Select a song", "Select a song first.")
            return
        song = self.songs[i]
        title_input = self.title_var.get().strip()
        artist_input = self.artist_var.get().strip()
        query_song = dict(song, title=title_input or song["title"],
                          artist=artist_input or song["artist"])
        song["_draft_title"] = title_input
        song["_draft_artist"] = artist_input
        try:
            self.progress("Searching for metadata and cover…")
            self.lookup_song(query_song, self.lookup_term(query_song), review_every=self.review_every.get())
            song.update(title=query_song["title"], artist=query_song["artist"],
                        cover=query_song["cover"], matched=True)
            song.pop("_draft_title", None)
            song.pop("_draft_artist", None)
            self.title_var.set(song["title"])
            self.artist_var.set(song["artist"])
            self.cover_var.set(song["cover"])
            self.refresh()
            self.editing_song_path = song["path"].resolve()
            self.status.set(f"Matched metadata for {song['title']}")
            self.progress("Match complete · 1 track matched", 1)
        except MatchChoices as e:
            selected = self.choose_recording(song, e.choices)
            if selected is not None:
                try:
                    self.apply_recording(song, selected)
                    self.refresh()
                    self.progress("Match complete · 1 track matched", 1)
                except Exception as error:
                    self.progress("Lookup unsuccessful")
                    messagebox.showerror("Artwork download failed", str(error))
            else:
                self.progress("Match skipped")
        except Exception as e:
            self.progress("Lookup unsuccessful")
            messagebox.showerror("Song lookup failed", f"Could not find matching metadata:\n{e}")

    @staticmethod
    def lookup_term(song):
        path = Path(song["path"])
        title = song.get("_draft_title", song.get("title", "")).strip()
        artist = song.get("_draft_artist", song.get("artist", "")).strip()
        if title and artist:
            return f"{title} {artist}"
        if title:
            return title
        return path.stem

    @staticmethod
    def lookup_song(song, filename, keep_covers=False, review_every=False, album_hint=""):
        segments = [part.strip() for part in re.split(r"\s+[-–—]\s+", song["path"].stem) if part.strip()]
        if segments and re.fullmatch(r"\d{2,3}\s*kbps", segments[-1], re.I):
            segments.pop()
        numbers = [n for n, part in enumerate(segments) if re.fullmatch(r"\d{1,3}[.)]?", part)]
        hint = ""
        if numbers and numbers[0] > 0:
            hint = segments[numbers[0] - 1]  # "Album - 01 - Title"
        elif len(segments) >= 3:
            hint = segments[-1]
        hint = hint or album_hint or song.get("album_hint", "")
        match = find_recording(song.get("_draft_title", song["title"]),
                               song.get("_draft_artist", song["artist"]), filename, hint, review_every)
        return App.apply_recording(song, match, keep_covers)

    @staticmethod
    def apply_recording(song, match, keep_covers=False):
        title = safe_name(match.get("title", "")) or song["title"]
        artist = match.get("artist", {}).get("name", "").strip() or song["artist"]
        if not (keep_covers and song.get("cover") and Path(song["cover"]).is_file()):
            song["cover"] = str(App.download_cover(match, title))
        song.update(title=title, artist=artist, matched=True)
        song.pop("_draft_title", None)
        song.pop("_draft_artist", None)
        return (match.get("album") or {}).get("title", "")

    @staticmethod
    def download_cover(match, title):
        art_url = match.get("album", {}).get("cover_xl")
        if not art_url:
            raise ValueError(f"Found “{title}”, but it has no cover art.")
        request = urllib.request.Request(art_url, headers={"User-Agent": "LeonidaPlayerBuilder/1.0"})
        with urllib.request.urlopen(request, timeout=15) as response:
            image = response.read(10 * 1024 * 1024 + 1)
        if len(image) > 10 * 1024 * 1024:
            raise ValueError("Downloaded cover exceeds 10 MB.")
        cache = Path.home() / ".leonida_player" / "covers"
        cache.mkdir(parents=True, exist_ok=True)
        cover_path = cache / (f"deezer-{int(match['album']['id'])}.jpg")
        write_cover(image, cover_path)
        return cover_path

    def choose_recording(self, song, choices, position="", keep_covers=False):
        dialog = tk.Toplevel(self)
        dialog.title(f"Choose a recording{position}")
        dialog.configure(bg="#14141e")
        dialog.transient(self)
        body = ttk.Frame(dialog, padding=14)
        body.pack(fill="both", expand=True)
        source = song["path"]
        ttk.Label(body, text=source.parent.name if source.name == "song.mp3" else source.name,
                  wraplength=570).pack(anchor="w")
        ttk.Label(body, text=("Choose a recording. Your existing cover will be kept."
                             if keep_covers and song.get("cover") and Path(song["cover"]).is_file()
                             else "Choose a recording and album for the cover.")).pack(anchor="w", pady=6)
        table = ttk.Treeview(body, columns=("title", "artist", "album", "lyrics"), show="tree headings",
                             style="Library.Treeview", selectmode="browse", height=len(choices))
        table.column("#0", width=36, stretch=False)
        table.heading("#0", text="Art")
        for name, width in (("title", 175), ("artist", 130), ("album", 250), ("lyrics", 90)):
            table.heading(name, text=name.title(), anchor="w")
            table.column(name, width=width)
        for i, item in enumerate(choices):
            explicit = item.get("explicit_lyrics")
            lyrics = "—" if explicit is None else ("Explicit" if explicit else "Non-explicit")
            table.insert("", "end", iid=str(i), values=(item["title"], item["artist"]["name"], item["album"]["title"], lyrics))
        table.pack(fill="both", expand=True)
        table.selection_set("0")
        table.focus("0")
        panel = ttk.Frame(body, height=152)
        panel.pack(fill="x", pady=6)
        preview = ttk.Label(panel, anchor="w")
        preview.place(x=0, y=0, relheight=1, relwidth=1)
        urls = [item["album"].get("cover_medium") or item["album"].get("cover_xl", "") for item in choices]
        workers = ThreadPoolExecutor(max_workers=3)
        pending = {url: workers.submit(recording_thumbnail, url)
                   for url in dict.fromkeys(urls) if url}
        photos = {}
        icons = {}
        def show_preview(_event=None):
            selected = table.selection()
            if selected:
                url = urls[int(selected[0])]
                photo = photos.get(url)
                text = "Loading cover…" if url in pending else "Cover unavailable"
                preview.configure(image=photo or "", text="" if photo else text)
        def collect():
            for url, future in list(pending.items()):
                if not future.done():
                    continue
                del pending[url]
                try:
                    image = future.result()
                except (OSError, ValueError, Image.DecompressionBombError):
                    continue
                photos[url] = ImageTk.PhotoImage(image, master=dialog)
                small = image.copy()
                small.thumbnail((22, 22), Image.Resampling.LANCZOS)
                icons[url] = ImageTk.PhotoImage(small, master=dialog)
                for i, row_url in enumerate(urls):
                    if row_url == url:
                        table.item(str(i), image=icons[url])
            show_preview()
            if pending:
                dialog.after(75, collect)
        table.bind("<<TreeviewSelect>>", show_preview)
        collect()
        answer = []
        def accept():
            if table.selection():
                answer.append(choices[int(table.selection()[0])])
                dialog.destroy()
        ttk.Button(body, text="Use selected recording", command=accept, style="Accent.TButton").pack(side="right", pady=8)
        ttk.Button(body, text="Skip", command=dialog.destroy).pack(side="right", padx=6)
        dialog.grab_set()
        try:
            self.wait_window(dialog)
        finally:
            workers.shutdown(wait=False, cancel_futures=True)
        return answer[0] if answer else None

    def match_pending(self, pending, keep_covers=True):
        failures = []
        review = []
        learned = {}
        for n, song in enumerate(pending):
            self.progress(f"Matching tracks · {n} of {len(pending)} checked", n, len(pending))
            self.status.set(f"Searching: {song['path'].name}")
            hint = learned.get(song.get("artist", "").casefold(), "")
            try:
                album = self.lookup_song(song, self.lookup_term(song), keep_covers,
                                         self.review_every.get(), hint)
                if album:
                    learned[song.get("artist", "").casefold()] = album
            except MatchChoices as e:
                review.append((song, e.choices))
            except Exception as e:
                failures.append(f"{song['path'].name}: {e}")
        for n, (song, choices) in enumerate(review, 1):
            self.progress(f"Reviewing matches · {n} of {len(review)}", n - 1, len(review))
            selected = self.choose_recording(song, choices, f" · {n} of {len(review)}", keep_covers)
            if selected is None:
                failures.append(f"{song['path'].name}: skipped")
                continue
            try:
                album = self.apply_recording(song, selected, keep_covers)
                if album:
                    learned[song.get("artist", "").casefold()] = album
            except Exception as e:
                failures.append(f"{song['path'].name}: {e}")
        self.refresh()
        self.sync_selected_editor()
        return failures

    def lookup_all(self):
        if not self.songs:
            messagebox.showinfo("No songs", "Add MP3 files first.")
            return
        pending = [s for s in self.songs if not s.get("matched")]
        keep_covers = True
        if len(pending) != len(self.songs) or any(s.get("cover") for s in pending):
            dialog = tk.Toplevel(self)
            dialog.title("Match tracks")
            dialog.configure(bg="#14141e")
            dialog.transient(self)
            body = ttk.Frame(dialog, padding=14)
            body.pack(fill="both", expand=True)
            ttk.Label(body, text="Which tracks should be searched?", font=("", 12, "bold")).pack(anchor="w")
            ttk.Label(body, text="A match updates the queued title and artist. Build to save the result.").pack(pady=6)
            keep = tk.BooleanVar(dialog, value=True)
            ttk.Checkbutton(body, text="Keep existing cover images (fill missing covers only)",
                            variable=keep).pack(anchor="w", pady=6)
            choice = []
            def select(mode):
                choice.append((mode, keep.get()))
                dialog.destroy()
            buttons = ttk.Frame(body)
            buttons.pack(fill="x", pady=6)
            ttk.Button(buttons, text=f"Unmatched only ({len(pending)})", command=lambda: select("new"),
                       state="normal" if pending else "disabled").pack(side="left")
            ttk.Button(buttons, text=f"Rescan all ({len(self.songs)})", command=lambda: select("all"),
                       style="Accent.TButton").pack(side="left", padx=6)
            ttk.Button(buttons, text="Cancel", command=dialog.destroy).pack(side="right")
            dialog.grab_set()
            self.wait_window(dialog)
            if not choice:
                return
            mode, keep_covers = choice[0]
            if mode == "all":
                pending = list(self.songs)
        failures = self.match_pending(pending, keep_covers)
        self.progress(f"Search complete · {len(pending) - len(failures)} matched · {len(failures)} missed", 1)
        if failures:
            messagebox.showwarning("Search finished with misses",
                                   f"Matched {len(pending) - len(failures)} of {len(pending)} songs.\n\n" +
                                   "\n".join(failures[:10]))
        else:
            messagebox.showinfo("Search complete", f"Found metadata and cover art for all {len(pending)} songs.")
        self.status.set(f"Search complete: {len(pending) - len(failures)}/{len(pending)} matched")

    def build(self, output_dir=None, ask_for_folder=False):
        if getattr(self, "_busy", False):
            self.status.set("Still working on the last action…")
            return None
        self._busy = True
        self.configure(cursor="watch")
        self.update_idletasks()
        try:
            return self._build(output_dir, ask_for_folder)
        finally:
            self._busy = False
            self.configure(cursor="")

    def _build(self, output_dir=None, ask_for_folder=False):
        self.save_edit()
        if not self.songs:
            messagebox.showwarning("No songs", "Add at least one MP3 file.")
            return None
        if self.auto_match.get():
            failures = []
            pending = [song for song in self.songs if not song.get("matched")]
            failures = self.match_pending(pending)
            if failures and not messagebox.askyesno(
                    "Some matches failed",
                    f"{len(failures)} song(s) could not be matched online. Build using their current metadata?\n\n" +
                    "\n".join(failures[:8])):
                self.status.set("Build cancelled.")
                self.progress("Build cancelled")
                return None
        station = self.build_target.get()
        if station != "Leonida Play":
            try:
                folder = self.station_dir / station
                folder.mkdir(parents=True, exist_ok=True)
                self.export_to_station(folder)
            except Exception as error:
                self.progress("Build unsuccessful")
                messagebox.showerror("Could not build the station", str(error))
                return None
            self.status.set(f"Copied {len(self.songs)} song(s) into station {station}")
            self.progress(f"Station {station} ready · {len(self.songs)} songs", 1)
            return folder
        dest = Path(output_dir or self.last_output_dir)
        dest = Path(dest)
        try:
            self.progress("Checking track files…")
            self.make_folders(dest)
            self.save_output_dir(dest)
        except Exception as e:
            self.progress("Build unsuccessful")
            messagebox.showerror("Could not build", str(e))
            return None
        self.status.set(f"Built {len(self.songs)} song folders in {dest}")
        self.progress(f"Build complete · {len(self.songs)} track folders ready", 1)
        return Path(dest)

    def export_to_station(self, folder):
        """Write station MP3s and FLACs with tags and embedded cover art."""
        ffmpeg = ffmpeg_path()
        if ffmpeg is None:
            raise RuntimeError("ffmpeg is not installed.")
        by_identity = {}
        for path in station_audio_files(folder):
            by_identity.setdefault(song_identity(path), set()).add(path)
        for number, song in enumerate(self.songs, 1):
            source = song["path"]
            if not source.is_file():
                raise ValueError(f"{source.name} is missing.")
            self.progress(f"Station · {number} of {len(self.songs)}: {source.name}", number - 1, len(self.songs))
            base = f"{song.get('artist')} - {song.get('title') or source.stem}" if song.get("artist") \
                else song.get("title") or source.stem
            extension = source.suffix.lower()
            if extension not in (".mp3", ".flac"):
                extension = ".flac"
            name = sanitize_media_name(base, extension)
            target = folder / name
            cover = song.get("cover") or ""
            newest = source.stat().st_mtime
            if cover and Path(cover).is_file():
                newest = max(newest, Path(cover).stat().st_mtime)
            if target.resolve() == source.resolve():
                continue
            identity = song_identity(target)
            for stale in by_identity.get(identity, set()) - {target}:
                self.set_aside_duplicate(folder, stale)
            by_identity[identity] = {target}
            if target.is_file() and target.stat().st_mtime >= newest:
                continue
            args = [str(ffmpeg), "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(source)]
            has_cover = bool(cover) and Path(cover).is_file()
            if has_cover:
                args += ["-i", str(cover), "-map", "0:a:0", "-map", "1:v:0",
                         "-disposition:v", "attached_pic",
                         "-metadata:s:v", "title=Album cover", "-metadata:s:v", "comment=Cover (front)"]
            else:
                args += ["-map", "0:a:0"]
            if extension == ".mp3":
                args += (["-c:a", "copy"] if source.suffix.lower() == ".mp3"
                         else ["-c:a", "libmp3lame", "-q:a", "2"])
                args += ["-id3v2_version", "3"]
                if has_cover:
                    args += ["-c:v", "mjpeg"]
            else:
                args += (["-c:a", "copy"] if source.suffix.lower() == ".flac" else ["-c:a", "flac"])
                if has_cover:
                    args += ["-c:v", "copy"]
            args += ["-metadata", f"title={song.get('title') or source.stem}",
                     "-metadata", f"artist={song.get('artist') or ''}",
                     "-metadata", "album=Leonida Radio", str(target)]
            try:
                duration = probe_media(source, ffmpeg)["duration"]
            except (OSError, ValueError):
                duration = 0
            process = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.PIPE, text=True, encoding="utf-8",
                                       errors="replace", creationflags=NO_WINDOW)
            for line in process.stderr:
                stamp = re.search(r"time=(\d+):(\d+):(\d+(?:\.\d+)?)", line)
                if stamp and duration:
                    seconds = int(stamp[1]) * 3600 + int(stamp[2]) * 60 + float(stamp[3])
                    ratio = min(seconds / duration, 1.0)
                    self.progress(f"Station · {number} of {len(self.songs)}: {source.name} "
                                  f"({int(ratio * 100)}%)", ratio, 1)
            process.stderr.close()
            if process.wait() != 0:
                raise ValueError(f"ffmpeg could not convert {source.name}.")

    def upload_station_folder(self, folder, progress=None):
        """Send a station folder's songs and artwork to the PS5. Returns (sent, total)."""
        host = self.host.get().strip()
        if not host:
            raise ValueError("Set up the PS5 connection first.")
        user, password = self.login.get("username", ""), self.login.get("password", "")
        files = station_audio_files(folder)
        if (folder / "station.png").is_file():
            files.append(folder / "station.png")
        if not files:
            raise ValueError("The station has no songs yet.")
        total = sum(path.stat().st_size for path in files)
        done = sent = 0
        with self.ftp_login(host, user, password, self.port) as ftp:
            ftp.cwd("/data/leonida")
            for part in ("music", f"music/{folder.name}"):
                try:
                    ftp.mkd(part)
                except ftplib.error_perm:
                    pass
            ftp.cwd(f"{MUSIC_STATIONS_DIR}/{folder.name}")
            for path in files:
                size = path.stat().st_size
                try:
                    remote = ftp.size(path.name)
                except ftplib.error_perm:
                    remote = None
                if remote == size:
                    done += size
                    continue

                def block(data, name=path.name):
                    nonlocal done
                    done += len(data)
                    if progress:
                        progress(f"Uploading {name}", done, max(total, 1))

                with path.open("rb") as stream:
                    ftp.storbinary(f"STOR {path.name}", stream, blocksize=256 * 1024, callback=block)
                sent += 1
        return sent, len(files)

    def remote_files(self, ftp, root):
        """{relative path: size} for every file under a remote folder."""
        files, pending = {}, [""]
        while pending:
            relative = pending.pop()
            try:
                ftp.cwd(root + ("/" + relative if relative else ""))
            except ftplib.error_perm:
                continue
            for entry in ftp.nlst():
                name = entry.rstrip("/").split("/")[-1]
                if not name or name.endswith((" ", ".")) or re.search(r'[\\:*?"<>|\x00-\x1f]', name):
                    continue
                child = f"{relative}/{name}" if relative else name
                here = ftp.pwd()
                try:
                    # This FTP server reports a size for folders too, so ask
                    # whether the entry can be entered instead of trusting size.
                    ftp.cwd(name)
                except ftplib.error_perm:
                    try:
                        files[child] = ftp.size(name)
                    except ftplib.error_perm:
                        pass
                else:
                    ftp.cwd(here)
                    pending.append(child)
        return files

    def ensure_remote_folder(self, ftp, path):
        try:
            ftp.cwd(path)
            return
        except ftplib.error_perm:
            pass
        current = ""
        for part in path.strip("/").split("/"):
            current += "/" + part
            try:
                ftp.cwd(current)
            except ftplib.error_perm as error:
                if not str(error).startswith("550"):
                    raise
                ftp.mkd(current)
                ftp.cwd(current)

    def sync_library_up(self, ftp, local_root, remote_root, progress=None):
        """Upload new or changed files from a local tree. Returns (sent, skipped)."""
        local = {path.relative_to(local_root).as_posix(): path
                 for path in Path(local_root).rglob("*") if path.is_file()
                 and not (Path(local_root) == self.last_output_dir and path.suffix.lower() in VIDEO_TYPES)}
        if local:
            self.ensure_remote_folder(ftp, remote_root)
        remote = self.remote_files(ftp, remote_root)
        sent = skipped = 0
        for number, relative in enumerate(sorted(local), 1):
            path = local[relative]
            if progress:
                progress(relative, number - 1, len(local))
            if remote.get(relative) == path.stat().st_size:
                skipped += 1
                continue
            parts = relative.split("/")
            ftp.cwd(remote_root)
            for folder in parts[:-1]:
                try:
                    ftp.mkd(folder)
                except ftplib.error_perm:
                    pass
                ftp.cwd(folder)
            with path.open("rb") as stream:
                ftp.storbinary(f"STOR {parts[-1]}", stream, blocksize=256 * 1024)
            sent += 1
        return sent, skipped

    def sync_library_down(self, ftp, remote_root, local_root, progress=None, only=None):
        """Download new or changed files into a local tree. Returns (received, skipped)."""
        remote = self.remote_files(ftp, remote_root)
        if Path(local_root) == self.last_output_dir:
            remote = {n: size for n, size in remote.items() if Path(n).suffix.lower() not in VIDEO_TYPES}
        if only is not None:
            remote = {name: size for name, size in remote.items() if name in only}
        local_root = Path(local_root)
        received = skipped = 0
        for number, relative in enumerate(sorted(remote), 1):
            if progress:
                progress(relative, number - 1, len(remote))
            target = local_root / Path(relative)
            if target.is_file() and target.stat().st_size == remote[relative]:
                skipped += 1
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            parts = relative.split("/")
            ftp.cwd(remote_root)
            for folder in parts[:-1]:
                ftp.cwd(folder)
            with tempfile.TemporaryDirectory(dir=target.parent) as work:
                partial = Path(work) / "download.part"
                with partial.open("wb") as stream:
                    ftp.retrbinary(f"RETR {parts[-1]}", stream.write)
                if partial.stat().st_size != remote[relative]:
                    raise OSError(f"Incomplete download: {relative}")
                partial.replace(target)
            received += 1
        return received, skipped

    def make_folders(self, root):
        seen = set()
        prepared = []
        for s in self.songs:
            src = s["path"]
            if src.suffix.lower() != ".mp3":
                raise ValueError(f"{src.name} is not an MP3. Leonida Play takes MP3s; pick a radio station tab "
                                 "for FLAC, WAV and OGG.")
            if not src.is_file() or src.stat().st_size > MAX_MP3:
                raise ValueError(f"{src.name} is missing or larger than 64 MB.")
            folder = safe_name(s["title"] or src.stem)
            if folder.casefold() in seen:
                raise ValueError(f"Duplicate song folder name: {folder}")
            seen.add(folder.casefold())
            cover = s["cover"]
            if cover:
                with Image.open(cover, formats=("JPEG", "PNG")) as image:
                    image.verify()
            prepared.append((s, folder, cover))
        root.mkdir(parents=True, exist_ok=True)
        for done, (s, folder, cover) in enumerate(prepared):
            self.progress(f"Building tracks · {done} of {len(prepared)} ready", done, len(prepared))
            out = root / folder
            out.mkdir(parents=True, exist_ok=True)
            song_target = out / "song.mp3"
            if s["path"].resolve() != song_target.resolve():
                shutil.copy2(s["path"], song_target)
            info_path = out / "info.json"
            info_contents = json.dumps({
                "title": s["title"].strip() or folder,
                "artist": s["artist"].strip()
            }, ensure_ascii=False, indent=2)
            if not info_path.exists() or info_path.read_text(encoding="utf-8") != info_contents:
                info_path.write_text(info_contents, encoding="utf-8")
            cover_names = ("cover.jpg", "cover.jpeg", "cover.png")
            if cover:
                ext = ".png" if Path(cover).suffix.lower() == ".png" else ".jpg"
                cover_target = out / ("cover" + ext)
                write_cover(Path(cover).read_bytes(), cover_target)
                for name in cover_names:
                    stale = out / name
                    if stale != cover_target and stale.exists():
                        stale.unlink()
            else:
                for name in cover_names:
                    stale = out / name
                    if stale.exists():
                        stale.unlink()

    def build_upload(self, mode=None):
        if getattr(self, "_busy", False):
            self.status.set("Still working on the last action…")
            return
        self._busy = True
        self.configure(cursor="watch")
        self.update_idletasks()
        try:
            self._build_upload(mode)
        finally:
            self._busy = False
            self.configure(cursor="")

    def _build_upload(self, mode=None):
        mode = mode or ("missing" if self.only_new.get() else "changed")
        host = self.host.get().strip()
        if not host:
            self.settings()
            host = self.host.get().strip()
        if not host:
            return
        if self.build_target.get() != "Leonida Play":
            folder = self._build()
            if folder is None:
                return
            try:
                sent, total = self.upload_station_folder(folder, self.progress)
            except Exception as error:
                self.progress("Station upload failed")
                messagebox.showerror("Station upload failed", str(error))
                return
            self.status.set(f"Station {folder.name}: {sent} of {total} file(s) sent to "
                            f"{MUSIC_STATIONS_DIR}/{folder.name}")
            self.progress(f"Station {folder.name} uploaded", 1)
            self.auto_sync_status()
            return
        target = self.remote_path.get().strip()
        if not target.startswith("/"):
            messagebox.showerror("Invalid FTP path", "Destination must be an absolute path beginning with /.")
            return
        if mode == "all" and not messagebox.askyesno(
                "Re-upload all built songs?",
                f"Resend every built song’s MP3, metadata and cover from:\n{self.last_output_dir}\n\n"
                f"Existing files at {host}:{self.port}{target} will be replaced, even if unchanged. "
                "This overrides missing-files-only for this upload.", parent=self):
            return
        if mode == "all" and not self.songs:
            root = self.last_output_dir
            if not root.is_dir() or not any(root.glob("*/song.mp3")):
                messagebox.showinfo("No built songs", "Add tracks or select a folder containing built songs.")
                return
        else:
            root = self._build(output_dir=self.last_output_dir)
            if root is None:
                return
        user, password = self.login.get("username", ""), self.login.get("password", "")
        try:
            self.status.set(f"Connecting to {host}:{self.port}…")
            self.progress("Connecting to PS5…")
            self.update_idletasks()
            with self.ftp_login(host, user, password, self.port) as ftp:
                remote_folders = self.remote_folders(ftp, target)
                file_count, skipped, existing_count = self.upload_tree(
                    ftp, root, target, self.account_key(host, self.port), remote_folders, mode=mode)
            self.status.set(
                f"Upload complete: {file_count} uploaded, {skipped} existing files skipped; "
                f"{existing_count} folders already existed.")
            self.progress(f"Upload complete · {file_count} files sent · {skipped} skipped", 1)
            messagebox.showinfo("Upload complete",
                                 f"Uploaded {file_count} files; skipped {skipped} existing/unchanged files. "
                                f"{existing_count} song folders already existed.\n\n"
                                f"From: {root}\nTo: {target} on {host}.")
            self.auto_sync_status()
        except Exception as e:
            self.status.set("FTP upload failed.")
            self.progress("Upload interrupted · see FTP error")
            messagebox.showerror("FTP upload failed", str(e))

    @staticmethod
    def account_key(host, port):
        return host if port == 2121 else f"{host}:{port}"

    def saved_login(self, host, port):
        if keyring and host:
            try:
                for service in (KEYRING_SERVICE, LEGACY_KEYRING_SERVICE):
                    stored = keyring.get_password(service, self.account_key(host, port))
                    if stored:
                        return json.loads(stored)
            except (keyring.errors.KeyringError, ValueError):
                pass
        return None

    @staticmethod
    def ftp_login(host, user, password, port=2121):
        ftp = ftplib.FTP()
        ftp.connect(host, port, timeout=15)
        if user:
            ftp.login(user, password)
        else:
            try:
                ftp.login("anonymous", password)
            except ftplib.error_perm:
                if password:
                    ftp.quit()
                    raise
                ftp.login()
        ftp.set_pasv(True)
        return ftp

    @staticmethod
    def remote_folders(ftp, target):
        ftp.cwd(target)
        names = ftp.nlst()
        folders = set()
        for name in names:
            name = name.rstrip("/").split("/")[-1]
            if not name or name in (".", ".."):
                continue
            try:
                ftp.cwd(name)
                folders.add(name)
                ftp.cwd(target)
            except ftplib.error_perm:
                try:
                    ftp.cwd(target)
                except ftplib.error_perm:
                    pass
        ftp.cwd(target)
        return folders

    def set_jellyfin_key(self, server, key, remember):
        previous = self.saved_settings.get("jellyfin_server")
        if remember:
            if not keyring:
                raise RuntimeError("Windows Credential Manager unavailable.")
            keyring.set_password(JF_VAULT, server, key)
        if previous and keyring:
            if (not remember or previous != server) and keyring.get_password(JF_VAULT, previous):
                keyring.delete_password(JF_VAULT, previous)
            if keyring.get_password(KEYRING_SERVICE, "jellyfin-api-key"):
                keyring.delete_password(KEYRING_SERVICE, "jellyfin-api-key")
        self.saved_settings.pop("jellyfin_server", None)
        if remember:
            self.saved_settings["jellyfin_server"] = server
        self.saved_settings.pop("jellyfin_api_key", None)
        self.jf_keys[server] = key
        self.live_plugins.pop(server, None)
        for channel in self.tv_channels:
            ref = jellyfin_ref(channel["source"])
            if ref and ref[0] == server:
                channel["source"] = self.restore_jellyfin(jellyfin_draft(channel["source"]))
                channel.pop("status", None)
                channel.pop("notes", None)
        self.save_settings()
        self.save_tv_channels()

    def restore_jellyfin(self, source):
        ref = jellyfin_ref(source)
        if not ref:
            return source
        base, _, key, _ = ref
        if key != JF_EMPTY:
            self.jf_keys.setdefault(base, key)
        key = self.jf_keys.get(base, JF_EMPTY)
        return re.sub(r"(?i)([?&]api_?key=)" + JF_EMPTY, lambda m: m[1] + urllib.parse.quote(key, safe=""),
                      jellyfin_draft(source))

    def playback_playlist(self, channels=None):
        """Only include streams the menu can request without a PC session."""
        entries = []
        for channel in self.tv_channels if channels is None else channels:
            source = channel["source"]
            if not source.startswith(("http://", "https://")):
                continue
            source = ps5_stream_url(source, self.live_plugins)
            if not source:
                continue
            entries.append({**channel, "source": source})
        return entries

    def removed_tv_videos(self):
        # Movies are matched by filename across both PC folders and the flat PS5 Movies folder.
        return {name.casefold(): name for name in self.saved_settings.get("removed_tv_videos", [])}

    def set_video_removed(self, names, removed=True):
        excluded = self.removed_tv_videos()
        for name in names:
            filename = Path(name).name
            if removed:
                excluded[filename.casefold()] = filename
            else:
                excluded.pop(filename.casefold(), None)
        self.saved_settings["removed_tv_videos"] = sorted(excluded.values(), key=natural_key)
        self.save_settings()

    def load_tv_channels(self):
        try:
            self.tv_channels = parse_m3u(self.tv_playlist_path.read_text(encoding="utf-8"))
        except OSError:
            self.tv_channels = []
        streams = [c for c in self.tv_channels if c["source"].lower().startswith(("http://", "https://"))]
        for c in streams:
            c["source"] = self.restore_jellyfin(c["source"])
            ref = jellyfin_ref(c["source"])
            url = ps5_stream_url(c["source"], self.live_plugins)
            if ref and ref[2] == JF_EMPTY:
                c["ps5"] = "Needs key"
            elif ref and ref[3] and not url:
                c["ps5"] = "Needs plugin" if ref[0] in self.live_plugins else "Not checked"
            elif self.synced_streams is not None:
                c["ps5"] = "In playlist" if url in self.synced_streams else "Not in playlist"
        videos = {}
        for c in self.tv_channels:
            if not c["source"].lower().startswith(("http://", "https://")):
                filename = Path(c["source"]).name
                c.update(source=filename, kind="Local video")
                videos.setdefault(filename.casefold(), c)
        for base in (self.tv_media_dir, self.last_output_dir):
            if not base.is_dir():
                continue
            for path in sorted(base.iterdir()):
                if not path.is_file() or path.suffix.lower() not in VIDEO_TYPES:
                    continue
                display = clean_episode_name(path.stem)[:80] or path.name
                item = videos.setdefault(path.name.casefold(), {"name": display, "source": path.name})
                item.setdefault("local", str(path))
                item.update(kind="Local video", status="Ready")
        if self.remote_movies is not None:
            for name, size in self.remote_movies.items():
                item = videos.setdefault(name.casefold(), {"name": clean_episode_name(Path(name).stem),
                                                           "source": name})
                if item.get("local"):
                    item["ps5"] = "Synced" if Path(item["local"]).stat().st_size == size else "Changed"
                else:
                    item.update(kind="PS5 video", status="On console", ps5="PS5 only")
            for item in videos.values():
                item.setdefault("ps5", "Not uploaded")
        excluded = self.removed_tv_videos()
        self.tv_channels = [c for key, c in videos.items() if key not in excluded] + streams
        return self.tv_channels

    def save_tv_channels(self):
        self.tv_playlist_path.parent.mkdir(parents=True, exist_ok=True)
        entries = [{**c, "source": jellyfin_draft(c["source"])} for c in self.tv_channels]
        self.tv_playlist_path.write_text(render_m3u(entries), encoding="utf-8")

    def tv_local_file(self, channel):
        local = channel.get("local")
        if local and Path(local).is_file():
            return Path(local)
        source = channel.get("source", "")
        for folder in (TV_MEDIA_DIR, LEGACY_TV_MEDIA_DIR):
            if source.startswith(folder + "/"):
                return self.tv_media_dir / source[len(folder) + 1:]
        if "/" not in source and "\\" not in source:
            for base in (self.tv_media_dir, self.last_output_dir):
                candidate = base / source
                if candidate.is_file():
                    return candidate
            return self.tv_media_dir / source
        return Path(local) if local else None

    def ftp_store_with_progress(self, ftp, local, dialog):
        size = local.stat().st_size
        sent = 0

        def block(data):
            nonlocal sent
            sent += len(data)
            self.tv_meter.configure(value=min(sent / max(size, 1), 1) * 100)
            dialog.update_idletasks()

        with local.open("rb") as stream:
            ftp.storbinary(f"STOR {local.name}", stream, blocksize=256 * 1024, callback=block)

    def show_remote_tv_library(self):
        host = self.host.get().strip()
        if not host:
            self.settings()
            host = self.host.get().strip()
        if not host:
            return
        user, password = self.login.get("username", ""), self.login.get("password", "")
        self.tv_status.set(f"Reading the PS5 TV library from {host}…")
        self.update_idletasks()
        ftp = None
        try:
            ftp = self.ftp_login(host, user, password, self.port)
            ftp.sock.settimeout(300)
            dialog = tk.Toplevel(self)
            dialog.title("PS5 TV library")
            dialog.configure(bg="#14141e")
            dialog.geometry("680x470")
            dialog.minsize(520, 330)
            dialog.transient(self)
            bg, panel, bar, ink, coral = "#14141e", "#201d2a", "#24202f", "#f5eff2", "#ff9b90"
            head = tk.Frame(dialog, bg=bar, padx=18, pady=12)
            head.pack(fill="x")
            tk.Label(head, text="LEONIDA   /   TV LIBRARY", fg="#ffaaa1", bg=bar).pack(anchor="w")
            tk.Label(head, text="On the PS5", font=("Segoe UI", 17, "bold"), fg=ink, bg=bar).pack(anchor="w")
            summary = tk.Label(head, fg="#c8bdce", bg=bar, anchor="w")
            summary.pack(anchor="w")
            listing = ttk.Frame(dialog, padding=(14, 10))
            listing.pack(fill="both", expand=True)
            table = ttk.Treeview(listing, columns=("file", "size", "playlist"), show="headings",
                                 selectmode="extended")
            for name, text, width, stretch in (("file", "File", 360, True), ("size", "Size", 90, False),
                                              ("playlist", "In playlist", 80, False)):
                table.heading(name, text=text, anchor="w")
                table.column(name, width=width, anchor="w", stretch=stretch)
            scroll = ttk.Scrollbar(listing, command=table.yview)
            scroll.pack(side="right", fill="y")
            table.configure(yscrollcommand=scroll.set)
            table.pack(fill="both", expand=True)
            buttons = ttk.Frame(dialog, padding=(14, 0, 14, 10))
            buttons.pack(fill="x")
            playlist_button = ttk.Button(buttons, text="Remove tv.m3u…")
            playlist_button.pack(side="left")
            ttk.Button(buttons, text="Delete selected…", style="Danger.TButton",
                       command=lambda: delete_files()).pack(side="left", padx=6)
            ttk.Button(buttons, text="Close", command=dialog.destroy).pack(side="right")
            ttk.Button(buttons, text="Refresh", command=lambda: load()).pack(side="right", padx=6)

            def load():
                table.delete(*table.get_children())
                try:
                    ftp.cwd(TV_PLAYLIST_DIR)
                    has_playlist = ftp.size("tv.m3u") is not None
                except ftplib.error_perm:
                    has_playlist = False
                playlist_button.configure(state="normal" if has_playlist else "disabled",
                                          command=delete_playlist)
                try:
                    ftp.cwd(TV_MEDIA_DIR)
                except ftplib.error_perm:
                    summary.configure(text=f"No {TV_MEDIA_DIR} folder on the PS5 yet.   ·   {host}:{self.port}")
                    return
                entries = {}
                for entry in ftp.nlst():
                    name = entry.rstrip("/").split("/")[-1]
                    if not name or name in (".", ".."):
                        continue
                    try:
                        size = ftp.size(name)
                    except ftplib.error_perm:
                        continue
                    if size is not None:
                        entries[name] = size
                referenced = {local.name for local in (self.tv_local_file(c) for c in self.tv_channels)
                              if local is not None}
                for name in sorted(entries, key=natural_key):
                    table.insert("", "end", iid=name,
                                 values=(name, human_size(entries[name]), "✓" if name in referenced else ""))
                summary.configure(text=f"{len(entries)} file(s) · {human_size(sum(entries.values()))}"
                                       f"   ·   {host}:{self.port}   {TV_MEDIA_DIR}"
                                       + ("" if has_playlist else "   ·   no tv.m3u"))

            def delete_files():
                names = list(table.selection())
                if not names:
                    return
                if not messagebox.askyesno(
                        "Delete TV media", f"Permanently delete {len(names)} file(s) from {TV_MEDIA_DIR}?\n\n"
                        "PC copies are kept and excluded from sync until you restore them.",
                        parent=dialog):
                    return
                deleted, errors = set(), []
                for name in names:
                    try:
                        ftp.delete(name)
                        deleted.add(name)
                    except ftplib.error_perm as error:
                        errors.append(f"{name}: {error}")
                if errors:
                    messagebox.showerror("Some files were not deleted", "\n".join(errors[:8]), parent=dialog)
                if deleted:
                    self.set_video_removed([n for n in deleted if Path(n).suffix.lower() in VIDEO_TYPES])
                    if self.remote_movies is not None:
                        for name in deleted:
                            self.remote_movies.pop(name, None)
                    self.tv_channels = [
                        c for c in self.tv_channels
                        if self.tv_local_file(c) is None or self.tv_local_file(c).name not in deleted]
                    self.save_tv_channels()
                load()

            def delete_playlist():
                if not messagebox.askyesno(
                        "Remove tv.m3u", "Remove the TV playlist from the PS5?\n\nThe channels disappear "
                        "from the TV menu until you upload a playlist again. Media files are kept.",
                        parent=dialog):
                    return
                try:
                    ftp.cwd(TV_PLAYLIST_DIR)
                    ftp.delete("tv.m3u")
                except ftplib.error_perm as error:
                    messagebox.showerror("Could not remove tv.m3u", str(error), parent=dialog)
                load()

            load()
            dialog.grab_set()
            self.wait_window(dialog)
            self.tv_status.set("PS5 TV library closed.")
        except Exception as error:
            self.tv_status.set("Could not read the PS5 TV library.")
            messagebox.showerror("PS5 TV library failed", str(error))
        finally:
            if ftp is not None:
                try:
                    ftp.quit()
                except Exception:
                    ftp.close()

    def tv_view(self):
        dialog = tk.Frame(self.view_area, bg="#14141e")
        bg, panel, bar, ink, coral = "#14141e", "#201d2a", "#24202f", "#f5eff2", "#ff9b90"
        dialog.columnconfigure(0, weight=1)
        dialog.rowconfigure(3, weight=1)
        head = tk.Frame(dialog, bg=bar, padx=14, pady=4)
        head.grid(row=0, column=0, sticky="ew")
        title_row = tk.Frame(head, bg=bar)
        title_row.pack(fill="x")
        self.tv_filter = tk.StringVar(value="All")
        filters = {}
        for key in ("All", "Videos", "Streams"):
            filters[key] = tk.Button(title_row, relief="flat", padx=12, pady=3, cursor="hand2",
                                     command=lambda k=key: (self.tv_filter.set(k), refresh()))
            filters[key].pack(side="left", padx=(0, 5))
        tools = ttk.Frame(dialog, padding=(14, 9, 14, 8))
        tools.grid(row=1, column=0, sticky="ew")
        ttk.Separator(dialog).grid(row=2, column=0, sticky="ew")
        listing = tk.Frame(dialog, bg=bg, padx=14, pady=4)
        listing.grid(row=3, column=0, sticky="nsew")
        table = ttk.Treeview(listing, columns=("name", "source", "kind", "status", "ps5"), show="headings",
                             selectmode="browse")
        self.tv_table = table
        for name, text, width in (("name", "Channel or movie", 315), ("source", "Source", 110),
                                  ("kind", "Type", 90), ("status", "Status", 95), ("ps5", "PS5", 100)):
            table.heading(name, text=text, anchor="w")
            table.column(name, width=width, anchor="w", stretch=name in ("name", "source"))
        scroll = ttk.Scrollbar(listing, command=table.yview)
        scroll.pack(side="right", fill="y")
        table.configure(yscrollcommand=scroll.set)
        table.pack(fill="both", expand=True)
        table.tag_configure("stripe", background="#191822")
        table.tag_configure("good", foreground="#9de1ce")
        table.tag_configure("warn", foreground="#ffd28c")
        table.tag_configure("bad", foreground="#ff9b90")
        details = tk.Label(dialog, text="Add a stream URL or a local video file.", bg=panel, fg="#c8bdce",
                           anchor="w", justify="left", padx=12, pady=6, wraplength=800)
        details.grid(row=4, column=0, sticky="ew", padx=14, pady=(2, 6))
        dialog.bind("<Configure>", lambda event: details.configure(wraplength=max(300, event.width - 58)))
        self.tv_meter = ttk.Progressbar(dialog, style="Queue.Horizontal.TProgressbar")
        self.tv_meter.place(in_=dialog, relx=0, rely=1, anchor="sw", relwidth=1, height=4)
        converter = ttk.Frame(dialog, padding=(14, 6, 14, 2))
        converter.grid(row=7, column=0, sticky="ew")
        converter.columnconfigure(0, weight=1)
        converter_label = ttk.Label(converter, anchor="w")
        converter_label.grid(row=0, column=0, sticky="ew")

        def selected():
            rows = table.selection()
            return int(rows[0]) if rows else None

        def play(event=None):
            if event and event.num == 1 and not table.identify_row(event.y):
                return
            index = selected()
            if index is None:
                self.tv_status.set("Select a video or stream to play.")
                return
            self.play_tv(self.tv_channels[index])

        def show_details(_event=None):
            rows = table.selection()
            for button in row_buttons:
                button.configure(state="normal" if rows else "disabled")
            if not rows:
                details.configure(text="Select an item to play or edit." if table.get_children() else
                                  "Add a video, folder or stream, or browse Jellyfin.")
                return
            channel = self.tv_channels[int(rows[0])]
            local = self.tv_local_file(channel)
            lines = [display_source(channel["source"])]
            ref = jellyfin_ref(channel["source"])
            if ref:
                lines = ["Jellyfin · " + channel["name"]]
                if ref[3]:
                    lines.append("Leonida Live: the server tunes this channel when you select it on PS5."
                                 if self.live_plugins.get(ref[0]) else
                                 "Sync TV checks for Leonida Live on Jellyfin. Setup: Library → Jellyfin live TV…")
            if local is not None and local.is_file():
                lines = [f"Local file: {local}"]
            lines.extend(channel.get("notes") or [])
            details.configure(text="\n".join(lines))

        def refresh(select=None):
            removed = self.saved_settings.get("removed_tv_videos", [])
            restore_menu.delete(0, "end")
            for filename in removed:
                restore_menu.add_command(label=filename, command=lambda n=filename: restore(n))
            library_menu.entryconfigure(restore_index, label=f"Restore videos ({len(removed)})",
                                        state="normal" if removed else "disabled")
            table.delete(*table.get_children())
            stream_count = sum(c["source"].lower().startswith(("http://", "https://"))
                               for c in self.tv_channels)
            total = len(self.tv_channels)
            for key, number in (("All", total), ("Videos", total - stream_count), ("Streams", stream_count)):
                active = self.tv_filter.get() == key
                filters[key].configure(text=f"{key}   {number}", bg="#443341" if active else panel,
                                       fg=coral if active else ink)
            for i, channel in enumerate(self.tv_channels):
                stream = channel["source"].lower().startswith(("http://", "https://"))
                if self.tv_filter.get() not in ("All", "Streams" if stream else "Videos"):
                    continue
                kind = channel.get("kind") or ("Local video" if self.tv_local_file(channel) else "Stream")
                status = channel.get("status", "Not checked")
                ref = jellyfin_ref(channel["source"])
                if ref and ref[3]:
                    kind = "Live TV"
                    if ref[2] == JF_EMPTY:
                        status = "Login"
                        channel["ps5"] = "Needs key"
                    elif ref[0] in self.live_plugins and not self.live_plugins[ref[0]]:
                        channel["ps5"] = "Needs plugin"
                    elif self.live_plugins.get(ref[0]) and channel.get("ps5") in (None, "Needs plugin", "Needs key"):
                        channel["ps5"] = "Ready to sync"
                tone = ("good" if status in ("Ready", "OK", "Tuned") else
                        "warn" if status in ("Maybe", "On console", "Local", "Not checked") else "bad")
                shown = (urllib.parse.urlparse(channel["source"]).hostname if stream else
                         "PS5 Movies" if kind == "PS5 video" else "This PC")
                table.insert("", "end", iid=str(i), values=(channel["name"], shown, kind, status,
                                                            channel.get("ps5", "Not checked")),
                             tags=(("stripe",) if i % 2 else ()) + (tone,))
            visible = table.get_children()
            if visible:
                row = str(select) if str(select) in visible else visible[0]
                table.selection_set(row)
                table.focus(row)
                table.see(row)
            show_details()

        def convert_choice():
            exe = ffmpeg_path(self.saved_settings.get("ffmpeg", ""))
            if exe is None:
                messagebox.showinfo("ffmpeg is needed",
                                    "No ffmpeg was found, including the bundled copy.\n\nClick Install "
                                    "ffmpeg (or Locate… if you already have it), then add the video again.",
                                    parent=dialog)
            return exe

        def add_stream():
            url = simpledialog.askstring("Add stream or lineup", "Stream URL or M3U channel-list URL:", parent=dialog)
            if not url or not url.strip():
                return
            url = url.strip()
            name = re.sub(r"[_]+", " ", Path(urllib.parse.urlparse(url).path).stem) or "Stream channel"
            self.tv_status.set("Checking stream…")
            dialog.update_idletasks()
            lineup = []
            status, notes = check_stream(url, lineup=lineup)
            if status == "Channel list":
                choose_channels(url, lineup)
                return
            self.tv_channels.append({"name": name[:80], "source": url, "kind": "Stream",
                                     "status": status, "notes": notes})
            self.save_tv_channels()
            refresh(len(self.tv_channels) - 1)
            self.tv_status.set(f"{status}: {notes[0]}")

        def add_jellyfin():
            if self.jf_working:
                return
            chooser = tk.Toplevel(dialog)
            chooser.title("Import from Jellyfin")
            chooser.configure(bg="#14141e")
            chooser.transient(self)
            chooser.geometry("510x405")
            frame = ttk.Frame(chooser, padding=16)
            frame.pack(fill="both", expand=True)
            frame.columnconfigure(1, weight=1)

            saved_server = self.saved_settings.get("jellyfin_server") or next(iter(self.jf_keys), "")
            saved_key = self.jf_keys.get(saved_server, "")

            ttk.Label(frame, text="Jellyfin server", font=("", 11, "bold")).grid(
                row=0, column=0, columnspan=2, sticky="w")
            ttk.Label(frame, text="Address (IP[:port] or HTTPS):").grid(
                row=1, column=0, sticky="w", pady=(8, 0))
            server_var = tk.StringVar(value=saved_server)
            ttk.Entry(frame, textvariable=server_var).grid(
                row=1, column=1, sticky="ew", pady=(8, 0))
            ttk.Label(frame, text="API key:").grid(row=2, column=0, sticky="w", pady=6)
            key_var = tk.StringVar(value=saved_key)
            ttk.Entry(frame, textvariable=key_var, show="•").grid(row=2, column=1, sticky="ew", pady=6)
            remember = tk.BooleanVar(value=bool(self.saved_settings.get("jellyfin_server") and saved_key))
            server_var.trace_add("write", lambda *_: key_var.set(""))
            ttk.Checkbutton(frame, text="Remember in Windows Credential Manager", variable=remember,
                            state="normal" if keyring else "disabled").grid(
                row=3, column=1, sticky="w", pady=(0, 8))

            ttk.Label(frame, text="What to import", font=("", 11, "bold")).grid(
                row=4, column=0, columnspan=2, sticky="w")
            library = tk.BooleanVar(value=self.saved_settings.get("jellyfin_library", False))
            ttk.Checkbutton(frame, text="Movies and episodes (play directly on the PS5)",
                            variable=library).grid(row=5, column=0, columnspan=2, sticky="w", pady=(6, 0))
            live = tk.BooleanVar(value=self.saved_settings.get("jellyfin_live", True) or not library.get())
            ttk.Checkbutton(frame, text="Live TV channels",
                            variable=live).grid(row=6, column=0, columnspan=2, sticky="w", pady=4)
            note = ttk.Label(frame, text="", foreground="#c8bdce", wraplength=430, justify="left")
            note.grid(row=7, column=0, columnspan=2, sticky="w", pady=(4, 0))

            def refresh_hint(*_):
                note.configure(text=("For live TV with the PC off, install Leonida Live on Jellyfin once. "
                                     "Sync TV detects it automatically.") if live.get()
                               else "Movies and episodes stream directly from Jellyfin.")
            live.trace_add("write", refresh_hint)
            refresh_hint()

            answer = {}

            def fetch(save_only=False):
                server = server_var.get().strip()
                key = key_var.get().strip()
                if not server or not key:
                    note.configure(text="Enter both the server address and the API key.")
                    return
                if not save_only and not (live.get() or library.get()):
                    note.configure(text="Select Live TV or Movies and episodes.")
                    return
                try:
                    server = jellyfin_base(server, key)
                    self.saved_settings.update(jellyfin_live=live.get(), jellyfin_library=library.get())
                    self.set_jellyfin_key(server, key, remember.get())
                except ValueError:
                    note.configure(text="Check the address. Enter the API key separately.")
                    return
                except Exception:
                    note.configure(text="Could not update credentials. Check Windows Credential Manager and file access.")
                    return
                if not save_only:
                    answer.update(server=server, key=key, live=live.get(), library=library.get())
                refresh(selected())
                self.tv_status.set("Jellyfin key saved in Windows Credential Manager." if remember.get()
                                   else "Jellyfin key available for this session only.")
                chooser.destroy()

            buttons = ttk.Frame(frame)
            buttons.grid(row=8, column=0, columnspan=2, sticky="ew", pady=(14, 0))
            ttk.Button(buttons, text="Fetch", style="Accent.TButton", command=fetch).pack(side="right")
            ttk.Button(buttons, text="Apply settings", command=lambda: fetch(True)).pack(side="left")
            ttk.Button(buttons, text="Cancel", command=chooser.destroy).pack(side="right", padx=6)
            chooser.grab_set()
            dialog.wait_window(chooser)
            if not answer:
                return
            server, key = answer["server"], answer["key"]
            def load():
                lineup = []
                if answer["live"]:
                    lineup += jellyfin_channels(server, key)
                if answer["library"]:
                    lineup += jellyfin_library(server, key, lambda n, total: progress.put((n, total)))
                return lineup, discover_live_plugins(lineup)

            progress = SimpleQueue()
            def update_count():
                if not self.jf_working:
                    return
                while not progress.empty():
                    done, total = progress.get()
                    self.tv_status.set(f"Fetching Jellyfin movies and episodes… {done} of {total}")
                self.after(200, update_count)
            def loaded(result):
                lineup, plugins = result
                self.live_plugins.update(plugins)
                refresh(selected())
                self.tv_status.set(f"Jellyfin returned {len(lineup)} entries.")
                choose_channels(None, lineup)
            self.tv_status.set("Loading Jellyfin…")
            run_jellyfin(load, loaded)
            self.after(200, update_count)

        def choose_channels(url, lineup):
            existing = {jellyfin_draft(c["source"]) for c in self.tv_channels}
            choices = []
            for channel in lineup:
                source = channel["source"]
                if source != url and jellyfin_draft(source) not in existing:
                    existing.add(jellyfin_draft(source))
                    choices.append(channel)
            if not choices:
                self.tv_status.set("No new HTTP channels in this lineup.")
                return
            picker = tk.Toplevel(dialog)
            picker.title("Jellyfin · Add to TV Stations" if url is None else "Choose channels to add")
            picker.configure(bg="#14141e")
            picker.transient(self)
            picker.geometry("620x500")
            picker.minsize(490, 340)
            pane = ttk.Frame(picker, padding=12)
            pane.pack(fill="both", expand=True)
            notice = "Choose items to add. Items already in TV Stations are hidden."
            if url and any(c["source"] == url for c in self.tv_channels):
                notice += "\nAdding stations replaces the lineup URL in your draft."
            ttk.Label(pane, text=notice).pack(anchor="w", pady=(0, 8))
            categories = {}
            if url is None:
                for name in ("Live TV", "Movies", "TV Shows"):
                    rows = [i for i, c in enumerate(choices) if c.get("category") == name]
                    if rows:
                        categories[name] = rows
            if not categories:
                categories["Channels"] = list(range(len(choices)))
            current = next(iter(categories))
            tabs = ttk.Frame(pane)
            tabs.pack(fill="x", pady=(0, 8))
            buttons = {}
            searches = {}
            search = tk.StringVar()
            search_row = ttk.Frame(pane)
            search_row.pack(fill="x", pady=(0, 6))
            ttk.Label(search_row, text="Search").pack(side="left", padx=(0, 8))
            field = ttk.Entry(search_row, textvariable=search)
            field.pack(side="left", fill="x", expand=True)
            count = ttk.Label(search_row)
            count.pack(side="right", padx=(8, 0))
            listing = ttk.Frame(pane)
            listing.pack(fill="both", expand=True)
            stations = ttk.Treeview(listing, show="tree", selectmode="browse")
            scroll = ttk.Scrollbar(listing, command=stations.yview)
            stations.configure(yscrollcommand=scroll.set)
            scroll.pack(side="right", fill="y")
            stations.pack(fill="both", expand=True)
            checked, visible, pending = set(), [], None

            def update_count():
                count.configure(text=f"{len(visible):,} shown · {len(checked):,} selected")

            def repopulate(*_):
                nonlocal visible, pending
                if pending:
                    picker.after_cancel(pending)
                pending = None
                query = search.get().strip().casefold()
                visible = [i for i in categories[current] if query in choices[i]["name"].casefold()]
                stations.delete(*stations.get_children())
                for i in visible:
                    stations.insert("", "end", iid=str(i), text="  " + choices[i]["name"],
                                    image=self.check_photos[i in checked])
                stations.yview_moveto(0)
                update_count()

            def select_tab(name):
                nonlocal current
                searches[current] = search.get()
                current = name
                search.set(searches.get(name, ""))
                for key, button in buttons.items():
                    button.configure(style="Accent.TButton" if key == name else "TButton")
                repopulate()
                field.focus_set()

            for name, rows in categories.items():
                buttons[name] = ttk.Button(tabs, text=f"{name}   {len(rows):,}",
                                           command=lambda n=name: select_tab(n))
                buttons[name].pack(side="left", expand=True, fill="x", padx=2)

            def search_changed(*_):
                nonlocal pending
                if pending:
                    picker.after_cancel(pending)
                pending = picker.after(250, repopulate)

            search.trace_add("write", search_changed)

            def mark(index, enabled):
                if enabled:
                    checked.add(index)
                else:
                    checked.discard(index)
                if stations.exists(str(index)):
                    stations.item(str(index), image=self.check_photos[enabled])

            def toggle(row):
                if row:
                    index = int(row)
                    mark(index, index not in checked)
                    update_count()

            def mark_all(enabled):
                if pending:
                    repopulate()
                for index in visible:
                    mark(index, enabled)
                update_count()

            stations.bind("<ButtonRelease-1>", lambda e: toggle(stations.identify_row(e.y)))
            stations.bind("<space>", lambda e: toggle(stations.focus()))
            select_tab(current)

            def apply():
                selected = [choices[i] for i in sorted(checked)]
                if not selected:
                    return
                start = next((i for i, c in enumerate(self.tv_channels) if c["source"] == url),
                             len(self.tv_channels))
                self.tv_channels = [c for c in self.tv_channels if c["source"] != url]
                self.tv_channels[start:start] = selected
                self.save_tv_channels()
                picker.destroy()
                refresh(start)
                self.tv_status.set(f"Added {len(selected)} item(s). Use Sync TV to update the PS5.")

            actions = ttk.Frame(pane)
            actions.pack(fill="x", pady=(8, 0))
            ttk.Button(actions, text="Select shown", command=lambda: mark_all(True)).pack(side="left")
            ttk.Button(actions, text="Clear shown", command=lambda: mark_all(False)).pack(side="left")
            ttk.Button(actions, text="Add selected", command=apply).pack(side="right")
            ttk.Button(actions, text="Cancel", command=picker.destroy).pack(side="right")
            picker.grab_set()

        def convert_files(paths, group="Leonida TV", show="", *, compatibility=False):
            exe = convert_choice()
            if exe is None or not paths:
                return
            self.tv_media_dir.mkdir(parents=True, exist_ok=True)
            free = shutil.disk_usage(self.tv_media_dir).free
            if free < 2 * 1024 ** 3:
                answer = messagebox.askyesnocancel(
                    "Low disk space", f"Only {free / 1024 ** 3:.1f} GB free in\n{self.tv_media_dir}\n\n"
                    "A converted episode can be over 1 GB.\n\n"
                    "Yes: continue anyway   ·   No: choose another folder   ·   Cancel: stop",
                    parent=dialog)
                if answer is None:
                    return
                if not answer:
                    choose_folder()
                    if shutil.disk_usage(self.tv_media_dir).free < 2 * 1024 ** 3:
                        return
            taken = {p.name for p in self.tv_media_dir.iterdir() if p.is_file()}
            existing_sources = {c["source"].casefold() for c in self.tv_channels}
            existing_names = {c["name"].casefold() for c in self.tv_channels}
            added, skipped, errors = 0, 0, []
            for number, path in enumerate(paths, 1):
                display = clean_episode_name(path.stem)[:80]
                if show and show.casefold() not in display.casefold():
                    display = f"{show} - {display}"[:80]
                if compatibility:
                    display = display[:48] + " - Compatible"
                    taken.update(c["source"] for c in self.tv_channels if "/" not in c["source"])
                elif sanitize_media_name(display).casefold() in existing_sources:
                    skipped += 1
                    continue
                name = sanitize_media_name(display, ".ts", taken)
                source = name
                if source.casefold() in existing_sources:
                    skipped += 1
                    continue
                taken.add(name)
                target = self.tv_media_dir / name
                self.tv_status.set(f"Converting {number} of {len(paths)}: {path.name}")
                self.tv_meter.configure(value=0)
                dialog.update_idletasks()

                def report(ratio):
                    self.tv_meter.configure(value=ratio * 100)
                    dialog.update_idletasks()

                try:
                    convert_for_tv(path, target, exe, report, compatibility=compatibility)
                except (OSError, ValueError, RuntimeError) as error:
                    errors.append(f"{path.name}: {error}")
                    continue
                unique, suffix = display, 2
                while unique.casefold() in existing_names:
                    unique = f"{display} ({suffix})"
                    suffix += 1
                existing_names.add(unique.casefold())
                existing_sources.add(source.casefold())
                if source.casefold() in self.removed_tv_videos():
                    self.set_video_removed([source], False)
                self.tv_channels.append({
                    "name": unique, "source": source, "kind": "Local video", "group": group,
                    "status": "Ready", "local": str(target),
                    "notes": ["H.264/AAC MPEG-TS; uploaded to the TV menu's Movies folder."]})
                added += 1
                self.save_tv_channels()
                refresh(len(self.tv_channels) - 1)
            self.tv_meter.configure(value=100 if not errors else 0)
            self.tv_status.set(f"Converted {added} video(s)"
                               + (f" · {skipped} already listed" if skipped else "")
                               + (f" · {len(errors)} failed" if errors else ""))
            if errors:
                messagebox.showwarning("Some videos were not added", "\n".join(errors[:6]), parent=dialog)

        def make_compatible():
            index = selected()
            if index is None or getattr(self, "_busy", False) or self.jf_working:
                self.tv_status.set("Select a local video when the current operation finishes.")
                return
            channel = self.tv_channels[index]
            path = self.tv_local_file(channel)
            if not path or not path.is_file():
                self.tv_status.set("Choose a video stored on this PC. Download PS5-only videos first.")
                return
            if messagebox.askyesno("Re-encode for compatibility",
                    "Create a separate H.264 Baseline copy up to 720p30 with stereo AAC? "
                    "The original stays in your library. Use Sync TV to send the new copy.",
                    parent=dialog):
                convert_files([path], channel.get("group") or "Leonida TV", compatibility=True)

        def add_local():
            paths = filedialog.askopenfilenames(
                parent=dialog, title="Add videos to the TV playlist",
                filetypes=[("Video files", " ".join("*" + ext for ext in VIDEO_TYPES)), ("All files", "*.*")])
            if paths:
                convert_files([Path(path) for path in paths])

        def add_folder():
            path = filedialog.askdirectory(parent=dialog, title="Add every video in a folder")
            if not path:
                return
            files = collect_video_files([path])
            if not files:
                messagebox.showinfo("No videos", f"No supported video files were found in\n{path}.",
                                    parent=dialog)
                return
            exe = convert_choice()
            if exe is None:
                return
            reencode = 0
            for file in files:
                try:
                    info = probe_media(file, exe)
                    if (needs_compatibility(info) or info["video"] != "h264"
                            or info["width"] > 1920 or info["height"] > 1080):
                        reencode += 1
                except (OSError, ValueError, RuntimeError):
                    pass
            note = (f"\n\n{reencode} of them need re-encoding and can take minutes each."
                    if reencode else "\n\nThey are H.264 and convert quickly.")
            show = show_name_for(path)
            if messagebox.askyesno("Add folder", f"Add {len(files)} video file(s) from\n{path}?"
                                   f"{note}\n\nEach one becomes a “{show}” channel, in episode order.",
                                   parent=dialog):
                convert_files(files, show, show)

        def rename():
            index = selected()
            if index is None:
                return
            name = simpledialog.askstring("Rename channel", "Channel name:",
                                          initialvalue=self.tv_channels[index]["name"], parent=dialog)
            if name and name.strip():
                self.tv_channels[index]["name"] = re.sub(r"[\r\n]+", " ", name).strip()[:80]
                self.save_tv_channels()
                refresh(index)

        def remove():
            if getattr(self, "_busy", False) or self.jf_working:
                self.tv_status.set("Wait for the current operation to finish before removing an item.")
                return
            index = selected()
            if index is None:
                return
            channel = self.tv_channels[index]
            video = not channel["source"].lower().startswith(("http://", "https://"))
            if video:
                self.set_video_removed([channel["source"]])
            self.tv_channels.pop(index)
            self.save_tv_channels()
            refresh(min(index, len(self.tv_channels) - 1))
            self.tv_status.set("Removed from TV and sync. Files kept. Undo via Library → Restore videos."
                               if video else f"Removed “{channel['name']}” from the playlist.")

        def restore(filename):
            if getattr(self, "_busy", False) or self.jf_working:
                self.tv_status.set("Wait for the current operation to finish before restoring a video.")
                return
            self.set_video_removed([filename], False)
            self.load_tv_channels()
            index = next((i for i, c in enumerate(self.tv_channels)
                          if c["source"].casefold() == filename.casefold()), None)
            self.tv_filter.set("Videos")
            refresh(index)
            self.tv_status.set(f"Restored {filename} to TV and sync." if index is not None else
                               f"Sync enabled for {filename}. No copy currently listed.")

        def move(step):
            index = selected()
            if index is None:
                return
            target = table.prev(str(index)) if step < 0 else table.next(str(index))
            if not target:
                return
            other = int(target)
            self.tv_channels[index], self.tv_channels[other] = self.tv_channels[other], self.tv_channels[index]
            self.save_tv_channels()
            refresh(other)

        def run_jellyfin(task, done):
            if self.jf_working:
                return
            self.jf_working = True
            results = SimpleQueue()
            def work():
                try:
                    results.put((task(), None))
                except Exception as error:
                    results.put((None, error))
            def finish():
                if results.empty():
                    self.after(60, finish)
                    return
                self.jf_working = False
                result, error = results.get()
                if error:
                    if isinstance(error, urllib.error.HTTPError):
                        reason = f"HTTP {error.code}. Check API access and tuner availability."
                    elif isinstance(error, FileNotFoundError):
                        reason = "A local file is missing. Check the app installation and TLS certificates."
                    else:
                        reason = f"{type(error).__name__}. Check API access and tuner availability."
                    self.tv_status.set("Jellyfin: " + reason)
                    return
                done(result)
            threading.Thread(target=work, daemon=True).start()
            self.after(60, finish)

        def check_all(start=0, detected=False):
            if self.jf_working:
                return
            if start == 0 and not detected and any((r := jellyfin_ref(c["source"])) and r[3]
                                                   for c in self.tv_channels):
                def verified(plugins):
                    self.live_plugins.update(plugins)
                    check_all(0, True)
                run_jellyfin(lambda: discover_live_plugins(self.tv_channels), verified)
                return
            for n, channel in enumerate(self.tv_channels):
                if n < start:
                    continue
                self.tv_status.set(f"Checking {n + 1} of {len(self.tv_channels)}: {channel['name']}")
                self.tv_meter.configure(value=n / len(self.tv_channels) * 100)
                dialog.update_idletasks()
                local = self.tv_local_file(channel)
                ref = jellyfin_ref(channel["source"])
                if ref:
                    def checked(result, channel=channel, n=n):
                        channel["status"], channel["notes"] = result
                        refresh(selected())
                        check_all(n + 1)
                    source = ps5_stream_url(channel["source"], self.live_plugins) or channel["source"]
                    run_jellyfin(lambda: check_stream(source), checked)
                    return
                elif channel["source"].startswith(("http://", "https://")):
                    channel["status"], channel["notes"] = check_stream(channel["source"])
                elif local is not None and local.is_file():
                    channel["status"], channel["notes"] = "Ready", ["Found on this PC."]
                else:
                    channel["status"], channel["notes"] = "On console", [
                        f"No local copy; the playlist points to {channel['source']}."]
                if table.exists(str(n)):
                    table.set(str(n), "status", channel["status"])
            self.tv_meter.configure(value=100)
            self.tv_status.set("Playlist checked.")
            show_details()

        def check_ps5():
            host = self.host.get().strip()
            if not host:
                self.settings()
                host = self.host.get().strip()
            if not host:
                return
            user, password = self.login.get("username", ""), self.login.get("password", "")
            self.tv_status.set(f"Comparing with {host}:{self.port}…")
            dialog.update_idletasks()
            try:
                self.live_plugins.update(discover_live_plugins(self.tv_channels))
                with self.ftp_login(host, user, password, self.port) as ftp:
                    data = self.read_tv_playlist(ftp) or b""
                    playlist = self.synced_streams = set(data.decode("utf-8", "replace").splitlines())
                    media = {}
                    try:
                        ftp.cwd(TV_MEDIA_DIR)
                        for entry in ftp.nlst():
                            name = entry.rstrip("/").split("/")[-1]
                            if name in (".", ".."):
                                continue
                            try:
                                size = ftp.size(name)
                            except ftplib.error_perm:
                                continue
                            if size is not None:
                                media[name] = size
                    except ftplib.error_perm:
                        pass
                synced = 0
                for n, channel in enumerate(self.tv_channels):
                    if channel["source"].startswith(("http://", "https://")):
                        ref = jellyfin_ref(channel["source"])
                        url = ps5_stream_url(channel["source"], self.live_plugins)
                        channel["ps5"] = ("Needs key" if ref and ref[2] == JF_EMPTY else
                                          "Needs plugin" if url is None else
                                          "In playlist" if url in playlist else "Not in playlist")
                        synced += url in playlist
                    else:
                        local = self.tv_local_file(channel)
                        remote = media.get(Path(channel["source"]).name)
                        if local is None or not local.is_file():
                            channel["ps5"] = "PS5 only" if remote is not None else "Missing"
                        elif remote is None:
                            channel["ps5"] = "Not uploaded"
                        elif remote == local.stat().st_size:
                            channel["ps5"] = "Synced"
                            synced += 1
                        else:
                            channel["ps5"] = "Changed"
                    if table.exists(str(n)):
                        table.set(str(n), "ps5", channel["ps5"])
                self.tv_meter.configure(value=100)
                self.tv_status.set(f"Compared with PS5: {synced} of {len(self.tv_channels)} up to date. No files transferred.")
            except Exception as error:
                self.tv_status.set("Could not check the PS5.")
                messagebox.showerror("PS5 sync check failed", str(error), parent=dialog)

        def download():
            host = self.host.get().strip()
            if not host:
                self.settings()
                host = self.host.get().strip()
            if not host:
                return
            user, password = self.login.get("username", ""), self.login.get("password", "")
            self.tv_status.set(f"Reading tv.m3u from {host}…")
            dialog.update_idletasks()
            try:
                with self.ftp_login(host, user, password, self.port) as ftp:
                    data = self.read_tv_playlist(ftp, legacy=True) or b""
                channels = parse_m3u(data.decode("utf-8", "replace"))
            except Exception as error:
                messagebox.showerror("TV playlist download failed", str(error), parent=dialog)
                return
            if not channels:
                messagebox.showinfo("TV channels", "The PS5 playlist is empty.", parent=dialog)
                return
            if self.tv_channels and not messagebox.askyesno(
                    "Replace playlist?", f"Replace the {len(self.tv_channels)} local channel(s) "
                    f"with {len(channels)} from the PS5?", parent=dialog):
                return
            self.tv_channels = channels
            self.save_tv_channels()
            self.load_tv_channels()
            refresh(0)
            self.tv_status.set(f"Downloaded {len(channels)} channel(s) from the PS5.")

        def open_file():
            path = filedialog.askopenfilename(
                parent=dialog, title="Open an M3U playlist",
                filetypes=[("M3U playlist", "*.m3u *.m3u8"), ("All files", "*.*")])
            if not path:
                return
            try:
                channels = parse_m3u(Path(path).read_text(encoding="utf-8"))
            except OSError as error:
                messagebox.showerror("Could not open playlist", str(error), parent=dialog)
                return
            if not channels:
                messagebox.showinfo("Empty playlist", "No channels were found in that file.", parent=dialog)
                return
            if self.tv_channels and not messagebox.askyesno(
                    "Replace playlist?", f"Replace the current {len(self.tv_channels)} channel(s) with "
                    f"{len(channels)} from {Path(path).name}?", parent=dialog):
                return
            self.tv_channels = channels
            self.save_tv_channels()
            self.load_tv_channels()
            refresh(0)

        def save_as():
            path = filedialog.asksaveasfilename(
                parent=dialog, title="Save the TV playlist", defaultextension=".m3u",
                initialfile="tv.m3u", filetypes=[("M3U playlist", "*.m3u")])
            if path:
                try:
                    self.live_plugins.update(discover_live_plugins(self.tv_channels))
                    entries = self.playback_playlist()
                except ValueError as error:
                    self.tv_status.set(str(error))
                    return
                if any(jellyfin_ref(c["source"]) for c in entries) and not messagebox.askyesno(
                        "Export credentials?", "This playlist will contain the Jellyfin API key in plain text. "
                        "Live channels require the Leonida Live server plugin. Continue?", parent=dialog):
                    return
                Path(path).write_text(render_m3u(entries), encoding="utf-8")
                self.tv_status.set(f"Saved {Path(path).name}.")

        def choose_folder():
            path = filedialog.askdirectory(parent=dialog, initialdir=self.tv_media_dir,
                                           title="Choose where TV videos are kept")
            if path:
                self.tv_media_dir = Path(path)
                self.saved_settings["tv_output_dir"] = str(self.tv_media_dir)
                self.save_settings()
                self.tv_status.set(f"Movie folder: {self.tv_media_dir}")
                self.load_tv_channels()
                refresh()

        def install_ffmpeg():
            if not messagebox.askyesno(
                    "Install ffmpeg", "Install ffmpeg now with winget?\n\nA console window shows the "
                    "progress. When it finishes, add your video again.", parent=dialog):
                return
            try:
                subprocess.Popen(["winget", "install", "--id", "Gyan.FFmpeg", "-e",
                                  "--accept-source-agreements", "--accept-package-agreements"],
                                 creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))
            except OSError as error:
                messagebox.showerror("Could not start winget", str(error), parent=dialog)

        def locate_ffmpeg():
            path = filedialog.askopenfilename(
                parent=dialog, title="Choose ffmpeg",
                filetypes=[("ffmpeg", "ffmpeg.exe ffmpeg"), ("All files", "*.*")])
            if path:
                self.saved_settings["ffmpeg"] = path
                self.save_settings()
                refresh_converter()

        def refresh_converter():
            exe = ffmpeg_path(self.saved_settings.get("ffmpeg", ""))
            if exe is None:
                text = "Video converter: ffmpeg not found"
            elif exe == bundled_ffmpeg():
                text = "Video converter: bundled ffmpeg"
            else:
                text = f"Video converter: {exe}"
            converter_label.configure(text=text)
            install.state(["disabled"] if exe else ["!disabled"])
            if exe == bundled_ffmpeg() and exe is not None:
                converter.grid_remove()
            else:
                converter.grid()

        install = ttk.Button(converter, text="Install ffmpeg", command=install_ffmpeg, padding=(10, 4))
        install.grid(row=0, column=2, padx=(8, 0))
        ttk.Button(converter, text="Locate…", command=locate_ffmpeg, padding=(10, 4)).grid(row=0, column=1)

        add_row = ttk.Frame(tools)
        add_row.pack(side="left")
        for text, command in (("＋ Video", add_local), ("＋ Folder", add_folder),
                              ("＋ Stream", add_stream), ("Jellyfin", add_jellyfin)):
            ttk.Button(add_row, text=text, width=8, command=command).pack(side="left", padx=(0, 5))
        edit_row = ttk.Frame(tools)
        edit_row.pack(side="right")
        row_buttons = []
        for text, command, style in (("▶ Play", play, "Accent.TButton"), ("Rename", rename, "TButton"),
                                     ("Remove", remove, "Danger.TButton")):
            button = ttk.Button(edit_row, text=text, command=command, width=8, style=style)
            button.pack(side="left", padx=(5, 0))
            row_buttons.append(button)

        def manage_remote():
            if getattr(self, "_busy", False):
                self.tv_status.set("Wait for sync to finish before managing PS5 files.")
                return
            self.show_remote_tv_library()
            refresh()

        def live_setup():
            name = "Jellyfin.Plugin.LeonidaLive.dll"
            dll = (Path(sys._MEIPASS) / "server_plugin" / name if hasattr(sys, "_MEIPASS") else
                   Path(__file__).resolve().parent / "server/Leonida.Live/bin/Release/net10.0" / name)
            if not messagebox.askyesno(
                    "Jellyfin live TV",
                    "Leonida Live for Jellyfin lets the PS5 tune channels directly from Jellyfin 12.2. "
                    "Install once on the server, not on the PS5.\n\n"
                    "Place the DLL in a new Leonida Live_1.0.0.0 folder inside Jellyfin’s active plugins "
                    "directory. Restart Jellyfin when idle, then use Sync TV once.\n\n"
                    "Save the plugin DLL now?", parent=dialog):
                return
            target = filedialog.asksaveasfilename(parent=dialog, title="Save Leonida Live plugin",
                                                  initialfile=name, defaultextension=".dll",
                                                  filetypes=[("Jellyfin plugin", "*.dll")])
            if target:
                try:
                    shutil.copyfile(dll, target)
                except OSError as error:
                    messagebox.showerror("Could not save plugin", str(error), parent=dialog)
                    return
                self.tv_status.set("Plugin saved. Install it on Jellyfin, restart the server, then use Sync TV.")

        def dropdown(title):
            button = ttk.Menubutton(title_row, text=title, style="TV.TMenubutton")
            button.pack(side="right", padx=(6, 0))
            menu = tk.Menu(button, tearoff=False)
            button.configure(menu=menu)
            return menu

        library_menu = dropdown("Library")
        library_menu.add_command(label="Compare with PS5", command=check_ps5)
        library_menu.add_command(label="Manage PS5 files…", command=manage_remote)
        library_menu.add_command(label="Jellyfin live TV…", command=live_setup)
        library_menu.add_command(label="Re-encode for compatibility…", command=make_compatible)
        library_menu.add_separator()
        library_menu.add_command(label="Change movie folder…", command=choose_folder)
        restore_menu = tk.Menu(library_menu, tearoff=False)
        library_menu.add_cascade(label="Restore videos", menu=restore_menu)
        restore_index = library_menu.index("end")

        playlist_menu = dropdown("Playlist")
        playlist_menu.add_command(label="Open M3U file…", command=open_file)
        playlist_menu.add_command(label="Import playlist from PS5…", command=download)
        playlist_menu.add_command(label="Export M3U file…", command=save_as)
        playlist_menu.add_separator()
        playlist_menu.add_command(label="Check all sources", command=check_all)
        playlist_menu.add_separator()

        row_menu = tk.Menu(table, tearoff=False)
        row_menu.add_command(label="Play", accelerator="Enter", command=play)
        row_menu.add_command(label="Rename…", accelerator="F2", command=rename)
        row_menu.add_command(label="Re-encode for compatibility…", command=make_compatible)
        row_menu.add_separator()
        for menu in (playlist_menu, row_menu):
            menu.add_command(label="Move up", accelerator="Alt+Up", command=lambda: move(-1))
            menu.add_command(label="Move down", accelerator="Alt+Down", command=lambda: move(1))
        row_menu.add_separator()
        row_menu.add_command(label="Remove", accelerator="Del", command=remove)

        def context_menu(event):
            row = table.identify_row(event.y)
            if row:
                table.selection_set(row)
                table.focus(row)
                row_menu.tk_popup(event.x_root, event.y_root)
            return "break"

        table.bind("<Button-3>", context_menu)
        table.bind("<Alt-Up>", lambda _: move(-1) or "break")
        table.bind("<Alt-Down>", lambda _: move(1) or "break")
        table.bind("<Delete>", lambda _: remove())
        table.bind("<<TreeviewSelect>>", show_details)
        table.bind("<Double-1>", play)
        table.bind("<Return>", play)
        table.bind("<F2>", lambda _event: rename())
        dialog.bind("<<TvSyncRefresh>>", lambda _event: (self.load_tv_channels(), refresh(0)), add="+")
        table.bind("<Control-o>", lambda _event: open_file())
        table.bind("<Control-s>", lambda _event: save_as())
        if not self.tv_channels:
            self.load_tv_channels()
        refresh(0)
        refresh_converter()
        return dialog

    def show_local_library(self):
        root = self.last_output_dir
        if not root.is_dir():
            messagebox.showinfo("Local builds", f"No built song folders found at:\n{root}")
            return
        folders = [p for p in sorted(root.iterdir()) if p.is_dir() and (p / "song.mp3").is_file()]
        tracks = []
        for folder in folders:
            try:
                info = json.loads((folder / "info.json").read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                info = {}
            if not isinstance(info, dict):
                info = {}
            cover = next((p for p in (folder / "cover.jpg", folder / "cover.jpeg", folder / "cover.png")
                          if p.is_file()), None)
            tracks.append(dict(path=folder / "song.mp3", title=info.get("title") or folder.name,
                               artist=info.get("artist") or "", cover=str(cover) if cover else "", matched=True))
        action, selected_indices = self.show_checklist(
            "Local builds", [s["title"] for s in tracks], str(root),
            "locally", "Add to queue", tracks)
        selected = [folders[n] for n in selected_indices]
        if action == "add":
            added = 0
            for index in selected_indices:
                track = tracks[index]
                if any(song["path"].resolve() == track["path"].resolve() for song in self.songs):
                    continue
                self.songs.append(track)
                added += 1
            self.refresh()
            self.status.set(f"Added {added} local song(s) to the song list.")
        elif action == "delete" and selected and messagebox.askyesno(
                "Delete local builds",
                f"Permanently delete {len(selected)} selected folder(s) and their files?",
                parent=self):
            errors = []
            for folder in selected:
                try:
                    shutil.rmtree(folder)
                except OSError as e:
                    errors.append(f"{folder.name}: {e}")
            if errors:
                messagebox.showerror("Some folders could not be deleted", "\n".join(errors[:10]))
            else:
                messagebox.showinfo("Local builds", f"Deleted {len(selected)} local song folder(s).")
            self.status.set(f"Local builds: {len(selected) - len(errors)} deleted.")

    def show_checklist(self, title, items, description, action_label, extra_action_label=None, tracks=None):
        dialog = tk.Toplevel(self)
        dialog.title(title)
        dialog.configure(bg="#14141e")
        dialog.geometry("630x500")
        dialog.minsize(480, 310)
        dialog.transient(self)
        head = tk.Frame(dialog, bg="#24202f", padx=18, pady=12)
        head.pack(fill="x")
        tk.Label(head, text="LEONIDA   /   MUSIC LIBRARY", fg="#ffaaa1", bg="#24202f").pack(anchor="w")
        tk.Label(head, text="Local builds" if tracks is not None else "PS5 library",
                 font=("Segoe UI", 17, "bold"), fg="#f5eff2", bg="#24202f").pack(anchor="w")
        tk.Label(head, text=description, fg="#c8bdce", bg="#24202f", wraplength=460, justify="left").pack(anchor="w")
        chosen = set()
        result = {"action": "close", "indices": []}

        def finish(action):
            result["action"] = action
            result["indices"] = sorted(chosen)
            dialog.destroy()

        buttons = ttk.Frame(dialog, padding=12)
        buttons.pack(fill="x", side="bottom")
        actions = []
        if extra_action_label:
            actions.append(ttk.Button(buttons, text=extra_action_label, style="Accent.TButton", command=lambda: finish("add")))
        actions.append(ttk.Button(buttons, text=f"Delete {action_label}…", style="Danger.TButton", command=lambda: finish("delete")))
        for button in actions:
            button.pack(side="left", padx=3)
        ttk.Button(buttons, text="Close", command=dialog.destroy).pack(side="right")
        strip = ttk.Frame(dialog, padding=(16, 8))
        strip.pack(fill="x")
        count = ttk.Label(strip)
        count.pack(side="right")
        listing = ttk.Frame(dialog, padding=(12, 0))
        listing.pack(fill="both", expand=True)
        columns = ("title", "artist") if tracks is not None else ("title",)
        table = ttk.Treeview(listing, columns=columns, displaycolumns=columns, style="Library.Treeview",
                             show="tree headings", selectmode="none")
        icon_width = 56 if tracks is not None else 27
        table.column("#0", width=icon_width+10, minwidth=icon_width+10, stretch=False)
        table.heading("#0", text="")
        for col in columns:
            table.heading(col, text={"title":"Track", "artist":"Artist"}[col], anchor="w")
            table.column(col, anchor="w", width={"title":240, "artist":130}[col], minwidth=30)
        scroll = ttk.Scrollbar(listing, command=table.yview)
        scroll.pack(side="right", fill="y")
        table.configure(yscrollcommand=scroll.set)
        table.pack(fill="both", expand=True)
        row_icons = []
        table.tag_configure("stripe", background="#191822")
        table.tag_configure("checked", background="#3a2935", foreground="#fff0e9")
        for i, name in enumerate(items):
            values = [name]
            canvas = Image.new("RGBA", (icon_width, 22))
            if tracks is not None:
                values.append(tracks[i]["artist"])
                if tracks[i]["cover"]:
                    try:
                        with Image.open(tracks[i]["cover"]) as cover:
                            cover.thumbnail((22, 22), Image.Resampling.LANCZOS)
                            canvas.alpha_composite(cover.convert("RGBA"), (31, (22-cover.height)//2))
                    except (ValueError, OSError):
                        pass
            draw = ImageDraw.Draw(canvas)
            draw.rounded_rectangle((5, 5, 17, 17), radius=3, outline="#847889")
            unchecked = ImageTk.PhotoImage(canvas)
            draw.rounded_rectangle((5, 5, 17, 17), radius=3, fill="#ff9b90", outline="#ff9b90")
            draw.line([(7, 11), (10, 14), (15, 8)], fill="#291b22", width=2)
            row_icons.append((unchecked, ImageTk.PhotoImage(canvas)))
            table.insert("", "end", iid=str(i), values=values, image=unchecked, tags=("stripe",) if i%2 else ())

        def update():
            bulk.configure(text="Deselect all" if items and len(chosen) == len(items) else "Select all")
            count.configure(text=f"{len(chosen)} selected · {len(items)} tracks")
            for button in actions:
                button.state(["!disabled"] if chosen else ["disabled"])
        def mark(i, on):
            if on:
                chosen.add(i)
            else:
                chosen.discard(i)
            table.item(str(i), image=row_icons[i][on], tags=("checked",) if on else (("stripe",) if i%2 else ()))
        def toggle_all():
            on = len(chosen) < len(items)
            for i in range(len(items)):
                mark(i, on)
            update()
        def toggle(row):
            if row:
                i = int(row)
                mark(i, i not in chosen)
                table.focus(row)
                update()
        table.bind("<ButtonRelease-1>", lambda e: toggle(table.identify_row(e.y)))
        table.bind("<space>", lambda _: toggle(table.focus()))
        bulk = ttk.Button(strip, text="Select all", style="LibraryLink.TButton", command=toggle_all)
        bulk.pack(side="left")
        if not items:
            bulk.state(["disabled"])
        update()
        dialog.grab_set()
        dialog.wait_window()
        return result["action"], result["indices"]

    def upload_tree(self, ftp, root, target, host, remote_folders=None, mode="changed"):
        # Fail loudly rather than guessing relative to a server's chroot/root.
        # This avoids accidentally creating /data/data/... on chrooted FTP servers.
        ftp.cwd(target)
        cover_names = {"cover.jpg", "cover.jpeg", "cover.png"}
        names = {"song.mp3", "info.json"} | cover_names
        folders = {folder: [p for p in sorted(folder.iterdir()) if p.name in names and p.is_file()]
                   for folder in sorted(root.iterdir()) if (folder / "song.mp3").is_file()}
        remote_folders = {name.casefold() for name in (remote_folders or set())}
        existing_count = sum(folder.name.casefold() in remote_folders for folder in folders)
        total = sum(map(len, folders.values()))
        sent = 0
        skipped = 0
        self.progress(f"Checking PS5 · 0 of {total} files", 0, total)
        # v2 invalidates the old cache: earlier builds could leave files in
        # the parent folder because directory navigation happened per-file.
        cache_key = f"{host}|{target}|v2"
        cache = self.upload_state.setdefault(cache_key, {})
        for folder, files in folders.items():
            if not folder.is_dir():
                continue
            try:
                ftp.mkd(folder.name)
            except ftplib.error_perm:
                pass
            ftp.cwd(folder.name)
            try:
                remote_files = {
                    name.rstrip("/").split("/")[-1].casefold()
                    for name in ftp.nlst()
                }
            except ftplib.all_errors:
                remote_files = None
            for file in files:
                if file.is_file():
                    rel = f"{folder.name}/{file.name}"
                    stat = file.stat()
                    signature = {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns}
                    if file.name in cover_names:
                        signature = {"sha256": hashlib.sha256(file.read_bytes()).hexdigest()}
                    prior = cache.get(rel)
                    remote_size = None
                    try:
                        response = None if mode == "all" else ftp.size(file.name)
                        remote_size = int(response) if response is not None else None
                    except ftplib.error_perm as e:
                        if not str(e).startswith(("500", "502", "504")):
                            remote_size = None
                        else:
                            remote_size = "UNSUPPORTED"
                    remote_exists = (file.name.casefold() in remote_files
                                     if remote_files is not None else None)
                    preserve = mode == "missing" and (remote_exists is True or
                                             (remote_exists is None and isinstance(remote_size, int)))
                    unchanged = (
                        remote_exists is not False
                        and prior == signature
                        and (remote_size == stat.st_size
                             or (remote_size == "UNSUPPORTED" and remote_exists is True))
                    )
                    if mode != "all" and (unchanged or preserve):
                        skipped += 1
                    else:
                        self.status.set(f"Uploading file {sent + skipped + 1} of {total}: {rel}")
                        self.update_idletasks()
                        with file.open("rb") as stream:
                            ftp.storbinary(f"STOR {file.name}", stream)
                        sent += 1
                        cache[rel] = signature
                        self.save_upload_state()
                    self.progress(f"Syncing PS5 · {sent + skipped} of {total} files · {sent} sent",
                                  sent + skipped, total)
            if mode != "missing":
                local_covers = {file.name for file in files} & cover_names
                stale = cover_names - local_covers
                for name in stale if remote_files is None else stale & remote_files:
                    try:
                        ftp.delete(name)
                    except ftplib.error_perm:
                        if remote_files is not None:
                            raise
            # Return to the library root only after all files for this song
            # have been uploaded into its folder.
            ftp.cwd(target)
        return sent, skipped, existing_count


if __name__ == "__main__":
    App().mainloop()
