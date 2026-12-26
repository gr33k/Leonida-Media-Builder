<h1 align="center">
  <img src="assets/leonida-logo.png" alt="" width="88" height="88"><br>
  Leonida Media Builder
</h1>

<p align="center">
  Build radio stations and TV playlists for the <strong>Leonida Mod Menu</strong> on PS5.<br>
  Match artwork, preview your media, convert videos and sync over FTP.
</p>

<p align="center">
  <strong><a href="https://github.com/gr33k/Leonida-MP3-Builder/releases/latest">Windows downloads</a></strong>
  &nbsp;·&nbsp; <a href="https://github.com/gr33k/Leonida-MP3-Builder/wiki/User-Manual">User manual</a>
  &nbsp;·&nbsp; <a href="docs/Release-Notes.md">v0.3.0 release notes</a>
</p>

**Version note:** This branch documents v0.3.0. If the latest release is v0.2.0, its Windows app is the earlier MP3 Builder. The download page lists the files available for each release.

![National Geographic playing in the Leonida TV menu on PS5](assets/ps5-jellyfin-live.jpg)

## Your first station library

1. In **Radio Stations**, select Leonida Play for MP3s or a personal station for MP3, FLAC, WAV or OGG. Choose **Add audio** or **Station options → Add audio folder**.
2. Click **Match all**. Confident matches are applied automatically; uncertain ones go into a review dialog with artwork, artist, album and lyrics-edition labels.
3. Click **Build locally** to create player-ready folders in `Documents/LeonidaPlayer`. To send them to the console, open **Settings**, enter the PS5 FTP connection, **Test connection**, save, then click **Build + upload**.
4. On the PS5, select **Leonida Play** in the mod menu’s radio options.

## What you can do

- **Sync radio**, **Sync TV** or **Sync all** from either view. The summary shows each transfer direction and flags skipped streams.
- **Play media in the Windows app.** Select a track, movie or stream and click **▶ Play**. The portable build includes the VLC playback engine and FFmpeg.
- **Match a whole album without renaming the files.** The Deezer search understands common track numbers, featured artists, album names and bitrate tags. It favors the original album when the catalog identifies it. Enable **Review every match** if you want the final say.
- **Keep control of the artwork.** Compare covers side by side in the results list, supply your own JPG or PNG, or keep existing images during a rescan. The builder converts progressive JPEGs and resizes oversized art for the player.
- **Manage local and console libraries.** Filter and sort the build queue, bring previously built songs back into it, or select songs to remove from either library.
- **Send only what you need.** Upload new and changed files, fill missing files only, or force a one-time full re-upload from the chevron next to **Build + upload**. Changed covers are detected by content.
- **Remember your connection.** Set the IP, port and remote folder once; optionally store the login in Windows Credential Manager or macOS Keychain.

## TV channels

For Leonida Menu v0.7.1, **Sync TV** writes eligible channels to `/data/leonida/mods/tv/m3u/tv.m3u` and syncs movies separately. The legacy playlist stays intact. The desktop builder can close after sync.

Jellyfin Fetch separates **Live TV**, **Movies** and **TV Shows**. Movies, episodes and ordinary direct streams work without a plugin.

### Leonida Live for Jellyfin (upcoming v0.3.0)

**Leonida Live** is an optional Jellyfin server plugin for live tuner channels. Install it once on Jellyfin 12.2, restart the server, then use **Sync TV**. Jellyfin tunes each channel on demand, so the builder can stay closed.

The v0.3.0 package includes `Leonida.Live.v1.0.0.zip` for server administrators and the same DLL inside the Windows app. Choose either installation method. **[Installation, configuration and troubleshooting](docs/Leonida-Live.md)** · [Release notes](docs/Release-Notes.md)

### TV library

See [PS5 playback screenshots](docs/PS5-Playback.md) for a Jellyfin movie, a live channel and a local video playing in Leonida.

- **Streams:** add HLS or MPEG-TS URLs; the checker reports **OK**, **Login**, **Encrypted**, **Unsupported** or **Error** before you upload.
- **Local videos:** MP4, MKV, AVI, MOV, WMV, WebM and more become H.264/AAC MPEG-TS, capped at 1080p with console-safe names. **＋ Folder** imports a whole season in episode order.
- **Playback trouble?** Right-click a local video and choose **Re-encode for compatibility…**. Sync the separate copy, then test it on PS5 before removing the original.
- **PS5 sync:** **Library → Compare with PS5** refreshes the PS5 column without transferring media. **Library → Manage PS5 files** lists remote TV media so you can delete files or the playlist.

## Radio stations

The mod menu puts up to eight of your own stations on the radio wheel, and the app manages them next to Leonida Play in one view with a tab per station.

- **One queue per station:** each tab keeps its own songs, loaded from its folder on this PC.
- **Large libraries:** the builder has no song-count cap. Leonida documents 2,000 songs per personal station. Leonida Play has a separate 64 MiB limit per MP3.
- **Formats:** MP3, FLAC, WAV and OGG can be added. FLAC, WAV and OGG are written as FLAC and MP3 stays MP3, with titles, artists and embedded cover art.
- **Sync both ways:** Sync to PS5, Pull from PS5, or Compare with PS5 to see every console file as In sync, Changed or On PS5 only and download or delete just the ones you pick.

## Run from source

Use Python 3.10+ with Tkinter on Windows x64. The embedded player uses Windows window handles. From the repository folder:

```bash
python -m pip install -r requirements.txt
python tools/fetch_ffmpeg.py
python tools/fetch_vlc.py  # Windows x64 playback
python leonida_player_tool.py
```

The Windows EXE needs no Python installation. For folder layout, build limits, FTP troubleshooting and packaging instructions, see the **[user manual](docs/User-Manual.md)**.

**Credits:** Mod menu by **AlexZero**. This is an independent community utility; it is not affiliated with Rockstar Games, PlayStation or Deezer.
