import io
import json
import ftplib
import shutil
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch
import tkinter as tk
from tkinter import ttk

from leonida_player_tool import (App, check_stream, clean_episode_name, collect_video_files,
                                convert_for_tv, ffmpeg_path, parse_m3u, probe_media, render_m3u,
                                sanitize_media_name, show_name_for, jellyfin_channels, jellyfin_library,
                                display_source, sanitize_station_name, station_audio_files, split_song_name)


class FakeFtp:
    """A tiny in-memory FTP tree for the library sync tests."""

    def __init__(self, dirs=("/",), files=None):
        self.dirs = set(dirs)
        self.files = dict(files or {})
        self.cwd_path = "/"

    def resolve(self, path):
        import posixpath
        return posixpath.normpath(path if path.startswith("/") else
                                 posixpath.join(self.cwd_path, path))

    def cwd(self, path):
        target = self.resolve(path)
        if target != "/" and target not in self.dirs:
            raise ftplib.error_perm("550 No such file or directory")
        self.cwd_path = target

    def mkd(self, name):
        self.dirs.add(self.resolve(name))

    def pwd(self):
        return self.cwd_path

    def nlst(self):
        prefix = self.cwd_path.rstrip("/") + "/"
        children = set()
        for path in self.dirs | set(self.files):
            if path.startswith(prefix) and path != self.cwd_path:
                children.add(prefix + path[len(prefix):].split("/")[0])
        return sorted(children)

    def size(self, name):
        target = self.resolve(name)
        if target in self.files:
            return self.files[target]
        if target in self.dirs:
            return 65536  # the PS5 FTP server reports a size for folders too
        raise ftplib.error_perm("550 No such file")

    def storbinary(self, command, stream, blocksize=8192, callback=None):
        data = stream.read()
        self.files[self.resolve(command.split(" ", 1)[1])] = len(data)
        if callback:
            callback(data)

    def retrbinary(self, command, callback):
        size = self.size(command.split(" ", 1)[1])
        callback(b"\0" * size)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


class SyncAllTests(unittest.TestCase):
    def test_short_radio_download_preserves_local_copy(self):
        with tempfile.TemporaryDirectory() as path:
            root = Path(path)
            target = root / "test.mp3"
            target.write_bytes(b"original")
            ftp = FakeFtp(["/music"], {"/music/test.mp3": 100})
            ftp.retrbinary = lambda command, callback: callback(b"short")
            app = App.__new__(App)
            app.last_output_dir = root
            with self.assertRaisesRegex(OSError, "Incomplete download"):
                app.sync_library_down(ftp, "/music", root)
            self.assertEqual(target.read_bytes(), b"original")

    def test_large_audio_import_is_uncapped_and_station_specific(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(Path, "home", return_value=Path(directory)), \
                patch.object(App, "startup_sync"):
            app = App()
            try:
                paths = [Path(directory) / f"Artist - Track {i:04}.mp3" for i in range(2001)]
                with patch("leonida_player_tool.filedialog.askopenfilenames", return_value=paths):
                    app.add_songs()
                self.assertEqual(len(app.songs), 2001)
                self.assertNotIn("PS5 max", app.queue_heading.get())
                (app.station_dir / "Large").mkdir(parents=True)
                app.pick_target("Large")
                app.add_audio_paths(paths[:2000])
                self.assertEqual(app.queue_heading.get(), "2000 tracks")
                app.add_audio_paths(paths)
                self.assertEqual(len(app.table.get_children()), 2001)
                self.assertIn("PS5 max 2,000", app.queue_heading.get())
                app.pick_target("Leonida Play")
                self.assertEqual(len(app.songs), 2001)
            finally:
                app.destroy()

    def test_unchanged_playlist_needs_no_consent_or_upload(self):
        import leonida_player_tool as m
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(Path, "home", return_value=Path(directory)), \
                patch.object(App, "startup_sync"):
            app = App()
            try:
                entries = [{"name": "Movie", "source": "https://example.org/Videos/film/stream.ts?ApiKey=test"}]
                ftp = FakeFtp(dirs=("/", m.TV_PLAYLIST_DIR))
                ftp.retrbinary = lambda command, callback: callback(render_m3u(entries).encode())
                consent = MagicMock(return_value=True)
                self.assertEqual(app.sync_tv_media(ftp, entries=entries, confirm=consent), (0, 0))
                consent.assert_not_called()
                self.assertEqual(ftp.files, {})
                entries_changed = [{**entries[0], "name": "New name"}]
                self.assertEqual(app.sync_tv_media(ftp, entries=entries_changed, confirm=consent), (1, 0))
                consent.assert_called_once()
            finally:
                app.destroy()

    @unittest.skipUnless(ffmpeg_path(), "Requires FFmpeg")
    def test_new_station_count_updates_without_navigating(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(Path, "home", return_value=Path(directory)):
            app = App()
            ftp = FakeFtp(dirs=("/", "/data", "/data/leonida"))
            try:
                app.auto_match.set(False)
                app.host.set("example.invalid")
                with patch("leonida_player_tool.simpledialog.askstring", return_value="Leonida Rap"):
                    app.new_station_inline()
                app.update()
                card = app.station_buttons["Leonida Rap"]
                self.assertIn("0 tracks", card["text"])
                tracks = [Path(directory) / f"Artist - Song {i:02}.mp3" for i in range(13)]
                subprocess.run([str(ffmpeg_path()), "-v", "error", "-f", "lavfi", "-i", "anullsrc",
                                "-t", "0.2", str(tracks[0])], check=True)
                for track in tracks[1:]:
                    shutil.copyfile(tracks[0], track)
                with patch("leonida_player_tool.filedialog.askopenfilenames", return_value=tracks):
                    app.add_songs()
                self.assertIn("13 tracks", card["text"])
                with patch.object(app, "ftp_login", return_value=ftp), patch.object(app, "auto_sync_status"), \
                        patch("leonida_player_tool.messagebox.showerror") as error:
                    app.build_upload()
                    error.assert_not_called()
                self.assertEqual(len(ftp.files), 13)
                self.assertEqual(app.build_target.get(), "Leonida Rap")
                self.assertIn("13 tracks", card["text"])
                app.geometry("820x600")
                app.filter.set("Song 01")
                app.update()
                self.assertEqual(app.queue_heading.get(), "1 of 13 tracks")
                self.assertIn("13 tracks", card["text"])
                app.table.selection_set("1")
                app.remove_selected()
                self.assertIn("12 tracks", card["text"])
            finally:
                app.destroy()

    def test_sync_all_round_trip(self):
        import leonida_player_tool

        ftp = FakeFtp(
            dirs=("/", "/data", "/data/leonida", "/data/leonida/player",
                  "/data/leonida/music", "/data/leonida/music/Rock Hits",
                  "/data/leonida/mods", "/data/leonida/mods/tv",
                  "/data/leonida/mods/tv/movies"),
            files={"/data/leonida/player/Old/song.mp3": 100,
                   "/data/leonida/music/Rock Hits/Artist - One.flac": 200,
                   "/data/leonida/mods/tv/movies/Cops.ts": 300,
                   "/data/leonida/tv.m3u": 19})
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(Path, "home", return_value=Path(directory)):
            home = Path(directory)
            player_new = home / "Documents/LeonidaPlayer/New"
            player_new.mkdir(parents=True)
            (player_new / "song.mp3").write_bytes(b"a" * 100)
            station = home / "Documents/LeonidaStations/Rock Hits"
            station.mkdir(parents=True)
            (station / "Artist - Two.flac").write_bytes(b"b" * 200)
            tv_dir = home / "Documents/LeonidaTV"
            tv_dir.mkdir()
            (tv_dir / "Local Clip.ts").write_bytes(b"c" * 400)
            app = App()
            app.update()
            app.host.set("console.example.org")
            app.port = 2121
            app.login = {}
            with patch.object(app, "ftp_login", return_value=ftp), \
                    patch.object(leonida_player_tool.threading, "Thread",
                          side_effect=lambda target, **kw: type("Inline", (), {
                              "start": lambda self: target()})()) as fake_thread:
                app.sync_all(quiet=True)
                self.assertTrue(fake_thread.called, app.status.get())
                app.update()
                self.assertFalse(app._busy)
            self.assertEqual(ftp.files["/data/leonida/player/New/song.mp3"], 100)
            self.assertEqual(ftp.files["/data/leonida/music/Rock Hits/Artist - Two.flac"], 200)
            self.assertEqual(ftp.files["/data/leonida/mods/tv/movies/Local Clip.ts"], 400)
            self.assertEqual((tv_dir / "Cops.ts").stat().st_size, 300)
            self.assertEqual((home / ".leonida_player/tv.m3u").stat().st_size, 19)
            app.destroy()

    def test_startup_lists_remote_only_media_without_transfers(self):
        music = "/data/leonida/music"
        movies = "/data/leonida/mods/tv/movies"
        player = "/data/leonida/player"
        ftp = FakeFtp(dirs=(music, music + "/Dance", movies, player, player + "/Track"),
                      files={music + "/Dance/Artist - One.flac": 100,
                             music + "/Dance/Artist - Two.mp3": 300,
                             movies + "/Show.ts": 500, movies + "/.resume": 5,
                             player + "/Track/song.mp3": 900})
        ftp.retrbinary = ftp.storbinary = MagicMock(side_effect=AssertionError("Media transfer"))
        with tempfile.TemporaryDirectory() as directory, patch.object(Path, "home", return_value=Path(directory)):
            app = App()
            try:
                app.host.set("example.invalid")
                app.tv_playlist_path.parent.mkdir(exist_ok=True)
                app.tv_playlist_path.write_text("#EXTM3U\nhttps://example.org/live\n", encoding="utf-8")
                app.last_output_dir.mkdir(parents=True)
                (app.last_output_dir / "PC.ts").write_bytes(b"x")
                app.switch_view("tv")
                with patch.object(app, "ftp_login", return_value=ftp):
                    app.startup_sync()
                    def complete():
                        if app._listing:
                            app.after(20, complete)
                        else:
                            app.quit()
                    app.after(20, complete)
                    deadline = app.after(3000, app.quit)
                    app.mainloop()
                    app.after_cancel(deadline)
                ftp.retrbinary.assert_not_called()
                self.assertEqual(set(app.station_buttons), {"Leonida Play", "Dance"})
                self.assertEqual([app.table.set(i, "title") for i in app.table.get_children()], ["Track"])
                self.assertEqual({app.tv_table.set(i, "kind") for i in app.tv_table.get_children()},
                                 {"Stream", "Local video", "PS5 video"})
                def buttons(parent):
                    for widget in parent.winfo_children():
                        if isinstance(widget, tk.Button):
                            yield widget
                        yield from buttons(widget)
                for key, expected in (("Videos", 2), ("Streams", 1), ("All", 3)):
                    next(b for b in buttons(app.view_tv) if b["text"].startswith(key)).invoke()
                    self.assertEqual(len(app.tv_table.get_children()), expected)
                app.switch_view("queue")
                app.station_buttons["Dance"].invoke()
                self.assertEqual([app.table.set(i, "title") for i in app.table.get_children()], ["One", "Two"])
                self.assertEqual(app.songs, [])
                self.assertFalse(app.station_dir.exists())
            finally:
                app.destroy()


class TvHelpersTests(unittest.TestCase):
    def test_live_plugin_links_are_reusable_and_drafts_are_redacted(self):
        import leonida_player_tool as m
        base = "https://example.org/jelly"
        channels = [{"name": name, "source": f"{base}/Videos/{name}/master.m3u8?ApiKey=secret"}
                    for name in ("one", "two")]
        with patch.object(m, "jellyfin_request", side_effect=[
                {"LeonidaLive": 1}, [{"Id": "user", "Policy": {"EnableLiveTvAccess": True}}]]) as api:
            plugins = m.discover_live_plugins(channels)
            self.assertEqual(api.call_count, 2)
        self.assertEqual(plugins, {base: "user"})
        for c in channels:
            url = m.ps5_stream_url(c["source"], plugins)
            self.assertEqual(url, f"{base}/Leonida/Live/{c['name']}.ts?UserId=user&ApiKey=secret")
            self.assertEqual(m.ps5_stream_url(url, plugins), url)
            self.assertNotIn("secret", m.jellyfin_draft(url))
            self.assertNotIn("secret", m.display_source(url))
            self.assertIsNone(m.ps5_stream_url(m.jellyfin_draft(url), plugins))
            with patch("urllib.request.urlopen", return_value=io.BytesIO(b"test")), \
                    patch.object(m, "check_ts_sample", return_value=("OK", [])), \
                    patch.object(m, "open_jellyfin_live") as tune:
                self.assertEqual(check_stream(url)[0], "OK")
                tune.assert_not_called()

    def test_tv_and_global_sync_use_permanent_menu_playlist_only(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(Path, "home", return_value=Path(directory)), \
                patch.object(App, "startup_sync"), \
                patch("leonida_player_tool.discover_live_plugins", return_value={"https://example.org": None}) as discover, \
                patch("leonida_player_tool.messagebox.askyesno") as confirm, \
                patch("leonida_player_tool.open_jellyfin_live") as start, \
                patch.object(App, "ftp_login") as login, \
                patch("leonida_player_tool.threading.Thread",
                      side_effect=lambda target, **kw: type("Inline", (), {"start": lambda self: target()})()):
            app = App()
            self.addCleanup(app.destroy)
            app.host.set("console")
            app.jf_keys["https://example.org"] = "test"
            app.tv_channels = [{"name": name, "source": f"https://example.org/Videos/{name}/master.m3u8?ApiKey=test"}
                               for name in ("first", "second")]
            app.tv_channels.append({"name": "News", "source": "https://example.org/news.ts"})
            app.save_tv_channels()
            app.switch_view("tv")
            app.tv_table.selection_set("1")
            def buttons(parent):
                for child in parent.winfo_children():
                    if isinstance(child, ttk.Button):
                        yield child
                    yield from buttons(child)
            def click(label):
                next(b for b in buttons(app) if b["text"] == label).invoke()
                app.update()
                self.assertFalse(app._busy, app.status.get())
            ftp = login.return_value = FakeFtp(files={"/data/leonida/tv.m3u": 128})
            ftp.storbinary = MagicMock(wraps=ftp.storbinary)
            app._busy = False
            confirm.return_value = False
            click("Sync TV")
            start.assert_not_called()
            ftp.storbinary.assert_not_called()
            self.assertIn("Playlist kept", app.tv_status.get())
            confirm.return_value = True
            click("Sync radio")
            ftp.storbinary.assert_not_called()
            for label in ("Sync TV", "⇅ Sync all"):
                ftp.storbinary.reset_mock()
                click(label)
                self.assertIn("2 live: plugin unavailable", app.tv_status.get())
                self.assertEqual(ftp.files["/data/leonida/tv.m3u"], 128)
                data = ftp.storbinary.call_args.args[1].getvalue()
                self.assertEqual(ftp.files["/data/leonida/mods/tv/m3u/tv.m3u"], len(data))
                self.assertIn(b"news.ts", data)
                self.assertNotIn(b"ApiKey", data)
                self.assertEqual(app.tv_table.set("0", "ps5"), "Needs plugin")
            start.assert_not_called()
            app.tv_channels = app.tv_channels[:2]
            ftp.storbinary.reset_mock()
            click("Sync TV")
            ftp.storbinary.assert_not_called()
            discover.return_value = {"https://example.org": "user"}
            click("⇅ Sync all")
            data = ftp.storbinary.call_args.args[1].getvalue()
            self.assertEqual(data.count(b"/Leonida/Live/"), 2)
            self.assertNotIn(b"LiveStreamId", data)
            self.assertEqual(app.tv_table.set("0", "ps5"), "In playlist")
            start.assert_not_called()

    def test_jellyfin_live_check_opens_and_releases_tuner(self):
        import leonida_player_tool as m
        source = "https://example.org/Videos/ch/master.m3u8?ApiKey=test"
        api = [[{"Id": "tv"}], {"MediaSources": [{"LiveStreamId": "session"}]}, {}]
        media = io.BytesIO(b"G" + b"\0" * 187 + b"G" + b"\0" * 187 + b"G" + b"\0" * 187)
        with patch.object(m, "jellyfin_request", side_effect=api) as request, \
                patch.object(m, "check_ts_sample", return_value=("OK", ["H.264 / AAC"])) as check, \
                patch("urllib.request.urlopen", return_value=media) as fetch:
            self.assertEqual(check_stream(source)[0], "OK")
            check.assert_called_once()
            self.assertTrue(request.call_args_list[1].args[3]["AutoOpenLiveStream"] == "true")
            self.assertIn("/Videos/ch/stream.ts?", fetch.call_args.args[0])
            self.assertIn("LiveStreamId=session", fetch.call_args.args[0])
            self.assertIn("MaxFramerate=30", fetch.call_args.args[0])
            self.assertIn("TranscodingMaxAudioChannels=2", fetch.call_args.args[0])
            self.assertEqual(request.call_args.args[2], "/LiveStreams/Close")
            self.assertNotIn("session", display_source(fetch.call_args.args[0]))

    def test_ts_checker_distinguishes_codec_from_container(self):
        import leonida_player_tool as m
        sample = (b"G" + bytes(187)) * 10
        with patch.object(m, "bundled_ffmpeg", return_value="ffmpeg"), \
                patch("subprocess.run") as probe:
            probe.return_value.returncode = 0
            for video, fps, audio, expected in (("h264", 30, "aac", "OK"),
                                                 ("h264", 60, "aac", "Maybe"),
                                                 ("hevc", 30, "aac", "Unsupported"),
                                                 ("h264", 30, "ac3", "Unsupported")):
                probe.return_value.stderr = (f"Video: {video}, yuv420p, 1280x720, {fps} fps\n"
                                             f"Audio: {audio}, 48000 Hz, stereo").encode()
                self.assertEqual(m.check_ts_sample(sample)[0], expected)
            self.assertEqual(m.check_ts_sample(b"not a video")[0], "Error")
            self.assertEqual(probe.call_args.kwargs["input"], sample)
            self.assertIn("pipe:0", probe.call_args.args[0])

    def test_live_check_failed_stream_still_releases_tuner(self):
        import leonida_player_tool as m
        source = "https://example.org/Videos/ch/master.m3u8?ApiKey=test"
        with patch.object(m, "open_jellyfin_live", return_value="temporary") as opened, \
                patch.object(m, "close_jellyfin_live") as close, \
                patch("urllib.request.urlopen", side_effect=TimeoutError):
            self.assertEqual(check_stream(source)[0], "Error")
            opened.assert_called_once()
            close.assert_called_once_with("temporary")

    def test_jellyfin_vault_opt_in_and_forget_no_plaintext(self):
        import leonida_player_tool as m
        base, key = "https://example.org", "private_key"
        vault = {}
        with tempfile.TemporaryDirectory() as directory, patch.object(Path, "home", return_value=Path(directory)), \
                patch.object(m, "keyring") as backend:
            backend.get_password.side_effect = lambda service, name: vault.get((service, name))
            backend.set_password.side_effect = lambda service, name, value: vault.update({(service, name): value})
            backend.delete_password.side_effect = lambda service, name: vault.pop((service, name))
            app = App()
            try:
                app.tv_channels = [{"name": "TV", "source": f"{base}/Videos/one/master.m3u8?ApiKey={key}"},
                                   {"name": "Film", "source": f"{base}/Videos/two/stream.ts?ApiKey={key}"}]
                app.set_jellyfin_key(base, key, True)
                self.assertEqual(vault[(m.JF_VAULT, base)], key)
                self.assertNotIn(key, app.tv_playlist_path.read_text(encoding="utf-8"))
                self.assertNotIn(key, app.config_path.read_text(encoding="utf-8"))
                self.assertEqual(len(app.playback_playlist()), 1)
                self.assertEqual(app.playback_playlist()[0]["name"], "Film")
                app.set_jellyfin_key(base, key, False)
                self.assertFalse(vault)
                app.jf_keys.clear()
                app.load_tv_channels()
                self.assertEqual(check_stream(app.tv_channels[0]["source"])[0], "Login")
                backend.set_password.side_effect = RuntimeError("locked")
                with self.assertRaises(RuntimeError):
                    app.set_jellyfin_key(base, key, True)
                self.assertNotIn(key, app.config_path.read_text(encoding="utf-8"))
            finally:
                app.destroy()

    def test_jellyfin_pages_use_station_and_source_ids(self):
        station = {"Id": "fox", "Name": "KTTV FOX HD", "ChannelNumber": "511",
                   "CurrentProgram": {"Id": "not-a-station"}, "MediaSources": [{"Id": "native-source"}]}
        pages = [io.BytesIO(json.dumps({"Items": [item], "StartIndex": n, "TotalRecordCount": 2}).encode())
                 for n, item in enumerate([station, {**station, "Id": "fox-sd", "ChannelNumber": "11"}])]
        with patch("urllib.request.urlopen", side_effect=pages) as fetch:
            channels = jellyfin_channels("192.168.1.2", "test&key")
        self.assertIn("StartIndex=1", fetch.call_args.args[0])
        self.assertEqual([c["name"] for c in channels], ["511 KTTV FOX HD", "11 KTTV FOX HD"])
        url = channels[0]["source"]
        self.assertTrue(url.startswith("http://192.168.1.2:8096/Videos/fox/master.m3u8?"))
        self.assertIn("ApiKey=test%26key", url)
        self.assertIn("MediaSourceId=native-source", url)
        self.assertNotIn("test%26key", display_source(url))

    def test_names_are_console_safe_and_unique(self):
        self.assertEqual(sanitize_media_name("Café del Mar: Live?"), "Cafe del Mar Live.ts")
        self.assertEqual(sanitize_media_name("CON"), "TV channel.ts")
        self.assertEqual(sanitize_media_name("Show", ".ts", {"Show.ts"}), "Show (2).ts")
        self.assertEqual(sanitize_media_name("  ..  "), "TV channel.ts")
        self.assertLessEqual(len(sanitize_media_name("x" * 200)), 67)

    def test_folder_scan_takes_videos_in_episode_order(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory) / "Season 1"
            folder.mkdir()
            for name in ("Show - S01E10 - Finale.mkv", "Show - S01E02 - Mijo.mp4",
                         "Show - S01E02 - Mijo.nfo", "thumb.jpg", "notes.txt"):
                (folder / name).write_bytes(b"x")
            files = collect_video_files([folder])
            self.assertEqual([f.name for f in files],
                             ["Show - S01E02 - Mijo.mp4", "Show - S01E10 - Finale.mkv"])

    def test_season_folder_is_named_after_its_show(self):
        self.assertEqual(show_name_for(Path(r"Z:\TV_Shows\Better Call Saul\Season 1")),
                         "Better Call Saul")
        self.assertEqual(show_name_for(Path(r"Z:\TV_Shows\Better Call Saul\S01")), "Better Call Saul")
        self.assertEqual(show_name_for(Path(r"Z:\TV_Shows\Better Call Saul")), "Better Call Saul")

    def test_release_tags_are_dropped_from_display_names(self):
        self.assertEqual(clean_episode_name("Better Call Saul - S01E01 - Uno Bluray-1080p"),
                         "Better Call Saul - S01E01 - Uno")
        self.assertEqual(clean_episode_name("Show.S01E02.720p.WEB-DL.x264"), "Show S01E02")
        self.assertEqual(clean_episode_name("Marathon"), "Marathon")

    def test_jellyfin_library_builds_direct_play_urls(self):
        users = io.BytesIO(json.dumps([{"Id": "user-1", "Policy": {"IsAdministrator": True}}]).encode())
        movie = {"Id": "movie-1", "Name": "Some Movie", "MediaSources": [{"Id": "source-1"}]}
        episode = {"Id": "ep-1", "Name": "Pilot", "SeriesName": "Some Show",
                   "ParentIndexNumber": 1, "IndexNumber": 2}
        page = io.BytesIO(json.dumps({"Items": [movie, episode], "StartIndex": 0,
                                     "TotalRecordCount": 2}).encode())
        progress = []
        with patch("urllib.request.urlopen", side_effect=[users, page]):
            channels = jellyfin_library("https://jelly.example", "key",
                                        lambda done, total: progress.append(done))
        self.assertEqual(progress, [2])
        self.assertEqual([c["name"] for c in channels], ["Some Movie", "Some Show - S01E02 Pilot"])
        self.assertEqual([c["category"] for c in channels], ["Movies", "TV Shows"])
        self.assertTrue(channels[0]["source"].startswith("https://jelly.example/Videos/movie-1/stream.ts?"))
        self.assertIn("MediaSourceId=source-1", channels[0]["source"])
        self.assertIn("UserId=user-1", channels[1]["source"])

    def test_library_sync_uploads_only_new_and_changed(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(Path, "home", return_value=Path(directory)):
            local = Path(directory) / "local"
            (local / "Show").mkdir(parents=True)
            (local / "Show" / "a.ts").write_bytes(b"a" * 10)
            (local / "Show" / "b.ts").write_bytes(b"b" * 20)
            ftp = FakeFtp(dirs={"/", "/data/leonida/player", "/data/leonida/player/Show"},
                          files={"/data/leonida/player/Show/a.ts": 10})
            app = App()
            app.update()
            sent, skipped = app.sync_library_up(ftp, local, "/data/leonida/player")
            self.assertEqual((sent, skipped), (1, 1))
            self.assertEqual(ftp.files["/data/leonida/player/Show/b.ts"], 20)
            ftp.files["/data/leonida/player/Show/a.ts"] = 99
            got, skipped = app.sync_library_down(ftp, "/data/leonida/player", local)
            self.assertEqual((got, skipped), (1, 1))
            self.assertEqual((local / "Show" / "a.ts").stat().st_size, 99)
            app.destroy()

    def test_folder_name_hints_the_album(self):
        seen = {}

        def fake_find(title, artist, original, hint, review):
            seen["hint"] = hint
            return {"title": title, "artist": {"name": artist}, "album": {"title": "Europop"}}

        song = {"path": Path("01 Eiffel 65 - Too Much of Heaven.flac"), "title": "Too Much of Heaven",
                "artist": "Eiffel 65", "album_hint": "Europop"}
        with patch("leonida_player_tool.find_recording", side_effect=fake_find), \
                patch.object(App, "apply_recording", return_value="Europop"):
            App.lookup_song(song, "Too Much of Heaven Eiffel 65")
        self.assertEqual(seen["hint"], "Europop")

    def test_track_numbers_are_not_part_of_the_artist(self):
        self.assertEqual(split_song_name("01 Papa Roach - Infest"), ("Papa Roach", "Infest"))
        self.assertEqual(split_song_name("12 - Last Resort"), ("", "Last Resort"))
        self.assertEqual(split_song_name("99 Problems"), ("", "99 Problems"))
        self.assertEqual(split_song_name("Nevermind - 01 - Smells Like Teen Spirit"),
                         ("Nevermind", "Smells Like Teen Spirit"))
        self.assertEqual(split_song_name("Artist - 320 kbps - Song"), ("Artist", "Song"))
        self.assertEqual(split_song_name("04-sublime-badfish-chupa"), ("sublime", "badfish-chupa"))

    def test_station_folder_helpers(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            for name in ("B Song.mp3", "a song.flac", "cover.jpg", "notes.txt", "Z.wav"):
                (folder / name).write_bytes(b"x")
            self.assertEqual([p.name for p in station_audio_files(folder)],
                             ["a song.flac", "B Song.mp3", "Z.wav"])
        self.assertEqual(sanitize_station_name("Rock: Hits"), "Rock Hits")
        self.assertEqual(sanitize_station_name("Rock Hits", ["rock hits"]), "Rock Hits (2)")
        with self.assertRaises(ValueError):
            sanitize_station_name("///")

    def test_playlist_round_trip_keeps_attrs_and_names(self):
        text = ('\ufeff#EXTM3U\n#EXTINF:-1 group-title="Movies" tvg-logo="x.png",My Movie\n'
                "https://example.com/movie.m3u8\n#EXTINF:-1,Local\n/data/leonida/tv/Local.ts\n")
        channels = parse_m3u(text)
        self.assertEqual([c["name"] for c in channels], ["My Movie", "Local"])
        self.assertEqual(channels[0]["group"], "Movies")
        self.assertEqual(channels[0]["logo"], "x.png")
        self.assertEqual(parse_m3u(render_m3u(channels)), channels)


class StreamCheckTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        ts = (b"\x47" + b"\0" * 187) * 3

        class Handler(BaseHTTPRequestHandler):
            routes = {
                "/ok.m3u8": (200, "application/vnd.apple.mpegurl",
                             b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=800000,CODECS=\"avc1.4d401f,mp4a.40.2\"\na.m3u8\n"),
                "/enc.m3u8": (200, "application/vnd.apple.mpegurl",
                              b"#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI=\"key.bin\"\n#EXTINF:4,\na.ts\n"),
                "/hevc.m3u8": (200, "application/vnd.apple.mpegurl",
                               b"#EXTM3U\n#EXT-X-STREAM-INF:CODECS=\"hvc1.1.6.L93.B0\"\na.m3u8\n"),
                "/live.ts": (200, "video/mp2t", ts),
                "/jf/master.m3u8": (200, "application/vnd.apple.mpegurl",
                                    b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=800000,"
                                    b"CODECS=\"avc1.4d401f,mp4a.40.2\"\nmedia.m3u8\n"),
                "/jf/media.m3u8": (500, "text/plain", b"transcode failed"),
                "/jf/good/master.m3u8": (200, "application/vnd.apple.mpegurl",
                                        b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=800000,"
                                        b"CODECS=\"avc1.4d401f,mp4a.40.2\"\nmedia.m3u8\n"),
                "/jf/ok.m3u8": (200, "application/vnd.apple.mpegurl",
                               b"#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4,\nseg.ts\n"),
                "/jf/seg.ts": (200, "video/mp2t", ts),
                "/lineup.m3u": (200, "text/plain", b"#EXTM3U\n" + b"# filler\n" * 9000
                                + b'#EXTINF:-1 group-title="News",News, Live\nfeeds/news\n'),
                "/login.ts": (401, "text/plain", b"no"),
            }

            def do_GET(self):
                route = self.path.split("?", 1)[0]
                if route == "/jf/good/media.m3u8":
                    route = "/jf/ok.m3u8"
                elif route == "/jf/good/seg.ts":
                    route = "/jf/seg.ts"
                status, kind, body = self.routes.get(route, (404, "text/plain", b"missing"))
                self.send_response(status)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def test_hls_and_mpeg_ts(self):
        self.assertEqual(check_stream(self.base + "/ok.m3u8")[0], "OK")
        self.assertEqual(check_stream(self.base + "/live.ts")[0], "OK")

    def test_full_lineup_is_imported_without_expanding_hls(self):
        stations = []
        self.assertEqual(check_stream(self.base + "/ok.m3u8", lineup=stations)[0], "OK")
        self.assertFalse(stations)
        self.assertEqual(check_stream(self.base + "/lineup.m3u", lineup=stations)[0], "Channel list")
        self.assertEqual(parse_m3u(render_m3u(stations)), [
            {"name": "News, Live", "group": "News", "logo": "", "source": self.base + "/feeds/news"}])

    def test_jellyfin_live_session_unsupported_but_open_playlist_is_ok(self):
        self.assertEqual(check_stream(self.base + "/jf/master.m3u8?ApiKey=x")[0], "Unsupported")
        self.assertEqual(check_stream(self.base + "/jf/good/master.m3u8?ApiKey=x")[0], "OK")

    def test_rejects_what_the_menu_cannot_play(self):
        self.assertEqual(check_stream("https://example.com/stream.mpd")[0], "Unsupported")
        self.assertEqual(check_stream(self.base + "/enc.m3u8")[0], "Encrypted")
        self.assertEqual(check_stream(self.base + "/hevc.m3u8")[0], "Unsupported")
        self.assertEqual(check_stream(self.base + "/login.ts")[0], "Login")

    def test_local_path_is_not_requested(self):
        self.assertEqual(check_stream("/data/leonida/tv/show.ts")[0], "Local")


@unittest.skipUnless(ffmpeg_path(), "ffmpeg is not installed")
class ConversionTests(unittest.TestCase):
    def test_compatibility_conversion_and_menu(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(Path, "home", return_value=Path(directory)), \
                patch.object(App, "startup_sync"), \
                patch("leonida_player_tool.messagebox.askyesno", return_value=True):
            app = App()
            self.addCleanup(app.destroy)
            app.tv_media_dir.mkdir(parents=True, exist_ok=True)
            src = app.tv_media_dir / "Episode.ts"
            subprocess.run([str(ffmpeg_path()), "-v", "error", "-f", "lavfi", "-i",
                            "testsrc2=size=640x480:rate=30000/1001:duration=1", "-vf", "setsar=10/11",
                            "-c:v", "libx264", str(src)], check=True)
            original = src.read_bytes()
            auto = convert_for_tv(src, Path(directory) / "auto.ts")
            self.assertEqual(probe_media(auto)["sar"], 1)
            app.switch_view("tv")
            app.tv_table.selection_set("0")
            tv_menu(app, "Library").invoke("Re-encode for compatibility…")
            copy = app.tv_media_dir / "Episode - Compatible.ts"
            self.assertEqual(probe_media(copy)["sar"], 1)
            self.assertEqual(src.read_bytes(), original)
            self.assertEqual(len(app.tv_channels), 2)

    def test_convert_keeps_h264_and_caps_resolution(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            source = folder / "clip.mp4"
            subprocess.run([str(ffmpeg_path()), "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                            "testsrc=size=2560x1440:rate=24:duration=2", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(source)], check=True)
            target = convert_for_tv(source, folder / "clip.ts")
            info = probe_media(target)
            self.assertEqual(info["video"], "h264")
            self.assertEqual((info["width"], info["height"]), (1920, 1080))


def tv_menu(app, title):
    def find(widget):
        for child in widget.winfo_children():
            if isinstance(child, ttk.Menubutton) and child["text"] == title:
                return child
            found = find(child)
            if found is not None:
                return found
    return app.nametowidget(str(find(app.view_tv)["menu"]))


class RemoteTvLibraryTests(unittest.TestCase):
    def test_lists_and_deletes_remote_tv_files(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(Path, "home", return_value=Path(directory)):
            app = App()
            app.update()
            ftp = MagicMock()
            ftp.__enter__.return_value = ftp
            sizes = {"tv.m3u": 100, "Episode 1.ts": 1000, "Episode 2.ts": 2000}
            ftp.size.side_effect = lambda name: sizes.get(name)
            ftp.nlst.return_value = ["Episode 1.ts", "Episode 2.ts"]
            app.host.set("127.0.0.1")
            app.tv_channels = [{"name": "Episode 1", "source": "/data/leonida/tv/Episode 1.ts"}]
            app.save_tv_channels()

            def walk(widget):
                for child in widget.winfo_children():
                    yield child
                    yield from walk(child)

            def interact():
                library = next(w for w in app.winfo_children()
                               if isinstance(w, tk.Toplevel) and w.title() == "PS5 TV library")
                widgets = list(walk(library))
                table = next(w for w in widgets if isinstance(w, ttk.Treeview))
                self.assertEqual(set(table.get_children()), {"Episode 1.ts", "Episode 2.ts"})
                self.assertEqual(table.set("Episode 1.ts", "playlist"), "✓")
                table.selection_set(("Episode 1.ts", "Episode 2.ts"))
                with patch("leonida_player_tool.messagebox.askyesno", return_value=True):
                    next(w for w in widgets if isinstance(w, ttk.Button)
                         and w["text"] == "Delete selected…").invoke()
                ftp.delete.assert_any_call("Episode 1.ts")
                ftp.delete.assert_any_call("Episode 2.ts")
                ftp.storbinary.assert_not_called()  # Movies are independent of the stream playlist.
                self.assertEqual(app.tv_channels, [])
                next(w for w in widgets if isinstance(w, ttk.Button) and w["text"] == "Close").invoke()

            app.switch_view("tv")
            with patch.object(app, "ftp_login", return_value=ftp):
                app.after(200, interact)
                tv_menu(app, "Library").invoke("Manage PS5 files…")
            app.destroy()


class TvWindowTests(unittest.TestCase):
    def test_compact_tv_toolbar_and_filtered_reordering(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(Path, "home", return_value=Path(directory)), \
                patch.object(App, "startup_sync"):
            app = App()
            try:
                app.geometry("820x600")
                app.tv_channels = [{"name": "A", "source": "https://example.org/a.ts"},
                                   {"name": "Film", "source": "Film.ts"},
                                   {"name": "B", "source": "https://example.org/b.ts"}]
                app.switch_view("tv")
                app.update()
                def widgets(parent):
                    for child in parent.winfo_children():
                        yield child
                        yield from widgets(child)
                controls = {str(w["text"]): w for w in widgets(app.view_tv)
                            if isinstance(w, (ttk.Button, ttk.Menubutton, tk.Button)) and w.winfo_ismapped()}
                for label in ("Close", "Download from PS5", "Check PS5 sync"):
                    self.assertNotIn(label, controls)
                for label in ("Playlist", "Library", "▶ Play", "Rename", "Remove", "Jellyfin"):
                    self.assertEqual(controls[label].winfo_width(), controls[label].winfo_reqwidth())
                next(w for label, w in controls.items() if label.startswith("Streams")).invoke()
                self.assertEqual(app.tv_table.selection(), ("0",))
                tv_menu(app, "Playlist").invoke("Move down")
                self.assertEqual([c["name"] for c in app.tv_channels], ["B", "Film", "A"])
                self.assertEqual(app.tv_table.selection(), ("2",))
            finally:
                app.destroy()

    def test_removed_videos_stay_out_of_discovery_and_both_sync_directions_until_restored(self):
        import leonida_player_tool as m
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(Path, "home", return_value=Path(directory)), \
                patch.object(App, "startup_sync"):
            folder = Path(directory) / "Documents/LeonidaTV"
            folder.mkdir(parents=True)
            local = folder / "Local.ts"
            local.write_bytes(b"movie")
            remote = m.TV_MEDIA_DIR + "/Remote.ts"
            ftp = FakeFtp(dirs=("/", m.TV_MEDIA_DIR), files={remote: 12})

            def widgets(parent):
                for child in parent.winfo_children():
                    yield child
                    yield from widgets(child)

            app = App()
            try:
                app.remote_movies = {"Remote.ts": 12}
                app.switch_view("tv")
                app.update()
                remove = next(w for w in widgets(app.view_tv)
                              if isinstance(w, ttk.Button) and w["text"] == "Remove")
                self.assertEqual(len(app.tv_channels), 2)
                for _ in range(2):
                    app.tv_table.selection_set("0")
                    remove.invoke()
                    app.view_tv.event_generate("<<TvSyncRefresh>>")
                    app.update()
                self.assertFalse(app.tv_channels)
            finally:
                app.destroy()
            app = App()
            try:
                self.assertEqual(app.sync_tv_media(ftp), (0, 0))
                self.assertEqual(ftp.files, {remote: 12})
                self.assertEqual(local.read_bytes(), b"movie")
                self.assertFalse((folder / "Remote.ts").exists())
                app.switch_view("tv")
                app.update()
                self.assertFalse(app.tv_channels)
                menu = app.nametowidget(str(tv_menu(app, "Library").entrycget("Restore videos (2)", "menu")))
                menu.invoke(0)
                self.assertEqual([c["source"] for c in app.tv_channels], ["Local.ts"])
                self.assertEqual(app.tv_channels[0]["ps5"], "Not uploaded")
                menu.invoke(0)
                self.assertEqual(app.sync_tv_media(ftp), (1, 1))
            finally:
                app.destroy()

    def test_window_renames_checks_and_removes_channels(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(Path, "home", return_value=Path(directory)):
            home = Path(directory)
            media = home / "tv"
            media.mkdir()
            video = media / "show.ts"
            video.write_bytes(b"\x47" + b"\0" * 376)
            app = App()
            app.update()
            app.host.set("127.0.0.1")
            app.tv_channels = [
                {"name": "Show", "source": "/data/leonida/tv/show.ts", "kind": "Local video",
                 "status": "Ready", "local": str(video)},
                {"name": "Live", "source": "https://example.com/live.m3u8", "kind": "Stream",
                 "status": "OK"}]
            app.save_tv_channels()
            done = []

            def walk(widget):
                for child in widget.winfo_children():
                    yield child
                    yield from walk(child)

            def inspect():
                dialog = app.view_tv
                widgets = list(walk(dialog))
                table = next(w for w in widgets if isinstance(w, ttk.Treeview))
                self.assertEqual(len(table.get_children()), 2)
                table.selection_set("0")
                with patch("leonida_player_tool.simpledialog.askstring", return_value="Renamed"), \
                        patch("leonida_player_tool.check_stream", return_value=("OK", ["test"])):
                    next(w for w in widgets if isinstance(w, ttk.Button) and w["text"] == "Rename").invoke()
                    self.assertEqual(table.set("0", "name"), "Renamed")
                    self.assertIn("Renamed", app.tv_playlist_path.read_text(encoding="utf-8"))
                    tv_menu(app, "Playlist").invoke("Check all sources")
                    self.assertEqual(table.set("0", "status"), "Ready")
                ftp = MagicMock()
                ftp.__enter__.return_value = ftp
                ftp.nlst.return_value = ["show.ts"]
                ftp.size.side_effect = lambda name: video.stat().st_size if name == "show.ts" else None
                ftp.retrbinary.side_effect = lambda command, callback: callback(
                    b"#EXTM3U\nhttps://example.com/live.m3u8\n")
                with patch.object(app, "ftp_login", return_value=ftp):
                    tv_menu(app, "Library").invoke("Compare with PS5")
                self.assertEqual(table.set("0", "ps5"), "Synced")
                self.assertEqual(table.set("1", "ps5"), "In playlist")
                with patch.object(app, "sync_all") as sync:
                    next(w for bar in app.winfo_children() for w in bar.winfo_children()
                         if isinstance(w, ttk.Button) and w["text"] == "Sync TV").invoke()
                    sync.assert_called_once_with(scope="tv")
                ftp.cwd.assert_any_call("/data/leonida/mods/tv/movies")
                uploaded = render_m3u(app.playback_playlist()).encode()
                self.assertIn(b"https://example.com/live.m3u8", uploaded)
                self.assertNotIn(b"/data/leonida", uploaded)
                table.selection_set("0")
                next(w for w in widgets if isinstance(w, ttk.Button) and w["text"] == "Remove").invoke()
                self.assertEqual(len(app.tv_channels), 1)
                done.append(True)
                dialog.destroy()

            app.switch_view("tv")
            app.after_idle(inspect)
            app.update()
            self.assertTrue(done)
            self.assertIn("Live", app.tv_playlist_path.read_text(encoding="utf-8"))
            app.destroy()
