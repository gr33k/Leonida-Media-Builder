#!/usr/bin/env python3
"""Download the static ffmpeg build that ships inside the app.

Extracts bin/ffmpeg.exe (and its GPL license) into assets/ffmpeg/, which the
PyInstaller build bundles. Run this once before building from source.
"""
import shutil
import sys
import urllib.request
import zipfile
from pathlib import Path

URL = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"
ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "assets" / "ffmpeg"


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    archive = OUT.parent / "ffmpeg-essentials.zip"
    print(f"Downloading {URL} ...")
    urllib.request.urlretrieve(URL, archive)
    with zipfile.ZipFile(archive) as bundle:
        exe = next(n for n in bundle.namelist() if n.endswith("/bin/ffmpeg.exe"))
        license_name = next((n for n in bundle.namelist() if n.endswith("/LICENSE")), None)
        for name in (exe, license_name):
            if not name:
                continue
            data = bundle.read(name)
            target = OUT / ("ffmpeg.exe" if name.endswith("ffmpeg.exe") else "LICENSE.txt")
            target.write_bytes(data)
            print(f"Wrote {target} ({len(data) / 1024 / 1024:.1f} MB)")
    archive.unlink()
    if shutil.which("ffmpeg") is None and sys.platform == "win32":
        print("Done. The app finds the bundled copy automatically.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
