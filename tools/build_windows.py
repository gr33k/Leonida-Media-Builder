"""Build the desktop app and the matching installable Jellyfin plugin archive."""
import argparse
import hashlib
import shutil
import ssl
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path


def package_plugin(root, output):
    project = root / "server/Leonida.Live/Leonida.Live.csproj"
    subprocess.run(["dotnet", "build", str(project), "-c", "Release"], check=True)
    props = ET.parse(project).getroot().find("PropertyGroup")
    version = props.findtext("Version")
    framework = props.findtext("TargetFramework")
    dll = project.parent / "bin/Release" / framework / (props.findtext("AssemblyName") + ".dll")
    output.mkdir(parents=True, exist_ok=True)
    archive = output / f"Leonida.Live.v{version}.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        bundle.write(dll, f"Leonida Live_{version}.0/{dll.name}")
        bundle.write(root / "docs/Leonida-Live.md", "INSTALL.md")
    return dll, archive


def write_checksums(paths):
    lines = []
    for path in paths:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        lines.append(f"{digest.hexdigest()}  {path.name}\n")
    (paths[0].parent / "SHA256SUMS.txt").write_text("".join(lines), encoding="ascii", newline="\n")


def main():
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--onedir", action="store_true")
    mode.add_argument("--plugin-only", action="store_true", help="Build the Jellyfin ZIP without PyInstaller")
    mode.add_argument("--release", action="store_true", help="Use GitHub asset names and stage release notes")
    parser.add_argument("--distpath", default="dist")
    options = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    output = Path(options.distpath).resolve()
    dll, archive = package_plugin(root, output)
    if options.plugin_only:
        print(archive)
        return
    if not (root / "assets/vlc/libvlc.dll").is_file():
        subprocess.run([sys.executable, "tools/fetch_vlc.py"], cwd=root, check=True)
    command = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--windowed",
               "--onedir" if options.onedir else "--onefile", "--name", "Leonida Media Builder",
               "--distpath", str(output), "--workpath", "build-windows", "--specpath", "build-windows",
               "--icon", str(root / "assets/leonida.ico"),
               "--add-data", f"{root / 'assets/leonida.ico'};assets",
               "--add-data", f"{root / 'assets/ffmpeg'};ffmpeg",
               "--add-data", f"{root / 'assets/vlc'};vlc_runtime",
               "--add-data", f"{dll};server_plugin",
               "--exclude-module", "numpy", "--collect-all", "keyring"]
    # Some Python distributions load a supplemental distrust list beside ssl.py.
    pem = Path(ssl.__file__).with_name("codex-rejected-cas.pem")
    if pem.exists():
        command.extend(["--add-data", f"{pem};."])
    for package in ("keyring", "jaraco.classes", "jaraco.functools", "jaraco.context"):
        command.extend(["--copy-metadata", package])
    subprocess.run([*command, "leonida_player_tool.py"], cwd=root, check=True)
    if not options.onedir:
        exe = output / "Leonida Media Builder.exe"
        if options.release:
            exe = exe.replace(output / "Leonida.Media.Builder.exe")
            shutil.copyfile(root / "docs/Release-Notes.md", output / "Release-Notes.md")
        write_checksums([exe, archive])


if __name__ == "__main__":
    main()
