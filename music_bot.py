import asyncio
import json
import os
import random
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
from collections import defaultdict, deque
from pathlib import Path
from queue import Empty, Full, Queue
from typing import Dict, Optional
from urllib.parse import parse_qs, urlparse

# Only upgrade these distributions. In particular, keep the installed davey version.
STARTUP_PACKAGES = ("discord.py", "yt-dlp", "spotipy", "ffmpeg", "aiohttp")


def update_startup_packages():
    if getattr(sys, "frozen", False) or os.environ.get("MUSIC_BOT_AUTO_UPDATE") == "0":
        return

    pip = [sys.executable, "-m", "pip", "--disable-pip-version-check",
           "--no-input", "--retries", "1", "--timeout", "5"]
    for args in (
        ["install", "--upgrade", "--no-deps", "pip"],
        ["list", "--outdated"],
        # The ffmpeg Python distribution is separate from the system executable.
        ["install", "--upgrade", "--no-deps", *STARTUP_PACKAGES],
    ):
        print("[updates]", " ".join(args), flush=True)
        try:
            subprocess.run(pip + args, check=True)
        except (OSError, subprocess.CalledProcessError) as exc:
            print(f"[updates] Step failed, continuing: {exc}", flush=True)


if __name__ == "__main__":
    update_startup_packages()


from player_state import Session, pause_clock, position, seconds, stamp, title_of

import aiohttp
import discord
import spotipy
import yt_dlp as youtube_dl
from discord import Embed
from discord.ext import commands
from discord.ui import Button, View
from spotipy.oauth2 import SpotifyClientCredentials

from credentials import DISCORD_BOT_TOKEN, SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET

try:
    import browser_cookie3
except ImportError:
    browser_cookie3 = None

COOKIES_TXT_PATH = Path(__file__).with_name("cookies.txt")

def export_firefox_cookies_to_txt(outfile: Path = COOKIES_TXT_PATH):
    """
    Export YouTube/Google cookies from the local Firefox profile to a Netscape cookies.txt file.
    Run this on the EC2 box where Firefox is logged in.
    """
    if browser_cookie3 is None:
        raise RuntimeError("browser-cookie3 is not installed")

    # Load all Firefox cookies (default profile). If you have multiple profiles, you can pass a path.
    cj = browser_cookie3.firefox()  # uses ~/snap/firefox/... or ~/.mozilla/firefox/... automatically

    allow = (".youtube.com", "youtube.com", ".google.com", "google.com")
    lines = ["# Netscape HTTP Cookie File\n"]
    now = int(time.time())

    for c in cj:
        if not any(domain in c.domain for domain in allow):
            continue
        domain = c.domain
        include_sub = "TRUE" if domain.startswith(".") else "FALSE"
        path = c.path or "/"
        secure = "TRUE" if getattr(c, "secure", False) else "FALSE"
        expires = int(getattr(c, "expires", 0) or (now + 90*86400))  # 90-day default if missing
        name = c.name
        value = c.value
        # Netscape format: domain \t include_subdomains \t path \t secure \t expires \t name \t value
        lines.append(f"{domain}\t{include_sub}\t{path}\t{secure}\t{expires}\t{name}\t{value}\n")

    outfile.write_text("".join(lines), encoding="utf-8")
    return str(outfile)

async def periodically_refresh_cookies(interval_seconds: int = 6*3600):
    """Refresh cookies.txt every few hours."""
    while True:
        try:
            path = export_firefox_cookies_to_txt()
            print(f"[cookies] refreshed -> {path}")
        except Exception as e:
            print(f"[cookies] refresh failed: {e}")
        await asyncio.sleep(interval_seconds)


HTTP_SESSION: Optional[aiohttp.ClientSession] = None



async def resolve_title_for_url(url: str) -> str | None:
    """Fast title resolver: YouTube oEmbed first, yt-dlp as fallback; seeds cache + returns title."""
    vid = extract_video_id(url)
    if vid and vid in QUEUE_TITLE_CACHE:
        return QUEUE_TITLE_CACHE[vid]

    # 1) oEmbed (very fast, no cookies)
    try:
        if HTTP_SESSION is not None:
            async with HTTP_SESSION.get(
                "https://www.youtube.com/oembed",
                params={"url": url, "format": "json"},
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    title = (data or {}).get("title")
                    if title:
                        if vid:
                            cache_title(vid, title)
                        return title
    except Exception:
        pass

    # 2) yt-dlp (flat, no download)
    loop = asyncio.get_running_loop()
    def _extract():
        try:
            info = TITLE_YTDL.extract_info(url, download=False) or {}
            return info.get("title")
        except Exception:
            return None
    title = await loop.run_in_executor(None, _extract)
    if title and vid:
        cache_title(vid, title)
    return title


# ---------- Fast title cache & resolver ----------
QUEUE_TITLE_CACHE: Dict[str, str] = {}   # video_id -> title
_TITLE_RESOLVE_INFLIGHT = set()          # video_ids being resolved
COOKIE_REFRESH_TASK: Optional[asyncio.Task] = None
TITLE_RESOLVER_TASK = None               # background task handle
TITLE_RESOLVE_QUEUE: asyncio.Queue       # created in on_ready()

_YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")

MAX_CACHED_TITLES = 2000


def cache_title(video_id, title):
    if video_id not in QUEUE_TITLE_CACHE and len(QUEUE_TITLE_CACHE) >= MAX_CACHED_TITLES:
        del QUEUE_TITLE_CACHE[next(iter(QUEUE_TITLE_CACHE))]
    QUEUE_TITLE_CACHE[video_id] = title


def extract_video_id(url_or_id: str) -> Optional[str]:
    s = str(url_or_id).strip()
    if _YT_ID_RE.match(s):
        return s
    try:
        u = urlparse(s)
        if "youtu.be" in u.netloc:
            vid = u.path.lstrip("/")
            return vid if _YT_ID_RE.match(vid) else None
        if "youtube.com" in u.netloc or "music.youtube.com" in u.netloc:
            q = parse_qs(u.query)
            if "v" in q and q["v"]:
                vid = q["v"][0]
                return vid if _YT_ID_RE.match(vid) else None
    except Exception:
        pass
    return None

# super light yt_dlp for titles only (flat, no download)
TITLE_YTDL = youtube_dl.YoutubeDL({
    "quiet": True,
    "no_warnings": True,
    "extract_flat": True,
    "skip_download": True,
    "source_address": "0.0.0.0",
    "default_search": "auto",
    "cookiefile": "cookies.txt",  # remove if not used
})

def missing_video_title(item):
    """Recognize unresolved links, including placeholders in saved queues."""
    url = item.get("url") if isinstance(item, dict) else item
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        return None
    title = item.get("title") if isinstance(item, dict) else None
    if title and title != url and not title.startswith("YouTube Video (") and not _YT_ID_RE.match(title):
        return None
    vid = extract_video_id(url)
    if vid and (not title or title in (url, vid, f"YouTube Video ({vid})")):
        return vid
    return None


def queue_title(item):
    vid = missing_video_title(item)
    if not vid:
        return title_of(item)
    fallback = "Loading title…" if vid in _TITLE_RESOLVE_INFLIGHT else "YouTube track"
    return QUEUE_TITLE_CACHE.get(vid) or fallback


async def _title_resolver_worker():
    while True:
        vid = await TITLE_RESOLVE_QUEUE.get()
        try:
            title = await resolve_title_for_url(f"https://www.youtube.com/watch?v={vid}")
            if not title:
                continue
            # Resolve by ID against the live queue, even after a shuffle or skip.
            for gid, queue in list(SONG_QUEUES.items()):
                changed = False
                for item in queue:
                    if isinstance(item, dict) and missing_video_title(item) == vid:
                        item["title"] = title
                        changed = True
                if changed:
                    await save_queue(gid)
        except Exception as exc:
            print(f"Could not resolve title for {vid}: {exc}")
        finally:
            _TITLE_RESOLVE_INFLIGHT.discard(vid)
            TITLE_RESOLVE_QUEUE.task_done()


def schedule_title_prefetch(candidate: str):
    """If candidate looks like a YT link/id and not cached, queue it for bg resolution."""
    vid = extract_video_id(candidate)
    if not vid or vid in QUEUE_TITLE_CACHE or vid in _TITLE_RESOLVE_INFLIGHT:
        return
    _TITLE_RESOLVE_INFLIGHT.add(vid)
    TITLE_RESOLVE_QUEUE.put_nowait(vid)

# ---------- Helpers ----------
def _youtube_expire_ts(url: str):
    try:
        q = parse_qs(urlparse(url).query)
        exp = q.get('expire', [None])[0]
        return int(exp) if exp else None
    except Exception:
        return None

# ---------- Discord Intents ----------
intents = discord.Intents.default()
intents.guilds = True
intents.voice_states = True
intents.messages = True
intents.guild_messages = True
intents.presences = True
intents.typing = True
intents.message_content = True

# ---------- Autoplay / Radio state per guild ----------
AUTOPLAY_ENABLED = defaultdict(lambda: False)   # guild_id -> bool
AUTOPLAY_LIMIT   = defaultdict(lambda: 10)      # how many to enqueue when empty
RECENT_TRACK_IDS = defaultdict(lambda: deque(maxlen=50))  # de-dupe recent

# yt-dlp instance tuned for fast, flat playlist fetches
RADIO_YTDL_OPTS = {
    "quiet": True,
    "no_warnings": True,
    "extract_flat": True,
    "skip_download": True,
    "source_address": "0.0.0.0",
    "playlistend": 25,           # upper bound; we'll cap to AUTOPLAY_LIMIT
    "default_search": "auto",
    "cookiefile": "cookies.txt", # remove if you don't use cookies
}
radio_ytdl = youtube_dl.YoutubeDL(RADIO_YTDL_OPTS)

# ---------- Bot ----------
bot = commands.Bot(command_prefix='!', intents=intents)
bot.remove_command('help')

# ---------- Spotify ----------
sp = spotipy.Spotify(auth_manager=SpotifyClientCredentials(
    client_id=SPOTIFY_CLIENT_ID,
    client_secret=SPOTIFY_CLIENT_SECRET
))

# ---------- Seek/Playback State ----------
CURRENT_TRACK: Dict[int, dict] = {}       # per-guild "now playing"

# ---------- Queue ----------
SONG_QUEUES = defaultdict(deque)  # guild_id -> pending tracks
PLAYBACK_LOCKS = defaultdict(asyncio.Lock)
QUEUE_DIR = Path.home() / ".discordbot-music" / "queues"
QUEUE_SAVE_LOCKS = defaultdict(asyncio.Lock)


def restore_queues():
    for path in QUEUE_DIR.glob("*.json"):
        try:
            guild_id = int(path.stem)
            items = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(items, list) or not all(
                isinstance(item, str) or
                (isinstance(item, dict) and isinstance(item.get("url"), str))
                for item in items
            ):
                raise ValueError("Invalid queue")
            SONG_QUEUES[guild_id] = deque(items)
        except (OSError, ValueError) as exc:
            print(f"Could not restore {path.name}: {exc}")


def _write_queue(guild_id, items):
    path = QUEUE_DIR / f"{guild_id}.json"
    if not items:
        path.unlink(missing_ok=True)
        return
    QUEUE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    output = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=QUEUE_DIR, delete=False
    )
    tmp = Path(output.name)
    try:
        with output:
            json.dump(items, output)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


async def save_queue(guild_id):
    async with QUEUE_SAVE_LOCKS[guild_id]:
        try:
            await asyncio.to_thread(_write_queue, guild_id, list(SONG_QUEUES[guild_id]))
        except OSError as exc:
            print(f"Could not save queue for {guild_id}: {exc}")

# ---------- yt-dlp options ----------
ytdl_format_options = {
    'format': 'bestaudio/best',
    'noplaylist': True,
    'quiet': True,
    'no_warnings': True,
    'default_search': 'auto',
    'source_address': '0.0.0.0',
    'cookiefile': str(COOKIES_TXT_PATH),   # <-- auto-regenerated by the task above
    # remove any 'http_headers': {'Cookie': ...}
}

# Playlist extraction options
playlist_ytdl_opts = {
    "quiet": True,
    "no_warnings": True,
    "extract_flat": True,
    "skip_download": True,
    "cookiefile": "cookies.txt",   # optional; remove if you don't use cookies
    "source_address": "0.0.0.0",
    "playlistend": 100,
    "default_search": "auto",
}
# ---------- FFmpeg and Discord PCM pacing ----------
def playback_options(remote, seek=None, user_agent=None):
    before = "-nostdin"
    if remote:
        before += " -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
        if user_agent and not any(c in user_agent for c in ("\r", "\n", "\0")):
            before += " -user_agent " + shlex.quote(user_agent)
    if seek is not None:
        before = f"-ss {int(seek)} {before}"
    options = "-vn -sn -dn"
    if os.getenv("MUSIC_BOT_NORMALIZE", "1") != "0":
        # Single-pass loudness matching with true-peak limiting. Keep headroom
        # after resampling as well, without the limiter's automatic makeup gain.
        options += (" -af loudnorm=I=-16:LRA=11:TP=-2,aresample=48000,"
                    "alimiter=limit=0.891251:level=0")
    return {"before_options": before, "options": options}


class BufferedPCM(discord.AudioSource):
    """Keep blocking FFmpeg reads off Discord's 20 ms packet clock."""
    SILENCE = bytes(3840)  # 48 kHz, stereo, signed 16-bit PCM
    START_FRAMES = 50
    MAX_FRAMES = 100
    TIMEOUT = 15

    def __init__(self, source):
        self.source = source
        self.frames = Queue(maxsize=self.MAX_FRAMES)
        self.ready = threading.Event()
        self.closed = threading.Event()
        self.error = None
        self.stalled_since = None
        self.silent_frames = 0
        self.played_frames = 0
        self.has_audio = False
        self.worker = threading.Thread(target=self._fill, name="music-pcm", daemon=True)
        self.worker.start()

    def _put(self, frame):
        while not self.closed.is_set():
            try:
                self.frames.put(frame, timeout=0.05)
                if self.frames.qsize() >= self.START_FRAMES:
                    self.ready.set()
                return
            except Full:
                continue

    def _fill(self):
        try:
            while not self.closed.is_set():
                frame = self.source.read()
                if not frame:
                    self.error = getattr(self.source, "_current_error", None)
                    break
                self.has_audio = True
                self._put(frame)
        except Exception as exc:
            self.error = exc
        finally:
            self._put(b"")  # Explicit EOF, distinct from a temporary underrun.
            self.ready.set()

    def read(self):
        if self.closed.is_set():
            return b""
        try:
            frame = self.frames.get_nowait()
        except Empty:
            now = time.monotonic()
            if self.stalled_since is None:
                self.stalled_since = now
            elif now - self.stalled_since >= self.TIMEOUT:
                raise TimeoutError("Audio stream stalled for 15 seconds")
            self.silent_frames += 1
            return self.SILENCE
        self.stalled_since = None
        if frame:
            self.played_frames += 1
        elif self.error:
            raise self.error
        return frame

    def cleanup(self):
        if self.closed.is_set():
            return
        self.closed.set()
        try:
            self.source.cleanup()
        finally:
            if self.worker is not threading.current_thread():
                self.worker.join(timeout=1)


class StreamStartupError(RuntimeError):
    """No audio could be opened. Do not consume more queue entries."""


# ---------- YTDLSource ----------
class YTDLSource(discord.PCMVolumeTransformer):
    ytdl_format_options = ytdl_format_options.copy()
    ytdl = youtube_dl.YoutubeDL(ytdl_format_options)

    @classmethod
    def _download(cls, url):
        folder = tempfile.TemporaryDirectory(prefix="discord-music-")
        try:
            opts = dict(cls.ytdl_format_options)
            opts["outtmpl"] = str(Path(folder.name) / "%(id)s.%(ext)s")
            with youtube_dl.YoutubeDL(opts) as downloader:
                data = downloader.extract_info(url, download=True)
                if "entries" in data:
                    data = data["entries"][0]
                return data, downloader.prepare_filename(data), folder
        except Exception:
            folder.cleanup()
            raise

    def cleanup(self):
        try:
            super().cleanup()
        finally:
            folder = getattr(self, "_download_folder", None)
            if folder is not None:
                folder.cleanup()
                self._download_folder = None

    @classmethod
    def _checked_stream(cls, page):
        # Use a fresh extractor and check candidate URLs before returning one.
        opts = dict(cls.ytdl_format_options, check_formats="selected",
                    format="bestaudio[ext=m4a]/bestaudio/best", retries=1)
        with youtube_dl.YoutubeDL(opts) as extractor:
            data = extractor.extract_info(page, download=False)
            return data["entries"][0] if "entries" in data else data

    @classmethod
    async def _open_stream(cls, direct_url, data, seek, page):
        try:
            return await cls._open(direct_url, data, True, seek)
        except Exception as first:
            print(f"[audio] Stream failed ({type(first).__name__}). Retrying with a checked format.")
        try:
            fresh = await asyncio.to_thread(cls._checked_stream, page)
            return await cls._open(fresh["url"], fresh, True, seek)
        except Exception as retry:
            # Avoid posting media URLs or extractor diagnostics to Discord.
            raise StreamStartupError(f"Stream retry failed ({type(retry).__name__})") from retry

    @classmethod
    async def from_url_with_seek(cls, url, *, loop=None, stream=True, seek: Optional[int] = None):
        loop = loop or asyncio.get_running_loop()
        if stream:
            try:
                data = await loop.run_in_executor(
                    None, lambda: cls.ytdl.extract_info(url, download=False)
                )
            except Exception:
                return await cls.from_url_with_seek(url, loop=loop, stream=False, seek=seek)
            if "entries" in data:
                data = data["entries"][0]
            return await cls._open_stream(data["url"], data, seek, data.get("webpage_url") or url)

        data, filename, folder = await loop.run_in_executor(None, cls._download, url)
        try:
            player = await cls._open(filename, data, False, seek)
        except BaseException as exc:
            folder.cleanup()
            if isinstance(exc, Exception):
                raise StreamStartupError("Downloaded audio could not be opened") from exc
            raise
        player._download_folder = folder
        return player

    @classmethod
    async def _open(cls, filename, data, remote, seek):
        agent = (data.get("http_headers") or {}).get("User-Agent")
        raw = discord.FFmpegPCMAudio(filename, **playback_options(remote, seek, agent))
        buffer = BufferedPCM(raw)
        try:
            if not await asyncio.to_thread(buffer.ready.wait, buffer.TIMEOUT):
                raise TimeoutError("Timed out buffering audio")
            if not buffer.has_audio:
                raise buffer.error or RuntimeError("FFmpeg returned no audio")
            return cls(buffer, data=data)
        except BaseException:
            await asyncio.to_thread(buffer.cleanup)
            raise

    @classmethod
    async def from_direct_url(cls, direct_url: str, *, data: dict, seek: Optional[int] = None):
        """Refresh a stale media link from its original page, preserving the seek."""
        if data.get("webpage_url"):
            return await cls._open_stream(direct_url, data, seek, data["webpage_url"])
        return await cls._open(direct_url, data, True, seek)

    @property
    def played_seconds(self):
        return self.original.played_frames / 50

    def __init__(self, source, *, data, volume=0.5):
        super().__init__(source, volume)
        self.data = data
        self.title = data.get('title')
        self.url = ""

    @classmethod
    async def from_url(cls, url, *, loop=None, stream=True):
        return await cls.from_url_with_seek(url, loop=loop, stream=stream)

# ---------- Seek Controls View ----------
def in_bot_channel(voice, member):
    state = getattr(member, "voice", None)
    return bool(voice and state and state.channel and state.channel == voice.channel)


@bot.check
async def check_voice_command(ctx):
    controls = {
        "play", "start", "leave", "skip", "skip_command", "autoplay",
        "remove", "shift", "shuffle", "clear", "spotify", "ytplaylist",
        "volume", "loop", "previous", "replay", "pause", "resume", "history",
    }
    if not ctx.command or ctx.command.name not in controls:
        return True
    if not ctx.guild:
        return False
    if not ctx.voice_client or in_bot_channel(ctx.voice_client, ctx.author):
        return True
    await ctx.send("Join my voice channel to use this command.")
    return False


SESSIONS = defaultdict(Session)
PANEL_LOCKS = defaultdict(asyncio.Lock)


def requester(user):
    return str(getattr(user, "display_name", "Listener"))[:48]


def clean(value, size=80):
    return discord.utils.escape_markdown(" ".join(str(value).split())[:size])


def active(voice):
    return voice and (voice.is_playing() or voice.is_paused())


def make_card(gid, track):
    state = SESSIONS[gid]
    queue = SONG_QUEUES[gid]
    data = track["data"]
    title = track["item"]["title"]
    artist = data.get("artist") or data.get("uploader") or data.get("channel")
    if data.get("track") and data.get("artist"):
        title = data["track"]
    elif match := re.match(r"(.+?)\s+[-–—]\s+(.+)", title):
        artist, title = match.groups()
    paused = track.get("paused_at") is not None
    elapsed, duration = position(track), track["duration"]
    if duration:
        n = min(15, int(elapsed * 16 / duration))
        bar = "━" * n + "●" + "─" * (15 - n)
        progress = f"`{stamp(elapsed)}`  {bar}  `{stamp(duration)}`"
    else:
        progress = f"`{stamp(elapsed)}`  ·  Live / unknown duration"
    card = Embed(title=clean(title, 120), url=data.get("webpage_url") or None,
                 description=f"{clean(artist or 'Unknown artist')}\n\n{progress}",
                 color=0xF1B857 if paused else 0x32D5BB)
    status = "PAUSED" if paused else "NOW PLAYING"
    card.set_author(name=f"TAHITI TUNES   /   {status}")
    if data.get("thumbnail"):
        card.set_thumbnail(url=data["thumbnail"])
    card.add_field(name="Volume", value=f"{state.volume}%")
    card.add_field(name="Repeat", value=state.label)
    card.add_field(name="Radio", value="On" if AUTOPLAY_ENABLED[gid] else "Off")
    if state.mode in ("one", "count", "section"):
        next_title = "Repeating this track" if not state.section else "Repeating section"
    elif queue:
        next_title = queue_title(queue[0])
    elif state.mode == "queue":
        next_title = "Back to this track"
    else:
        next_title = "YouTube Mix" if AUTOPLAY_ENABLED[gid] else "Queue empty"
    count = len(queue)
    summary = f"Up next   ·   {count} queued"
    if queue and all(isinstance(it, dict) and it.get("duration") for it in queue):
        summary += "   ·   " + stamp(sum(it["duration"] for it in queue))
    card.add_field(name=summary, value=clean(next_title, 96), inline=False)
    card.set_footer(text="Requested by " + track["item"]["requester"])
    return card


async def refresh_panel(gid, track):
    async with PANEL_LOCKS[gid]:
        if CURRENT_TRACK.get(gid) is not track or not track.get("view"):
            return
        view = track["view"]
        view.sync()
        try:
            await track["controls_message"].edit(embed=make_card(gid, track), view=view)
        except discord.NotFound:
            view.stop()
            track.pop("view", None)
        except discord.HTTPException:
            pass


def pause_player(voice, track, paused):
    if not active(voice) or not track or not track.get("playback_id"):
        return "Nothing is playing."
    if paused and voice.is_playing():
        voice.pause()
    elif not paused and voice.is_paused():
        voice.resume()
    pause_clock(track, paused)
    return "Paused." if paused else "Resumed."


def set_volume(gid, value):
    value = max(0, min(100, value))
    SESSIONS[gid].volume = value
    source = CURRENT_TRACK.get(gid, {}).get("source")
    if source is not None:
        source.volume = value / 100


def skip_current(ctx):
    if active(ctx.voice_client) and CURRENT_TRACK.get(ctx.guild.id, {}).get("playback_id"):
        CURRENT_TRACK[ctx.guild.id]["skipped"] = True
        ctx.voice_client.stop()
        return True
    return False


async def replay_item(ctx, item, user):
    gid = ctx.guild.id
    if not getattr(user, "voice", None) or not user.voice.channel:
        return "Join a voice channel first."
    if ctx.voice_client and not in_bot_channel(ctx.voice_client, user):
        return "Join my voice channel first."
    if not ctx.voice_client:
        await user.voice.channel.connect(reconnect=True)
    SONG_QUEUES[gid].appendleft(dict(item, requester=requester(user)))
    if not skip_current(ctx):
        await play_next(ctx)
    await save_queue(gid)
    return "Replaying " + clean(title_of(item))


def history_view(ctx, limit):
    items = list(SESSIONS[ctx.guild.id].history)[:limit]
    if not items:
        return "No tracks have played this session.", None
    view = View(timeout=90)
    options = [
        discord.SelectOption(label=title_of(item)[:95], value=str(i),
                             description=f"{stamp(item['duration'])} · {item['requester']}"[:100])
        for i, item in enumerate(items)
    ]
    select = discord.ui.Select(placeholder="Replay a recent track", options=options)

    async def choose(interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        result = await replay_item(ctx, items[int(interaction.data["values"][0])], interaction.user)
        await interaction.followup.send(result, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    select.callback = choose
    view.add_item(select)
    lines = [f"{i}. {clean(title_of(item), 48)}" for i, item in enumerate(items, 1)]
    return ("**Recently played**\n" + "\n".join(lines))[:1950], view


class SeekView(View):
    def __init__(self, ctx, *, duration_secs, get_elapsed, do_seek):
        super().__init__(timeout=None)
        self.ctx = ctx
        self.gid = ctx.guild.id
        self.duration = duration_secs
        self.get_elapsed = get_elapsed
        self.do_seek = do_seek
        self.expanded = False
        self.sync()

    async def interaction_check(self, interaction):
        track = CURRENT_TRACK.get(self.gid, {})
        if self.is_finished() or track.get("view") is not self or not track.get("playback_id"):
            await interaction.response.send_message("This player has changed.", ephemeral=True)
            return False
        if not in_bot_channel(self.ctx.voice_client, interaction.user):
            await interaction.response.send_message("Join my voice channel first.", ephemeral=True)
            return False
        return True

    def sync(self):
        track = CURRENT_TRACK[self.gid]
        state = SESSIONS[self.gid]
        paused = track.get("paused_at") is not None
        radio = AUTOPLAY_ENABLED[self.gid]
        style = discord.ButtonStyle
        if self.children:
            self.pause_button.label = "Resume" if paused else "Pause"
            self.repeat_button.style = style.primary if state.mode != "off" else style.secondary
            self.radio_button.style = style.success if radio else style.secondary
            self.down.disabled = state.volume == 0
            self.up.disabled = state.volume == 100
            return

        def add(label, action, row, color=style.secondary, disabled=False):
            button = Button(label=label, row=row, style=color, disabled=disabled)

            async def click(interaction):
                await self.act(interaction, action)

            button.callback = click
            self.add_item(button)
            return button

        add("Previous", "previous", 0, disabled=len(state.history) < 2)
        self.pause_button = add("Resume" if paused else "Pause", "pause", 0, style.primary)
        add("Skip", "skip", 0)
        add("Seek" if not self.expanded else "Close", "seek", 0, disabled=not self.duration)
        self.down = add("Vol −", "down", 1, disabled=state.volume == 0)
        self.up = add("Vol +", "up", 1, disabled=state.volume == 100)
        self.repeat_button = add("Loop", "loop", 1, style.primary if state.mode != "off" else style.secondary)
        self.radio_button = add("Radio", "radio", 1, style.success if radio else style.secondary)
        add("Shuffle", "shuffle", 2)
        add("Queue", "queue", 2)
        add("History", "history", 2)
        if self.expanded:
            for step in (-10, -5, 5, 10):
                add(f"{step:+}s", step, 3)
            add("Time", "time", 3, style.primary)
            select = discord.ui.Select(row=4, placeholder="Jump to a percentage", options=[
                discord.SelectOption(label=f"{i}% · {stamp(self.duration * i // 100)}", value=str(i))
                for i in range(0, 101, 10)
            ])

            async def jump(interaction):
                await interaction.response.defer()
                await self.do_seek(self.duration * int(interaction.data["values"][0]) // 100)

            select.callback = jump
            self.add_item(select)

    async def act(self, interaction, action):
        gid = self.gid
        state, track = SESSIONS[gid], CURRENT_TRACK[gid]
        if action == "time":
            parent = self

            class Jump(discord.ui.Modal, title="Jump to time"):
                target = discord.ui.TextInput(label="Seconds, mm:ss or hh:mm:ss", max_length=10)

                async def on_submit(self, modal_interaction):
                    if not await parent.interaction_check(modal_interaction):
                        return
                    try:
                        target = seconds(self.target.value)
                    except ValueError as exc:
                        await modal_interaction.response.send_message(str(exc), ephemeral=True)
                        return
                    await modal_interaction.response.defer()
                    await parent.do_seek(target)

            await interaction.response.send_modal(Jump())
            return
        if action == "history":
            text, view = history_view(self.ctx, 10)
            if view is None:
                await interaction.response.send_message(text, ephemeral=True)
            else:
                await interaction.response.send_message(text, ephemeral=True, view=view,
                                                        allowed_mentions=discord.AllowedMentions.none())
            return
        if action == "queue":
            items = list(SONG_QUEUES[gid])[:10]
            text = "\n".join(f"{i}. {clean(queue_title(it), 65)}" for i, it in enumerate(items, 1))
            await interaction.response.send_message(text or "Queue empty.", ephemeral=True,
                                                    allowed_mentions=discord.AllowedMentions.none())
            return

        await interaction.response.defer()
        if self.is_finished() or CURRENT_TRACK.get(gid) is not track or not track.get("playback_id"):
            return
        if isinstance(action, int):
            await self.do_seek(self.get_elapsed() + action)
            return
        if action == "previous":
            if len(state.history) > 1:
                await replay_item(self.ctx, state.history[1], interaction.user)
            return
        if action == "skip":
            skip_current(self.ctx)
            return
        if action == "pause":
            pause_player(self.ctx.voice_client, track, self.ctx.voice_client.is_playing())
        elif action in ("down", "up"):
            set_volume(gid, state.volume + (10 if action == "up" else -10))
        elif action == "loop":
            state.set_loop({"off": "one", "one": "queue"}.get(state.mode, "off"))
        elif action == "radio":
            AUTOPLAY_ENABLED[gid] = not AUTOPLAY_ENABLED[gid]
            if AUTOPLAY_ENABLED[gid] and not SONG_QUEUES[gid]:
                await maybe_fill_radio(self.ctx)
        elif action == "shuffle":
            random.shuffle(SONG_QUEUES[gid])
            await save_queue(gid)
        elif action == "seek":
            self.expanded = not self.expanded
            self.clear_items()
        await refresh_panel(gid, track)


# ---------- Bot Events ----------
@bot.event
async def on_ready():
    global TITLE_RESOLVE_QUEUE, TITLE_RESOLVER_TASK, HTTP_SESSION, COOKIE_REFRESH_TASK

    if TITLE_RESOLVER_TASK is None:  # if you named it TITLE_RESOLVER_TASK, keep that exact name
        TITLE_RESOLVE_QUEUE = asyncio.Queue()
        TITLE_RESOLVER_TASK = asyncio.create_task(_title_resolver_worker())
        for queue in SONG_QUEUES.values():
            for item in queue:
                if vid := missing_video_title(item):
                    schedule_title_prefetch(vid)

    if HTTP_SESSION is None:
        HTTP_SESSION = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=6))

    print(f'Logged in as {bot.user.name} (ID: {bot.user.id})')
    print('Connected to the following servers:')
    for guild in bot.guilds:
        print(f'- {guild.name} (ID: {guild.id})')
        voice_channel = None
        if guild.voice_client:
            voice_channel = guild.voice_client.channel
        print(f'  Voice Channel: {voice_channel.name if voice_channel else "None"}')
    print('------')

    # The refresh loop runs immediately and survives Discord reconnects.
    if COOKIE_REFRESH_TASK is None or COOKIE_REFRESH_TASK.done():
        COOKIE_REFRESH_TASK = asyncio.create_task(periodically_refresh_cookies())


# ---------- Basic Commands ----------
@bot.command()
async def join(ctx):
    """Joins Voice Channel."""
    if ctx.author.voice is None:
        await ctx.send("You are not connected to a voice channel.")
        return
    channel = ctx.author.voice.channel
    try:
        await channel.connect()
        await ctx.send(f"Connected to {channel.name}")
    except discord.ClientException as e:
        await ctx.send(f"An error occurred: {e}")

async def retire_controls(track, *, reuse=False):
    task = track.pop("progress_task", None)
    if task and task is not asyncio.current_task():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    view = track.pop("view", None)
    if view is not None:
        view.stop()
    if reuse:
        return
    message = track.pop("controls_message", None)
    if message is not None:
        try:
            ended = Embed(title=title_of(track["item"])[:200], color=0x697585,
                          description="Playback ended · Use !play or !history")
            await message.edit(embed=ended, view=None)
        except discord.HTTPException:
            pass


@bot.command()
async def leave(ctx):
    """Leaves Voice Channel"""
    guild_id = ctx.guild.id
    async with PLAYBACK_LOCKS[guild_id]:
        voice = ctx.voice_client
        if voice:
            track = CURRENT_TRACK.get(guild_id, {})
            track.pop("playback_id", None)
            SESSIONS[guild_id].set_loop("off")
            await voice.disconnect()
            await retire_controls(track)
    await ctx.send("Left the voice channel." if voice else "I am not in a voice channel.")

@bot.command()
async def play(ctx, *, song_name):
    """Plays the song. Format !play [songName or YouTube URL]"""
    song_queue = SONG_QUEUES[ctx.guild.id]
    if not ctx.author.voice:
        await ctx.send("You are not connected to a voice channel.")
        return

    if not ctx.voice_client:
        try:
            await ctx.author.voice.channel.connect(reconnect=True)
        except discord.ClientException:
            await ctx.send("Failed to connect to the voice channel. Trying again...")
            await asyncio.sleep(5)
            try:
                await ctx.author.voice.channel.connect(reconnect=True)
            except Exception:
                await ctx.send("Failed to connect after retrying.")
                return

    # If user pasted a YouTube URL, resolve title right now
    if str(song_name).strip().startswith(("http://", "https://")):
        url = song_name.strip()
        title = await resolve_title_for_url(url) or url
        song_queue.append({"title": title, "url": url, "requester": requester(ctx.author)})
        await save_queue(ctx.guild.id)
        if active(ctx.voice_client):
            await ctx.send(f"Queued **{clean(title)}**.", allowed_mentions=discord.AllowedMentions.none())
    else:
        # Text search fallback
        song_query = song_name + " audio"
        song_queue.append({"url": song_query, "title": song_name, "requester": requester(ctx.author)})
        await save_queue(ctx.guild.id)
        schedule_title_prefetch(song_query)
        if active(ctx.voice_client):
            await ctx.send(f"Queued **{clean(song_name)}**.", allowed_mentions=discord.AllowedMentions.none())

    if not active(ctx.voice_client):
        await play_next(ctx)


@bot.command()
async def remove(ctx, index: int):
    """"Removed a song from the queue. Format: !remove [queueNumber]"""
    song_queue = SONG_QUEUES[ctx.guild.id]
    if not 1 <= index <= len(song_queue):
        await ctx.send("Choose a position from !queue, starting at 1.")
        return
    try:
        song_list = list(song_queue)
        removed_song = song_list.pop(index - 1)
        song_queue.clear()
        song_queue.extend(song_list)
        await save_queue(ctx.guild.id)
        await ctx.send(f"Removed {clean(title_of(removed_song))} from the queue.", allowed_mentions=discord.AllowedMentions.none())
    except IndexError:
        await ctx.send("Could not find a song with that index.")
    except ValueError:
        await ctx.send("The index provided is not a valid number.")

@bot.command()
async def shift(ctx, index: int):
    """Shifts the song to the top of the queue. Format: !shift [queueNumber]"""
    song_queue = SONG_QUEUES[ctx.guild.id]
    if not 1 <= index <= len(song_queue):
        await ctx.send("Choose a position from !queue, starting at 1.")
        return
    try:
        song_list = list(song_queue)
        song = song_list.pop(index - 1)
        song_list.insert(0, song)
        song_queue.clear()
        song_queue.extend(song_list)
        await save_queue(ctx.guild.id)
        await ctx.send(f"Shifted {clean(title_of(song))} to the top of the queue.", allowed_mentions=discord.AllowedMentions.none())
    except IndexError:
        await ctx.send("Could not find a song at that queue position.")
    except ValueError:
        await ctx.send("Please provide a valid number.")

@bot.command()
async def help(ctx, command: str = None):
    """Shows this message."""
    if command is None:
        embed = discord.Embed(title="Bot Commands", description="List of available commands:", color=discord.Color.blue())
        for cmd in bot.commands:
            embed.add_field(name=cmd.name, value=cmd.help, inline=False)
        await ctx.send(embed=embed)
    else:
        cmd = bot.get_command(command)
        if cmd is None:
            await ctx.send("No such command.")
            return
        embed = discord.Embed(title=f"Help for `{cmd.name}`", description=cmd.help or "No description", color=discord.Color.blue())
        await ctx.send(embed=embed)

@bot.command()
async def start(ctx):
    """Starts the bot, Use if not starting"""
    if not ctx.voice_client:
        await join.invoke(ctx)
    if ctx.voice_client and not active(ctx.voice_client):
        await play_next(ctx)

@bot.command()
async def shuffle(ctx):
    """Shuffles queue"""
    song_queue = SONG_QUEUES[ctx.guild.id]
    tmp = list(song_queue)
    random.shuffle(tmp)
    song_queue.clear()
    song_queue.extend(tmp)
    await save_queue(ctx.guild.id)
    await ctx.send("Queue shuffled.")

# ---------- Autoplay (Smart Radio) ----------
async def fetch_related_mix_urls(seed_video_id: str, limit: int) -> list[str]:
    """
    Use YouTube's auto 'Mix' playlist: https://www.youtube.com/watch?v=ID&list=RDID
    Return up to `limit` full watch URLs (no duplicates / None entries).
    """
    url = f"https://www.youtube.com/watch?v={seed_video_id}&list=RD{seed_video_id}"
    loop = asyncio.get_event_loop()
    info = await loop.run_in_executor(None, lambda: radio_ytdl.extract_info(url, download=False))
    entries = (info or {}).get("entries") or []
    out = []
    for e in entries:
        if not e:
            continue
        vid = e.get("url") or e.get("id")
        if not vid:
            continue
        if not str(vid).startswith("http"):
            vid = f"https://www.youtube.com/watch?v={vid}"
        # Keep titles provided by YouTube Mix before flattening the results to URLs.
        video_id = extract_video_id(vid)
        title = (e.get("title") or "").strip()
        if video_id and title and title not in (vid, video_id, f"YouTube Video ({video_id})"):
            cache_title(video_id, title)
        out.append(vid)
        if len(out) >= limit:
            break
    return out

async def maybe_fill_radio(ctx):
    """
    If queue is empty and autoplay is ON, enqueue related tracks from YT 'Mix'
    based on the last played video's id.
    """
    guild_id = ctx.guild.id
    song_queue = SONG_QUEUES[guild_id]
    if not AUTOPLAY_ENABLED[guild_id]:
        return

    last = CURRENT_TRACK.get(guild_id) or {}
    last_id = extract_video_id((last.get("data") or {}).get("id") or last.get("reextract_url") or last.get("query") or "")
    if not last_id:
        return

    limit = max(1, int(AUTOPLAY_LIMIT[guild_id]))
    try:
        related_urls = await fetch_related_mix_urls(last_id, limit * 2)  # fetch extras for dedupe
    except Exception as e:
        await ctx.send(f"Autoplay failed to fetch related tracks: {e}")
        return

    # De-dup by recent IDs & what's already in queue
    recent = set(RECENT_TRACK_IDS[guild_id])
    queued_ids = {
        extract_video_id(x.get("url") if isinstance(x, dict) else x)
        for x in list(song_queue)
    }
    added = 0
    for u in related_urls:
        vid = extract_video_id(u)
        if not vid or vid in recent or vid in queued_ids:
            continue
        title = QUEUE_TITLE_CACHE.get(vid)
        song_queue.append({"title": title, "url": u, "requester": "Radio"})
        schedule_title_prefetch(u)  # resolve real title in background
        queued_ids.add(vid)
        added += 1
        if added >= limit:
            break

    if added:
        await save_queue(guild_id)
        await ctx.send(f"🔁 Autoplay queued **{added}** related track(s).")


# ---------- Core: play_next ----------
async def play_next(ctx, resume_data=None, seek_to: int | None = None, *, finished_id=None, failed=False):
    guild_id = ctx.guild.id
    async with PLAYBACK_LOCKS[guild_id]:
        voice = ctx.voice_client
        if finished_id is not None:
            current_id = CURRENT_TRACK.get(guild_id, {}).get("playback_id")
            if current_id is not finished_id:
                return
            if not voice or not voice.is_connected():
                await retire_controls(CURRENT_TRACK[guild_id])
                return
            track = CURRENT_TRACK[guild_id]
            track.pop("playback_id", None)
            state = SESSIONS[guild_id]
            if state.section and not failed and not track.get("skipped"):
                await _play_next_locked(ctx, {"reextract_url": track["reextract_url"]}, state.section[0])
                return
            if state.finish(track["item"], SONG_QUEUES[guild_id],
                            failed or track.get("skipped", False)):
                await save_queue(guild_id)
        if voice and (voice.is_playing() or voice.is_paused()):
            return
        await _play_next_locked(ctx, resume_data, seek_to)


async def _play_next_locked(ctx, resume_data=None, seek_to: int | None = None):
    guild_id = ctx.guild.id
    state = SESSIONS[guild_id]
    previous = CURRENT_TRACK.get(guild_id, {})
    previous_message = previous.get("controls_message")
    if previous_message and getattr(previous_message, "channel", ctx.channel) != ctx.channel:
        previous_message = None
    await retire_controls(previous, reuse=previous_message is not None)
    try:
        await _start_track(ctx, previous, previous_message, resume_data, seek_to)
    finally:
        if CURRENT_TRACK.get(guild_id) is previous:
            # An empty queue or failed load must not leave a dead control panel.
            previous.pop("playback_id", None)
            if state.mode != "queue":
                state.set_loop("off")
            await retire_controls(previous)
        else:
            previous.pop("controls_message", None)


async def _start_track(ctx, previous, previous_message, resume_data, seek_to):
    guild_id = ctx.guild.id
    song_queue = SONG_QUEUES[guild_id]
    state = SESSIONS[guild_id]

    # Ensure voice connection
    if ctx.voice_client is None or not ctx.voice_client.is_connected():
        try:
            await ctx.author.voice.channel.connect()
        except Exception as e:
            await ctx.send(f"Failed to join voice channel: {e}")
            return

    # Is this a seek/resume of the same song, or a new song?
    is_seek_resume = (resume_data is not None) or (seek_to is not None)

    # Choose the song (Smart Radio fills if queue is empty)
    if not is_seek_resume:
        if len(song_queue) == 0:
            try:
                await maybe_fill_radio(ctx)
            except Exception:
                pass
        if len(song_queue) == 0:
            if not previous_message:
                await ctx.send("The queue is empty.")
            return
        skipped_unavailable = False
        while song_queue:
            # Keep the pending entry on disk until the decoder is ready.
            item = song_queue[0]
            song = item.get("url") if isinstance(item, dict) else item
            provided_title = (item.get("title") or "") if isinstance(item, dict) else ""

            try:
                player = await YTDLSource.from_url(
                    song, loop=bot.loop, stream=True
                )
            except StreamStartupError as exc:
                print(f"[audio] {exc}")
                await ctx.send("Audio could not start. Queue preserved. Try !start, "
                               "or use !remove 1 then !start to skip the first track.")
                return
            except Exception as e:
                print(f"Failed to load {song}: {e}")
                player = None

            # The queue may have been cleared, reordered or edited while loading.
            if not song_queue or song_queue[0] is not item:
                if player:
                    player.cleanup()
                continue
            if not player and skipped_unavailable:
                await ctx.send("Two tracks failed to load. Stopped to protect the remaining queue. "
                               "Use !start to retry.")
                return
            song_queue.popleft()
            await save_queue(guild_id)
            if player:
                break
            skipped_unavailable = True
            if state.mode != "queue":
                state.set_loop("off")

            try:
                await ctx.send(
                    f"Skipping unavailable track: {provided_title or song}"
                )
            except discord.HTTPException as e:
                print(f"Could not send skip notice: {e}")
        else:
            return
    else:
        song = (
            (resume_data or {}).get("reextract_url")
            or (resume_data or {}).get("webpage_url")
            or (resume_data or {}).get("query")
        )
        provided_title = ""

        try:
            if seek_to is not None and resume_data and resume_data.get("cached_direct_url"):
                player = await YTDLSource.from_direct_url(
                    resume_data["cached_direct_url"],
                    data=(CURRENT_TRACK.get(guild_id) or {}).get("data", {}),
                    seek=int(seek_to),
                )
            elif seek_to is not None:
                player = await YTDLSource.from_url_with_seek(
                    song, loop=bot.loop, stream=True, seek=int(seek_to)
                )
            else:
                player = await YTDLSource.from_url(
                    song, loop=bot.loop, stream=True
                )
        except StreamStartupError as exc:
            print(f"[audio] {exc}")
            await ctx.send("Could not reopen the stream. Use !replay 1 to restart the song.")
            return
        except Exception as e:
            await ctx.send(f"Failed to load song: {song}\nError: {e}")
            return

        if not player:
            await ctx.send("Error loading the track.")
            return

    # A delayed callback can advance only its own playback session.
    playback_id = object()

    def after_playing(error):
        silent = getattr(getattr(player, "original", None), "silent_frames", 0)
        if silent:
            print(f"[audio] Server {guild_id} inserted {silent * 20} ms of silence waiting for audio")
        if error:
            print(f"Playback error: {error}")
        fut = asyncio.run_coroutine_threadsafe(
            play_next(ctx, finished_id=playback_id, failed=error is not None), bot.loop
        )
        try:
            fut.result()
        except Exception as e:
            print(f"Error in after callback: {e}")

    player.volume = state.volume / 100
    try:
        ctx.voice_client.play(player, after=after_playing)
    except Exception:
        player.cleanup()
        raise

    # --- Metadata & state ---
    duration = int(player.data.get("duration") or 0)
    title = player.title or provided_title or "Unknown"
    web = player.data.get("webpage_url") or song
    direct_url = player.data.get("url")
    if is_seek_resume:
        current_item = previous["item"]
    else:
        by = item.get("requester") if isinstance(item, dict) else None
        current_item = {"title": title, "url": web, "duration": duration,
                        "requester": by or "Listener"}
        state.history.appendleft(current_item)
        if player.data.get("id"):
            RECENT_TRACK_IDS[guild_id].append(player.data["id"])

    track = CURRENT_TRACK[guild_id] = {
        "playback_id": playback_id, "item": current_item, "source": player,
        "query": song, "data": player.data, "duration": duration,
        "clock": time.monotonic(), "base_seek": int(seek_to or 0),
        "reextract_url": web, "direct_url": direct_url,
        "expires_at": _youtube_expire_ts(direct_url) if direct_url else None,
    }
    if is_seek_resume and (resume_data or {}).get("paused"):
        ctx.voice_client.pause()
        pause_clock(track, True)

    async def seek_to_position(target):
        async with PLAYBACK_LOCKS[guild_id]:
            if (CURRENT_TRACK.get(guild_id) is not track or not track.get("playback_id")
                    or not active(ctx.voice_client) or not duration):
                return
            target = max(0, min(int(target), duration - 1))
            if state.section and not state.section[0] <= target < state.section[1]:
                state.set_loop("off")
            payload = {"reextract_url": web, "paused": ctx.voice_client.is_paused()}
            if direct_url and time.time() < (track.get("expires_at") or 0) - 15:
                payload["cached_direct_url"] = direct_url
            track.pop("playback_id", None)
            ctx.voice_client.stop()
            await _play_next_locked(ctx, payload, target)

    track["seek"] = seek_to_position
    view = SeekView(ctx, duration_secs=duration, get_elapsed=lambda: position(track),
                    do_seek=seek_to_position)
    card = make_card(guild_id, track)
    message = None
    if previous_message is not None:
        try:
            await previous_message.edit(content=None, embed=card, view=view)
            message = previous_message
        except discord.HTTPException:
            pass
    if message is None:
        message = await ctx.send(embed=card, view=view)
    track.update(view=view, controls_message=message, message_id=message.id)

    async def progress():
        last = None
        while CURRENT_TRACK.get(guild_id) is track and active(ctx.voice_client):
            elapsed = position(track)
            if state.section and ctx.voice_client.is_playing():
                a, b = state.section
                if elapsed >= b:
                    # Use a separate task: the replacement cancels this updater.
                    asyncio.create_task(seek_to_position(a))
                    return
            signature = (elapsed // 5, len(song_queue), queue_title(song_queue[0]) if song_queue else "",
                         state.volume, state.label, AUTOPLAY_ENABLED[guild_id], track.get("paused_at"))
            if last is not None and last != signature:
                await refresh_panel(guild_id, track)
            last = signature
            await asyncio.sleep(0.5)

    track["progress_task"] = asyncio.create_task(progress())


@bot.command()
async def pause(ctx):
    """Pause the current track."""
    await ctx.send(pause_player(ctx.voice_client, CURRENT_TRACK.get(ctx.guild.id), True))


@bot.command()
async def resume(ctx):
    """Resume paused playback."""
    await ctx.send(pause_player(ctx.voice_client, CURRENT_TRACK.get(ctx.guild.id), False))


@bot.command(aliases=["vol"])
async def volume(ctx, level: int | None = None):
    """Show volume or set it with !volume 0–100."""
    gid = ctx.guild.id
    if level is not None:
        if not 0 <= level <= 100:
            await ctx.send("Choose a volume from 0 to 100.")
            return
        set_volume(gid, level)
    await ctx.send(f"Volume · {SESSIONS[gid].volume}%")


@bot.command(name="loop")
async def loop_command(ctx, *, mode: str = ""):
    """Repeat with !loop one, queue, off, 3 or 1:20 2:15."""
    gid = ctx.guild.id
    state = SESSIONS[gid]
    track = CURRENT_TRACK.get(gid, {})
    if (not active(ctx.voice_client) or not track.get("playback_id")) and mode.strip().lower() not in ("queue", "off"):
        await ctx.send("Play a track first.")
        return
    try:
        state.set_loop(mode.strip() or ("one" if state.mode == "off" else "off"),
                       track.get("duration", 0))
    except ValueError as exc:
        await ctx.send(str(exc))
        return
    if state.section:
        await track["seek"](state.section[0])
    await ctx.send(f"Repeat · {state.label}")


@bot.command(aliases=["recent"])
async def history(ctx, limit: int = 10):
    """Show the last 1–25 starts. Use !replay N for older entries up to 50."""
    content, view = history_view(ctx, max(1, min(25, limit)))
    await ctx.send(content, view=view, allowed_mentions=discord.AllowedMentions.none())


@bot.command()
async def replay(ctx, index: int = 1):
    """Play a recent track now. 1 is the latest start."""
    entries = SESSIONS[ctx.guild.id].history
    if not 1 <= index <= len(entries):
        await ctx.send("No track at that position in !history.")
        return
    result = await replay_item(ctx, entries[index - 1], ctx.author)
    await ctx.send(result, allowed_mentions=discord.AllowedMentions.none())


@bot.command()
async def previous(ctx):
    """Play the preceding track now."""
    await replay.callback(ctx, 2)


# ---------- Spotify Import ----------
@bot.command()
async def spotify(ctx, *, url: str):
    """Use this to load a Spotify playlist. Format: !spotify [spotifyLink]"""
    song_queue = SONG_QUEUES[ctx.guild.id]
    try:
        playlist_id = url.split('playlist/')[1].split('?')[0]
    except IndexError:
        await ctx.send("Invalid Spotify playlist URL.")
        return

    try:
        results = await asyncio.to_thread(sp.playlist_tracks, playlist_id)
        pending = []
        while results:
            for item in results.get("items") or []:
                track = (item or {}).get("track")
                if not track:
                    continue
                name = track.get("name") or "Unknown"
                artists = ", ".join(
                    a["name"] for a in track.get("artists") or [] if a and a.get("name")
                )
                pending.append({"title": f"{name} by {artists}", "url": f"{name} by {artists} audio",
                                "requester": requester(ctx.author),
                                "duration": int(track.get("duration_ms") or 0) // 1000})

            if not results.get("next"):
                break
            results = await asyncio.to_thread(sp.next, results)

        song_queue.extend(pending)
        await save_queue(ctx.guild.id)
        added = len(pending)
        await ctx.send(f"🎵 Added **{added}** tracks from Spotify playlist `{playlist_id}` to the queue.")
    except spotipy.exceptions.SpotifyException as e:
        await ctx.send(f"An error occurred while processing the Spotify playlist: {e}")
        return

    if not added:
        return
    voice = ctx.voice_client
    if not voice and not ctx.author.voice:
        await ctx.send("Join a voice channel and use !start to play the queue.")
        return
    if voice and not in_bot_channel(voice, ctx.author):
        return
    await play_next(ctx)

# ---------- Queue (fast, no network, cached titles, no heavy previews) ----------
@bot.command()
async def queue(ctx):
    """Shows the entire queue with REAL titles; resolves missing ones quickly; no heavy previews."""
    song_queue = SONG_QUEUES[ctx.guild.id]
    if not song_queue:
        await ctx.send("The queue is empty.")
        return

    # Work on a copy; we’ll write back if we improve any items
    items = list(song_queue)
    items_per_page = 10
    total_pages = (len(items) + items_per_page - 1) // items_per_page

    def page_bounds(page: int):
        start = page * items_per_page
        end = min(len(items), start + items_per_page)
        return start, end

    async def ensure_titles_for_page(page: int) -> None:
        """Resolve titles for this page and convert URL strings -> dicts."""
        start, end = page_bounds(page)
        sem = asyncio.Semaphore(6)  # cap concurrency

        async def upgrade(i: int):
            it = items[i]
            vid = missing_video_title(it)
            if vid in _TITLE_RESOLVE_INFLIGHT:
                return
            if isinstance(it, dict) and it.get("title") and not vid:
                return
            url = None
            if isinstance(it, dict):
                url = it.get("url")
            else:
                s = str(it)
                if s.startswith(("http://", "https://")):
                    url = s
            if not url:
                return  # plain search text
            async with sem:
                title = await resolve_title_for_url(url)
            if title:
                items[i] = dict(it, title=title) if isinstance(it, dict) else {"title": title, "url": url}

        await asyncio.gather(*(upgrade(i) for i in range(start, end)))
        # Keep title upgrades local so an old page cannot overwrite the saved queue.

    def render_line(idx: int, it) -> str:
        if isinstance(it, dict):
            title = queue_title(it)
            url = it.get("url")
            return f"{idx}. {title} — <{url}>" if url and url.startswith("http") else f"{idx}. {title}"
        s = str(it)
        if s.startswith(("http://", "https://")):
            title = queue_title(s)
            return f"{idx}. {title} — <{s}>"
        return f"{idx}. {s}"

    def page_text(page: int) -> str:
        start, end = page_bounds(page)
        lines = [render_line(i, items[i-1]) for i in range(start + 1, end + 1)]
        return f"**Queue Page {page + 1}/{total_pages}**\n" + "\n".join(lines)

    class QueuePaginator(View):
        def __init__(self):
            super().__init__(timeout=60)
            self.page = 0

        @discord.ui.button(label="◀️ Previous", style=discord.ButtonStyle.secondary)
        async def prev(self, interaction: discord.Interaction, button: Button):
            if self.page > 0:
                self.page -= 1
                await ensure_titles_for_page(self.page)
                await interaction.response.edit_message(content=page_text(self.page), view=self)
                try:
                    await interaction.message.edit(suppress=True)
                except Exception:
                    pass

        @discord.ui.button(label="Next ▶️", style=discord.ButtonStyle.secondary)
        async def nxt(self, interaction: discord.Interaction, button: Button):
            if self.page < total_pages - 1:
                self.page += 1
                await ensure_titles_for_page(self.page)
                await interaction.response.edit_message(content=page_text(self.page), view=self)
                try:
                    await interaction.message.edit(suppress=True)
                except Exception:
                    pass

    # Resolve titles for the first page BEFORE sending (fast)
    await ensure_titles_for_page(0)
    view = QueuePaginator()
    msg = await ctx.send(page_text(0), view=view)
    try:
        await msg.edit(suppress=True)
    except Exception:
        pass




# ---------- Skip / Clear ----------
@bot.command()
async def skip(ctx):
    """Skip the current song."""
    if not skip_current(ctx):
        await ctx.send("No song is currently playing.")

@bot.command()
async def clear(ctx):
    """Clears the entire song queue."""
    song_queue = SONG_QUEUES[ctx.guild.id]
    song_queue.clear()
    await save_queue(ctx.guild.id)
    await ctx.send("🧹 The song queue has been cleared.")

@bot.command()
async def skip_command(ctx):
    """Alias for skip."""
    await skip(ctx)

# ---------- Autoplay Controls ----------
@bot.command(aliases=["radio"])
async def autoplay(ctx, mode: str | None = None, *, rest: str = ""):
    """
    Toggle/configure Smart Autoplay (YouTube radio).
    Usage:
      !autoplay              -> shows status
      !autoplay on|off       -> enable/disable
      !autoplay limit 15     -> set how many to enqueue when empty (1-25)
    """
    gid = ctx.guild.id
    if mode is None:
        state = "ON" if AUTOPLAY_ENABLED[gid] else "OFF"
        await ctx.send(f"Autoplay is **{state}** (limit {AUTOPLAY_LIMIT[gid]}).")
        return

    mode = mode.lower()
    if mode in ("on", "off"):
        AUTOPLAY_ENABLED[gid] = (mode == "on")
        await ctx.send(f"Autoplay is now **{'ON' if AUTOPLAY_ENABLED[gid] else 'OFF'}**.")
        return

    if mode == "limit":
        try:
            n = int(rest.strip())
            n = max(1, min(25, n))
            AUTOPLAY_LIMIT[gid] = n
            await ctx.send(f"Autoplay will queue up to **{n}** related track(s) when the queue ends.")
        except Exception:
            await ctx.send("Usage: `!autoplay limit <number>` (1–25).")
        return

    await ctx.send("Usage: `!autoplay [on|off]` or `!autoplay limit <number>`")

# ---------- YouTube Playlist Import ----------
def _is_youtube_playlist(url: str) -> bool:
    """Basic check: is a YouTube/YouTube Music URL with a 'list' param."""
    try:
        p = urlparse(url)
        if "youtube.com" in p.netloc or "music.youtube.com" in p.netloc:
            qs = parse_qs(p.query)
            return "list" in qs and len(qs["list"]) > 0
        return False
    except Exception:
        return False

@bot.command(aliases=["ytpl", "ytmplaylist"])
async def ytplaylist(ctx, *, arg: str):
    """
    Queues all tracks from a YouTube / YouTube Music playlist.
    Usage:
      !ytplaylist <playlist_url> [--limit N]
    """
    song_queue = SONG_QUEUES[ctx.guild.id]
    # Parse optional --limit N
    limit = None
    m = re.search(r"--limit\s+(\d+)", arg)
    if m:
        try:
            limit = max(1, int(m.group(1)))
        except ValueError:
            pass
        arg = arg[:m.start()].strip()

    url = arg.strip()
    if not _is_youtube_playlist(url):
        await ctx.send("Please provide a valid YouTube/YouTube Music playlist URL (with `list=`).")
        return

    # Clone base opts and apply limit if provided
    opts = dict(playlist_ytdl_opts)
    if limit:
        opts["playlistend"] = limit
    ydl = youtube_dl.YoutubeDL(opts)

    try:
        loop = asyncio.get_running_loop()
        async with ctx.typing():
            info = await loop.run_in_executor(None, lambda: ydl.extract_info(url, download=False))
    except Exception as e:
        await ctx.send(f"Failed to read playlist: {e}")
        return

    if not info or "entries" not in info or not info["entries"]:
        await ctx.send("No videos found in that playlist.")
        return

    entries = [e for e in info["entries"] if e]
    added = 0
    for e in entries:
        vid_id = e.get("id") or extract_video_id(e.get("url") or "")
        if not vid_id:
            continue
        full_url = f"https://www.youtube.com/watch?v={vid_id}"
        title = e.get("title") or full_url

        # Seed cache and enqueue as dict (better queue rendering)
        cache_title(vid_id, title)
        song_queue.append({"title": title, "url": full_url,
                           "requester": requester(ctx.author), "duration": int(e.get("duration") or 0)})
        added += 1

    await save_queue(ctx.guild.id)
    title = info.get("title", "playlist")
    await ctx.send(f"📃 Queued **{added}** tracks from **{title}**.")

    if not ctx.voice_client or not ctx.voice_client.is_playing():
        await start.invoke(ctx)


# ---------- Run the bot ----------
if __name__ == "__main__":
    try:
        restore_queues()
        bot.run(DISCORD_BOT_TOKEN)
    finally:
        # Clean up the aiohttp session when the bot stops
        if HTTP_SESSION is not None and not HTTP_SESSION.closed:
            asyncio.run(HTTP_SESSION.close())
