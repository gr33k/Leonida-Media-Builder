"""Extract the verified 64-bit VLC runtime for embedded playback."""
import hashlib
from pathlib import Path
import shutil
import sys
import tempfile
import urllib.request
import zipfile


VERSION = "3.0.24"
URL = f"https://download.videolan.org/pub/videolan/vlc/{VERSION}/win64/vlc-{VERSION}-win64.zip"
SHA256 = "fcf30850371ad10c9373cc4f0f4501e7dee49e3e9ae9f20c72fb2661a1ca6323"
OUT = Path(__file__).resolve().parents[1] / "assets" / "vlc"
FILES = {"libvlc.dll", "libvlccore.dll", "COPYING.txt", "AUTHORS.txt", "README.txt"}
MODULES = {"access", "audio_filter", "audio_mixer", "audio_output", "codec", "d3d11", "d3d9",
           "demux", "meta_engine", "misc", "packetizer", "spu", "stream_filter",
           "text_renderer", "video_chroma", "video_filter", "video_output"}


def extract(archive):
    with archive.open("rb") as stream:
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
        if digest.hexdigest() != SHA256:
            raise ValueError("VideoLAN archive checksum mismatch")
    with zipfile.ZipFile(archive) as bundle:
        for entry in bundle.namelist():
            parts = entry.split("/")[1:]
            if not ((len(parts) == 1 and parts[0] in FILES) or
                    (len(parts) == 3 and parts[0] == "plugins" and parts[1] in MODULES
                     and parts[2].endswith("_plugin.dll"))):
                continue
            dest = OUT.joinpath(*parts)
            dest.parent.mkdir(parents=True, exist_ok=True)
            with bundle.open(entry) as src, dest.open("wb") as dst:
                shutil.copyfileobj(src, dst)
    if not (OUT / "libvlc.dll").is_file() or not (OUT / "plugins/codec/libavcodec_plugin.dll").is_file():
        raise ValueError("Missing VLC libraries")
    print(f"VLC {VERSION}: {len(list(OUT.rglob('*.dll')))} embedded libraries")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        if len(sys.argv) > 1:
            archive = Path(sys.argv[1])
        else:
            archive = Path(folder) / "vlc.zip"
            urllib.request.urlretrieve(URL, archive)
        extract(archive)
