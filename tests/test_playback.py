import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from leonida_player_tool import App, TV_MEDIA_DIR, open_jellyfin_live, close_jellyfin_live
from playback import clock, ftp_source


class PlaybackTests(unittest.TestCase):
    def test_clock_and_ps5_urls(self):
        self.assertEqual(clock(-1), "00:00")
        self.assertEqual(clock(3661000), "1:01:01")
        url = ftp_source("console", 2121, {"username": "user", "password": "a@b"},
                         "/data/Station A/Track #1.flac")
        self.assertEqual(url, "ftp://user:a%40b@console:2121//data/Station%20A/Track%20%231.flac")
        with self.assertRaises(ValueError):
            ftp_source("", 2121, {}, "/data/song.mp3")

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = patch.object(Path, "home", return_value=Path(temp.name))
        home.start()
        self.addCleanup(home.stop)
        self.app = App()
        self.addCleanup(self.app.destroy)
        self.app.host.set("console")

    def test_song_controls_follow_filtered_order_and_stream_remote_tracks(self):
        app = self.app
        local = app.last_output_dir / "One" / "song.mp3"
        local.parent.mkdir(parents=True)
        local.touch()
        app.reload_target()
        remote = app.last_output_dir / "Two" / "song.mp3"
        app.remote_tracks["Leonida Play"] = {remote: dict(path=remote, artist="", title="Two", cover="")}
        app.refresh()
        with patch.object(app, "preview") as preview:
            app.play_song()
            self.assertEqual(preview.call_args.args[0]["source"], local.as_uri())
            preview.call_args.kwargs["step"](1)
            self.assertEqual(preview.call_args.args[0]["source"],
                             "ftp://console:2121//data/leonida/player/Two/song.mp3")
            app.filter.set("One")
            app.play_song()
            preview.call_args.kwargs["step"](1)
            self.assertEqual(preview.call_args.args[0]["source"], local.as_uri())

    def test_movie_uses_local_copy_or_console(self):
        app = self.app
        app.remote_movies = {"Clip.ts": 100}
        channel = {"name": "Clip", "source": "Clip.ts"}
        with patch.object(app, "preview") as preview:
            app.play_tv(channel)
            self.assertEqual(preview.call_args.args[0]["source"], f"ftp://console:2121/{TV_MEDIA_DIR}/Clip.ts")
            app.tv_media_dir.mkdir(parents=True)
            local = app.tv_media_dir / "Clip.ts"
            local.touch()
            app.play_tv(channel)
            self.assertEqual(preview.call_args.args[0]["source"], local.as_uri())

    def test_jellyfin_preview_seeks_original_without_changing_ps5_link(self):
        url = "https://example.org/jelly/Videos/movie/stream.ts?VideoCodec=h264&ApiKey=a%2Bb"
        channel = {"name": "Movie", "source": url}
        self.app.tv_channels = [channel]
        with patch.object(self.app, "preview") as preview:
            self.app.play_tv(channel)
            self.assertEqual(preview.call_args.args[0]["source"],
                             "https://example.org/jelly/Videos/movie/stream?Static=true&ApiKey=a%2Bb")
            self.assertEqual(preview.call_args.kwargs["fallback"], url)
            self.assertEqual(self.app.playback_playlist()[0]["source"], url)

    def test_live_preview_owns_only_its_own_tuner(self):
        app = self.app
        base = "https://example.org"
        channel = {"name": "Live", "source": base + "/Videos/test/master.m3u8?ApiKey=test"}
        with patch.object(app, "preview") as preview:
            app.play_tv(channel)
            self.assertIs(preview.call_args.kwargs["tune"], open_jellyfin_live)
            self.assertIs(preview.call_args.kwargs["release"], close_jellyfin_live)
            app.tv_channels = [channel]
            self.assertEqual(app.playback_playlist(), [])
