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
    discord.AudioSource = object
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
        self.assertEqual([item["url"] for item in self.queue], ["Second by Artist audio"])
        self.assertEqual(self.queue[0]["title"], "Second by Artist")

    def test_title_cache_evicts_oldest(self):
        self.app.MAX_CACHED_TITLES = 2
        for key in ("a", "b", "c"):
            self.app.cache_title(key, key)
        self.assertEqual(list(self.app.QUEUE_TITLE_CACHE), ["b", "c"])

    async def test_volume_survives_next_track_and_stays_local(self):
        self.queue.extend(["one", "two"])
        await self.app.play_next(self.ctx)
        await self.app.volume(self.ctx, 70)
        self.assertEqual(self.player.volume, 0.7)
        await self.app.volume(self.ctx, 101)
        self.assertEqual(self.app.SESSIONS[1].volume, 70)
        self.assertEqual(self.app.SESSIONS[2].volume, 50)
        self.player.volume = 0
        await asyncio.to_thread(self.voice.play.call_args.kwargs["after"], None)
        self.assertEqual(self.player.volume, 0.7)
        self.assertEqual(self.ctx.send.return_value.edit.call_args.kwargs["content"], None)

    async def test_history_keeps_requester_and_skips_seek_duplicates(self):
        self.queue.append({"url": "song", "title": "A", "requester": "Taylor"})
        await self.app.play_next(self.ctx)
        self.voice.is_playing.return_value = True
        self.voice.stop.side_effect = lambda: setattr(self.voice.is_playing, "return_value", False)
        self.app.YTDLSource.from_url_with_seek = AsyncMock(return_value=self.player)
        await self.app.CURRENT_TRACK[1]["seek"](77)
        history = self.app.SESSIONS[1].history
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["requester"], "Taylor")
        self.assertFalse(self.app.SESSIONS[2].history)
        self.assertEqual(self.app.CURRENT_TRACK[1]["base_seek"], 77)

    async def test_skip_escapes_repeat_one(self):
        self.queue.extend(["a", "b"])
        await self.app.play_next(self.ctx)
        self.app.SESSIONS[1].set_loop("one")
        self.voice.is_playing.return_value = True
        await self.app.skip(self.ctx)
        self.voice.is_playing.return_value = False
        await asyncio.to_thread(self.voice.play.call_args.kwargs["after"], None)
        self.assertEqual(self.app.CURRENT_TRACK[1]["query"], "b")
        self.assertEqual(self.app.SESSIONS[1].mode, "off")

    async def test_queue_repeat_rotates_completed_song(self):
        self.queue.extend(["a", "b"])
        await self.app.play_next(self.ctx)
        self.app.SESSIONS[1].set_loop("queue")
        await asyncio.to_thread(self.voice.play.call_args.kwargs["after"], None)
        self.assertEqual(self.app.CURRENT_TRACK[1]["query"], "b")
        self.assertEqual(self.queue[0]["url"], "a")

    async def test_replay_rechecks_membership(self):
        self.ctx.author = SimpleNamespace(voice=None)
        item = {"title": "song", "url": "url"}
        result = await self.app.replay_item(self.ctx, item, self.ctx.author)
        self.assertIn("Join", result)
        self.assertFalse(self.queue)

    async def test_paused_seek_remains_paused(self):
        self.queue.append("a")
        await self.app.play_next(self.ctx)
        self.voice.is_paused.return_value = True
        self.app.YTDLSource.from_url_with_seek = AsyncMock(return_value=self.player)
        await self.app.CURRENT_TRACK[1]["seek"](100)
        self.voice.pause.assert_called_once()
        self.assertIsNotNone(self.app.CURRENT_TRACK[1]["paused_at"])

    async def test_transition_updates_same_card_once_then_retires_it(self):
        self.queue.extend(["a", "b"])
        await self.app.play_next(self.ctx)
        message = self.ctx.send.return_value
        await asyncio.to_thread(self.voice.play.call_args.kwargs["after"], None)
        message.edit.assert_awaited_once()
        self.assertIsNotNone(message.edit.call_args.kwargs["view"])
        await asyncio.to_thread(self.voice.play.call_args.kwargs["after"], None)
        self.assertIsNone(message.edit.call_args.kwargs["view"])
        self.assertEqual(message.edit.await_count, 2)

    async def test_failed_section_seek_retires_panel_and_resets_repeat(self):
        self.queue.append("a")
        await self.app.play_next(self.ctx)
        self.voice.is_playing.return_value = True
        self.app.YTDLSource.from_url_with_seek = AsyncMock(return_value=None)
        self.app.SESSIONS[1].set_loop("0:10 0:20", 100)
        track = self.app.CURRENT_TRACK[1]
        await track["seek"](10)
        self.assertNotIn("view", track)
        self.assertNotIn("playback_id", track)
        self.assertEqual(self.app.SESSIONS[1].mode, "off")
        self.assertIsNone(self.ctx.send.return_value.edit.call_args.kwargs["view"])

    async def test_radio_keeps_mix_titles_without_extra_lookups(self):
        app = self.app
        app.AUTOPLAY_ENABLED[1] = True
        app.CURRENT_TRACK[1] = {"data": {"id": "abcdefghijk"}}
        app.radio_ytdl.extract_info.return_value = {"entries": [
            {"id": "7CUTnOq-jOw", "title": "Example Artist - Track One"},
            {"url": "https://youtu.be/A_M-v_qsIJI", "title": "Track Two"},
        ]}
        app.TITLE_RESOLVE_QUEUE = asyncio.Queue()
        await app.maybe_fill_radio(self.ctx)
        self.assertEqual([app.queue_title(x) for x in self.queue],
                         ["Example Artist - Track One", "Track Two"])
        self.assertTrue(app.TITLE_RESOLVE_QUEUE.empty())

    async def test_restored_radio_placeholder_is_repaired_and_saved(self):
        app = self.app
        vid = "7CUTnOq-jOw"
        item = {"title": f"YouTube Video ({vid})", "url": f"https://youtu.be/{vid}",
                "requester": "Radio", "duration": 210}
        self.queue.append(item)
        app.SONG_QUEUES[2].append(dict(item, title="Custom title"))
        app.export_firefox_cookies_to_txt = Mock(return_value="mock")
        app.resolve_title_for_url = AsyncMock(return_value="Resolved song")
        await app.on_ready()
        try:
            await asyncio.wait_for(app.TITLE_RESOLVE_QUEUE.join(), timeout=2)
            app.resolve_title_for_url.assert_awaited_once()
            self.assertEqual(app.queue_title(item), "Resolved song")
            self.assertEqual(app.SONG_QUEUES[2][0]["title"], "Custom title")
            app.SONG_QUEUES.clear()
            app.restore_queues()
            self.assertEqual(app.SONG_QUEUES[1][0], dict(item, title="Resolved song"))
        finally:
            tasks = [app.COOKIE_REFRESH_TASK, app.TITLE_RESOLVER_TASK]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def test_missing_radio_title_uses_fallback_and_cache(self):
        app = self.app
        vid = "7CUTnOq-jOw"
        app.AUTOPLAY_ENABLED[1] = True
        app.CURRENT_TRACK[1] = {"data": {"id": "abcdefghijk"}}
        app.radio_ytdl.extract_info.return_value = {"entries": [{"id": vid}]}
        app.TITLE_RESOLVE_QUEUE = asyncio.Queue()
        app.resolve_title_for_url = AsyncMock(return_value=None)
        await app.maybe_fill_radio(self.ctx)
        self.assertEqual(app.queue_title(self.queue[0]), "Loading title…")
        worker = asyncio.create_task(app._title_resolver_worker())
        try:
            await asyncio.wait_for(app.TITLE_RESOLVE_QUEUE.join(), timeout=2)
            self.assertEqual(app.queue_title(self.queue[0]), "YouTube track")
            app.cache_title(vid, "Found later")
            self.assertEqual(app.queue_title(self.queue[0]), "Found later")
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    def test_audio_options_consistent_on_seek_and_local_playback(self):
        app = self.app
        self.assertEqual(app.ytdl_format_options["format"], "bestaudio/best")
        with patch.dict(app.os.environ, MUSIC_BOT_NORMALIZE="1"):
            stream = app.playback_options(True)
            seek = app.playback_options(True, 45)
            local = app.playback_options(False, 45)
        self.assertEqual(seek["before_options"], "-ss 45 " + stream["before_options"])
        self.assertNotIn("nobuffer", seek["before_options"])
        self.assertNotIn("reconnect", local["before_options"])
        self.assertEqual(stream["options"], seek["options"])
        self.assertEqual(stream["options"], local["options"])
        self.assertIn("loudnorm", stream["options"])
        self.assertIn("alimiter", stream["options"])
        with patch.dict(app.os.environ, MUSIC_BOT_NORMALIZE="0"):
            self.assertNotIn("-af", app.playback_options(True)["options"])

    def test_full_buffer_stops_while_paused(self):
        app = self.app
        source = Mock()
        source.read.return_value = b"x" * 3840
        buffer = app.BufferedPCM(source)
        try:
            self.assertTrue(buffer.ready.wait(2))
            self.assertLessEqual(buffer.START_FRAMES, buffer.frames.qsize())
            self.assertLessEqual(buffer.frames.qsize(), 100)
        finally:
            buffer.cleanup()
        buffer.cleanup()
        source.cleanup.assert_called_once()
        self.assertFalse(buffer.worker.is_alive())

    def test_stall_sends_silence_without_consuming_music_or_skipping_frames(self):
        app = self.app
        gate = app.threading.Event()
        first, last = b"x" * 3840, b"y" * 3840

        def stream():
            yield from [first] * 50
            gate.wait(3)
            yield last
            yield b""

        source = SimpleNamespace(read=stream().__next__, cleanup=gate.set)
        buf = app.BufferedPCM(source)
        track = dict(source=SimpleNamespace(played_seconds=0), duration=90, base_seek=20)
        try:
            self.assertTrue(buf.ready.wait(2))
            self.assertEqual([buf.read() for _ in range(50)], [first] * 50)
            for _ in range(800):
                self.assertEqual(buf.read(), bytes(3840))
            track["source"].played_seconds = buf.played_frames / 50
            self.assertEqual(app.position(track), 21)
            gate.set()
            buf.worker.join(timeout=2)
            self.assertEqual(buf.read(), last)
            self.assertEqual(buf.read(), b"")
            self.assertEqual(buf.played_frames, 51)
            self.assertEqual(buf.silent_frames, 800)
        finally:
            buf.cleanup()

    def test_sustained_stall_times_out_by_elapsed_time(self):
        app = self.app
        gate = app.threading.Event()
        source = SimpleNamespace(read=lambda: gate.wait(3) and b"", cleanup=gate.set)
        buf = app.BufferedPCM(source)
        try:
            with patch.object(app, "time") as clock:
                clock.monotonic.side_effect = [100, 114.99, 115]
                self.assertEqual(buf.read(), buf.SILENCE)
                self.assertEqual(buf.read(), buf.SILENCE)
                with self.assertRaises(TimeoutError):
                    buf.read()
        finally:
            buf.cleanup()

    async def test_startup_failure_cleans_up_decoder(self):
        app = self.app
        source = app.discord.FFmpegPCMAudio.return_value
        source.read.side_effect = OSError("decoder failed")
        with self.assertRaisesRegex(OSError, "decoder failed"):
            await app.YTDLSource.from_direct_url("test", data={}, seek=10)
        source.cleanup.assert_called_once()

    def test_short_track_drains_before_decoder_error(self):
        app = self.app
        source = Mock()
        source.read.side_effect = [b"a" * 3840, OSError("read failed")]
        buf = app.BufferedPCM(source)
        try:
            self.assertTrue(buf.ready.wait(2))
            self.assertEqual(buf.read(), b"a" * 3840)
            with self.assertRaisesRegex(OSError, "read failed"):
                buf.read()
        finally:
            buf.cleanup()
