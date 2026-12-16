"""Offline regression tests. No Discord login, credentials or network required."""
import asyncio
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch


def load_bot():
    """Load a fresh copy with external services stubbed at the import boundary."""
    modules = {name: MagicMock() for name in (
        "discord", "discord.ext", "discord.ui", "yt_dlp", "spotipy",
        "spotipy.oauth2", "aiohttp", "credentials", "browser_cookie3",
    )}
    discord = modules["discord"]
    discord.PCMVolumeTransformer = object
    discord.ui = modules["discord.ui"]
    discord.ui.View = object
    discord.ui.button.return_value = lambda method: method
    client = modules["discord.ext"].commands.Bot.return_value
    client.command.return_value = lambda fn: fn
    client.check.side_effect = client.event.side_effect = lambda fn: fn

    path = Path(__file__).resolve().parents[1] / "music_bot.py"
    spec = importlib.util.spec_from_file_location("music_bot", path)
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, modules):
        spec.loader.exec_module(module)
    return module


class MusicTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.app = app = load_bot()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        app.QUEUE_DIR = Path(folder.name) / "queues"
        app.bot.loop = asyncio.get_running_loop()
        self.voice = voice = Mock()
        voice.is_playing.return_value = False
        voice.is_paused.return_value = False
        voice.is_connected.return_value = True
        voice.disconnect = AsyncMock()
        self.ctx = SimpleNamespace(
            guild=SimpleNamespace(id=1), voice_client=voice,
            send=AsyncMock(return_value=SimpleNamespace(id=42, edit=AsyncMock())),
            channel=SimpleNamespace(fetch_message=AsyncMock()),
        )
        self.queue = app.SONG_QUEUES[1]
        self.player = SimpleNamespace(title="Example", data={"duration": 240})
        app.YTDLSource.from_url = AsyncMock(return_value=self.player)
        app.SeekView = Mock()
        self.addAsyncCleanup(self.stop_progress)

    async def stop_progress(self):
        for track in self.app.CURRENT_TRACK.values():
            task = track.get("progress_task")
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    def test_playlist_detection(self):
        detect = self.app._is_youtube_playlist
        self.assertTrue(detect("https://music.youtube.com/playlist?list=abc"))
        self.assertFalse(detect("https://www.youtube.com/watch?v=abc"))

    async def test_server_queues_survive_restart_independently(self):
        self.queue.extend(["first", {"title": "second", "url": "example"}])
        self.app.SONG_QUEUES[2].append("other")
        await asyncio.gather(self.app.save_queue(1), self.app.save_queue(2))
        self.app.SONG_QUEUES.clear()
        self.app.restore_queues()
        self.assertEqual(list(self.app.SONG_QUEUES[1]), list(self.queue))
        await self.app.clear(self.ctx)
        self.assertFalse((self.app.QUEUE_DIR / "1.json").exists())
        self.assertEqual(list(self.app.SONG_QUEUES[2]), ["other"])

    async def test_invalid_positions_preserve_queue(self):
        self.queue.extend(["first", "second"])
        for command in (self.app.remove, self.app.shift):
            for index in (0, -1, 3):
                await command(self.ctx, index)
                self.assertEqual(list(self.queue), ["first", "second"])

    async def test_failed_track_advances_once(self):
        self.queue.extend(["bad", "good", "tail"])
        self.app.YTDLSource.from_url.side_effect = [ValueError("failed"), self.player]
        await self.app.play_next(self.ctx)
        self.voice.play.assert_called_once()
        self.assertEqual(self.app.CURRENT_TRACK[1]["query"], "good")
        self.assertEqual(list(self.queue), ["tail"])

    async def test_simultaneous_starts_preserve_second_song(self):
        self.queue.extend(["first", "second"])

        def started(player, *, after):
            self.voice.is_playing.return_value = True

        self.voice.play.side_effect = started
        await asyncio.gather(self.app.play_next(self.ctx), self.app.play_next(self.ctx))
        self.voice.play.assert_called_once()
        self.assertEqual(list(self.queue), ["second"])

    async def test_seek_replaces_progress_without_consuming_queue(self):
        self.queue.extend(["first", "next"])
        await self.app.play_next(self.ctx)
        previous = self.app.CURRENT_TRACK[1]["progress_task"]
        self.voice.is_playing.return_value = True
        self.voice.stop.side_effect = lambda: setattr(self.voice.is_playing, "return_value", False)
        self.app.YTDLSource.from_url_with_seek = AsyncMock(return_value=self.player)
        await self.app.SeekView.call_args.kwargs["do_seek"](45)
        self.assertTrue(previous.done())
        self.assertEqual(self.app.CURRENT_TRACK[1]["base_seek"], 45)
        self.assertEqual(list(self.queue), ["next"])

    async def test_late_callback_after_leave_is_ignored(self):
        self.queue.extend(["first", "next"])
        await self.app.play_next(self.ctx)
        callback = self.voice.play.call_args.kwargs["after"]
        await self.app.leave(self.ctx)
        self.ctx.voice_client = None
        connect = AsyncMock()
        self.ctx.author = SimpleNamespace(voice=SimpleNamespace(channel=SimpleNamespace(connect=connect)))
        await asyncio.to_thread(callback, None)
        connect.assert_not_awaited()
        self.ctx.send.assert_called_with("Left the voice channel.")
        self.assertEqual(list(self.queue), ["next"])

    async def test_ready_twice_keeps_one_refresh_task(self):
        app = self.app
        app.export_firefox_cookies_to_txt = Mock(return_value="mock")
        await app.on_ready()
        first = app.COOKIE_REFRESH_TASK
        try:
            await asyncio.sleep(0)
            await app.on_ready()
            await asyncio.sleep(0)
            self.assertIs(first, app.COOKIE_REFRESH_TASK)
            app.export_firefox_cookies_to_txt.assert_called_once()
        finally:
            tasks = {first, app.COOKIE_REFRESH_TASK, app.TITLE_RESOLVER_TASK}
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def test_voice_controls_require_same_channel(self):
        self.ctx.command = SimpleNamespace(name="skip")
        self.ctx.author = SimpleNamespace(voice=None)
        self.assertFalse(await self.app.check_voice_command(self.ctx))
        self.ctx.author.voice = SimpleNamespace(channel=self.voice.channel)
        self.assertTrue(await self.app.check_voice_command(self.ctx))

    async def test_spotify_import_preserves_page_order_and_starts_once(self):
        def page(name, more):
            track = {"name": name, "artists": [{"name": "Artist"}]}
            return {"items": [{"track": track}, {"track": None}], "next": more}

        self.app.sp.playlist_tracks.return_value = page("First", "next")
        self.app.sp.next.return_value = page("Second", None)
        self.ctx.author = SimpleNamespace(voice=SimpleNamespace(channel=self.voice.channel))
        await self.app.spotify(self.ctx, url="https://open.spotify.com/playlist/example")
        self.voice.play.assert_called_once()
        self.assertEqual(self.app.CURRENT_TRACK[1]["query"], "First by Artist audio")
        self.assertEqual(list(self.queue), ["Second by Artist audio"])

    def test_title_cache_evicts_oldest(self):
        self.app.MAX_CACHED_TITLES = 2
        for key in ("a", "b", "c"):
            self.app.cache_title(key, key)
        self.assertEqual(list(self.app.QUEUE_TITLE_CACHE), ["b", "c"])

    def test_upgrade_targets_project_and_dependencies(self):
        with patch.dict(self.app.os.environ, {"MUSIC_BOT_AUTO_UPDATE": "1"}), \
             patch.object(sys, "prefix", "test-venv"), \
             patch.object(self.app.subprocess, "run") as run:
            self.app.upgrade_dependencies()
        run.assert_called_once()
        args = run.call_args.args[0]
        self.assertEqual(args[:4], [sys.executable, "-m", "pip", "install"])
        self.assertIn("--upgrade", args)
        self.assertEqual(args[args.index("--upgrade-strategy") + 1], "eager")
        self.assertEqual(Path(args[-1]), Path(self.app.__file__).with_name("requirements.txt"))
        self.assertTrue(run.call_args.kwargs["check"])

    def test_failed_upgrade_allows_startup_attempt(self):
        with patch.dict(self.app.os.environ, {"MUSIC_BOT_AUTO_UPDATE": "1"}), \
             patch.object(sys, "prefix", "test-venv"), \
             patch.object(self.app.subprocess, "run") as run:
            for error in (OSError("missing pip"), self.app.subprocess.CalledProcessError(1, "pip")):
                run.side_effect = error
                self.app.upgrade_dependencies()
            self.assertEqual(run.call_count, 2)

    def test_upgrade_runs_with_regular_python(self):
        with patch.object(self.app.subprocess, "run") as run, \
             patch.dict(self.app.os.environ, {"MUSIC_BOT_AUTO_UPDATE": "1"}), \
             patch.object(sys, "prefix", sys.base_prefix):
            self.app.upgrade_dependencies()
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0][:4], [sys.executable, "-m", "pip", "install"])

    def test_upgrade_skips_frozen_and_disabled(self):
        with patch.object(self.app.subprocess, "run") as run, \
             patch.dict(self.app.os.environ, {"MUSIC_BOT_AUTO_UPDATE": "1"}):
            with patch.object(sys, "frozen", True, create=True):
                self.app.upgrade_dependencies()
            self.app.os.environ["MUSIC_BOT_AUTO_UPDATE"] = "0"
            self.app.upgrade_dependencies()
            run.assert_not_called()
