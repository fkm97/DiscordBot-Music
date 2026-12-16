import asyncio
import datetime
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Dict, Optional
from urllib.parse import parse_qs, urlparse


def upgrade_dependencies():
    """Run before third-party imports, once per source-based startup."""
    if os.environ.get("MUSIC_BOT_AUTO_UPDATE") == "0":
        print("[updates] Automatic upgrades disabled.", flush=True)
        return
    if getattr(sys, "frozen", False) or sys.prefix == sys.base_prefix:
        print("[updates] Skipping upgrades outside a Python virtual environment.", flush=True)
        return

    requirements = Path(__file__).resolve().with_name("requirements.txt")
    print("[updates] Checking and upgrading project dependencies...", flush=True)
    try:
        subprocess.run(
            [
                sys.executable, "-m", "pip", "install",
                "--upgrade", "--upgrade-strategy", "eager",
                "--disable-pip-version-check", "--no-input",
                "--retries", "1", "--timeout", "10",
                "-r", str(requirements),
            ],
            check=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"[updates] Upgrade failed ({exc}). Attempting startup anyway.", flush=True)
    else:
        print("[updates] pip finished. Starting the bot.", flush=True)


if __name__ == "__main__":
    upgrade_dependencies()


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

async def _title_resolver_worker():
    loop = asyncio.get_running_loop()
    while True:
        vid = await TITLE_RESOLVE_QUEUE.get()
        try:
            url = f"https://www.youtube.com/watch?v={vid}"
            def _extract():
                try:
                    info = TITLE_YTDL.extract_info(url, download=False) or {}
                    return info.get("title")
                except Exception:
                    return None
            title = await loop.run_in_executor(None, _extract)
            if title:
                cache_title(vid, title)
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

def fmt_ts(total_seconds: int) -> str:
    total_seconds = max(0, int(total_seconds))
    m, s = divmod(total_seconds, 60)
    return f"{m}:{s:02d}"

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
    'format': 'bestaudio[ext=m4a]/bestaudio/best',
    'noplaylist': True,
    'quiet': True,
    'no_warnings': True,
    'default_search': 'auto',
    'source_address': '0.0.0.0',
    'before_options': '-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5',
    'options': '-vn -bufsize 4096k',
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
# ---------- FFmpeg options ----------
ffmpeg_options = {
    'options': '-vn',
    "before_options": "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
}

# ---------- YTDLSource ----------
class YTDLSource(discord.PCMVolumeTransformer):
    ytdl_format_options = ytdl_format_options.copy()
    ffmpeg_options = ffmpeg_options.copy()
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
    async def from_url_with_seek(cls, url, *, loop=None, stream=True, seek: Optional[int] = None):
        loop = loop or asyncio.get_running_loop()
        folder = None
        if stream:
            try:
                data = await loop.run_in_executor(
                    None, lambda: cls.ytdl.extract_info(url, download=False)
                )
            except Exception:
                return await cls.from_url_with_seek(url, loop=loop, stream=False, seek=seek)
            if "entries" in data:
                data = data["entries"][0]
            filename = data["url"]
        else:
            data, filename, folder = await loop.run_in_executor(None, cls._download, url)

        # clone ffmpeg options and inject -ss
        ffmpeg_opts = dict(cls.ffmpeg_options)
        if seek is not None:
            before = ffmpeg_opts.get("before_options", "")
            # put -ss first for input seeking (fast seek)
            ffmpeg_opts["before_options"] = f"-ss {int(seek)} {before}".strip()

        try:
            player = cls(discord.FFmpegPCMAudio(filename, **ffmpeg_opts), data=data)
        except Exception:
            if folder is not None:
                folder.cleanup()
            raise
        player._download_folder = folder
        return player

    @classmethod
    async def from_direct_url(cls, direct_url: str, *, data: dict, seek: Optional[int] = None):
        """Build a player from a known direct media URL (no yt_dlp call)."""
        ffmpeg_opts = dict(cls.ffmpeg_options)

        # Ensure -ss is FIRST (input seek = fast)
        before = ffmpeg_opts.get("before_options", "")
        if seek is not None:
            before = f"-ss {int(seek)} {before}".strip()

        # Add fast-start flags
        fast_flags = "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 -probesize 32k -analyzeduration 0 -loglevel warning -nostdin -fflags +nobuffer"
        ffmpeg_opts["before_options"] = f"{before} {fast_flags}".strip()

        # Keep audio-only & disable extras
        opts = ffmpeg_opts.get("options", "")
        ffmpeg_opts["options"] = f"-vn -sn -dn {opts}".strip()

        return cls(discord.FFmpegPCMAudio(direct_url, **ffmpeg_opts), data=data)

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
    }
    if not ctx.command or ctx.command.name not in controls:
        return True
    if not ctx.guild:
        return False
    if not ctx.voice_client or in_bot_channel(ctx.voice_client, ctx.author):
        return True
    await ctx.send("Join my voice channel to use this command.")
    return False


class SeekView(View):
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self.is_finished():
            await interaction.response.send_message("This track has ended.", ephemeral=True)
            return False
        if in_bot_channel(self.ctx.voice_client, interaction.user):
            return True
        await interaction.response.send_message(
            "Join my voice channel to use these controls.", ephemeral=True
        )
        return False

    def __init__(self, ctx, *, duration_secs: int, get_elapsed, do_seek):
        """
        get_elapsed(): () -> int   current elapsed seconds
        do_seek(target_seconds: int): coroutine to perform the seek
        """
        super().__init__(timeout=None)
        self.ctx = ctx
        self.duration = max(1, int(duration_secs))
        self.get_elapsed = get_elapsed
        self.do_seek = do_seek

        # Build a percentage dropdown (0%..100% every 10%)
        options = []
        for pct in range(0, 101, 10):
            sec = int(self.duration * pct / 100)
            label = f"{pct}% ({fmt_ts(sec)})"
            options.append(discord.SelectOption(label=label, value=str(sec)))
        self.jump_select = discord.ui.Select(placeholder="Jump to…", min_values=1, max_values=1, options=options)
        async def on_select(interaction: discord.Interaction):
            target = int(self.jump_select.values[0])
            await interaction.response.defer()  # acknowledge quickly
            await self.do_seek(target)
        self.jump_select.callback = on_select
        self.add_item(self.jump_select)

    # --- Buttons row: quick scrubs ---
    @discord.ui.button(label="−10s", style=discord.ButtonStyle.secondary)
    async def back10(self, interaction: discord.Interaction, button: Button):
        await interaction.response.defer()
        cur = self.get_elapsed()
        await self.do_seek(max(0, cur - 10))

    @discord.ui.button(label="−5s", style=discord.ButtonStyle.secondary)
    async def back5(self, interaction: discord.Interaction, button: Button):
        await interaction.response.defer()
        cur = self.get_elapsed()
        await self.do_seek(max(0, cur - 5))

    @discord.ui.button(label="+5s", style=discord.ButtonStyle.secondary)
    async def fwd5(self, interaction: discord.Interaction, button: Button):
        await interaction.response.defer()
        cur = self.get_elapsed()
        await self.do_seek(min(self.duration - 1, cur + 5))

    @discord.ui.button(label="+10s", style=discord.ButtonStyle.secondary)
    async def fwd10(self, interaction: discord.Interaction, button: Button):
        await interaction.response.defer()
        cur = self.get_elapsed()
        await self.do_seek(min(self.duration - 1, cur + 10))

    # --- Optional: a simple "Jump to mm:ss" modal for precision ---
    @discord.ui.button(label="Jump to mm:ss", style=discord.ButtonStyle.primary)
    async def jump_modal(self, interaction: discord.Interaction, button: Button):
        class JumpModal(discord.ui.Modal, title="Jump to time (mm:ss)"):
            t = discord.ui.TextInput(label="Time", placeholder="e.g., 1:23", required=True, max_length=8)
            async def on_submit(self, modal_interaction: discord.Interaction):
                if not await self_parent.interaction_check(modal_interaction):
                    return
                text = str(self.t.value).strip()
                try:
                    if ":" in text:
                        m, s = text.split(":")
                        target = int(m) * 60 + int(s)
                    else:
                        target = int(text)
                except Exception:
                    await modal_interaction.response.send_message("Invalid time. Use mm:ss or seconds.", ephemeral=True)
                    return
                await modal_interaction.response.defer()
                await interaction.client.loop.create_task(self_parent.do_seek(max(0, min(target, self_parent.duration - 1))))
        self_parent = self
        await interaction.response.send_modal(JumpModal())

# ---------- Bot Events ----------
@bot.event
async def on_ready():
    global TITLE_RESOLVE_QUEUE, TITLE_RESOLVER_TASK, HTTP_SESSION, COOKIE_REFRESH_TASK

    if TITLE_RESOLVER_TASK is None:  # if you named it TITLE_RESOLVER_TASK, keep that exact name
        TITLE_RESOLVE_QUEUE = asyncio.Queue()
        TITLE_RESOLVER_TASK = asyncio.create_task(_title_resolver_worker())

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

async def retire_controls(track):
    view = track.pop("view", None)
    if view is not None:
        view.stop()
    message = track.pop("controls_message", None)
    if message is not None:
        try:
            await message.edit(view=None)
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
            task = track.pop("progress_task", None)
            if task is not None:
                task.cancel()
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
        song_queue.append({"title": title, "url": url})
        await save_queue(ctx.guild.id)
        await ctx.send(f"Added **{title}** to the queue.")
    else:
        # Text search fallback
        song_query = song_name + " audio"
        song_queue.append(song_query)
        await save_queue(ctx.guild.id)
        schedule_title_prefetch(song_query)
        await ctx.send(f"Added {song_name} to the queue.")

    if not ctx.voice_client.is_playing():
        await start.invoke(ctx)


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
        await ctx.send(f"Removed {removed_song} from the queue.")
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
        await ctx.send(f"Shifted {song} to the top of the queue.")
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
    if not ctx.voice_client.is_playing():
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
        title = QUEUE_TITLE_CACHE.get(vid) or f"YouTube Video ({vid})"
        song_queue.append({"title": title, "url": u})
        schedule_title_prefetch(u)  # resolve real title in background
        queued_ids.add(vid)
        added += 1
        if added >= limit:
            break

    if added:
        await save_queue(guild_id)
        await ctx.send(f"🔁 Autoplay queued **{added}** related track(s).")


# ---------- Core: play_next ----------
async def play_next(ctx, resume_data=None, seek_to: int | None = None, *, finished_id=None):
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
        if voice and (voice.is_playing() or voice.is_paused()):
            return
        await _play_next_locked(ctx, resume_data, seek_to)


async def _play_next_locked(ctx, resume_data=None, seek_to: int | None = None):
    guild_id = ctx.guild.id
    song_queue = SONG_QUEUES[guild_id]

    previous_task = CURRENT_TRACK.get(guild_id, {}).pop("progress_task", None)
    if previous_task is not None:
        previous_task.cancel()
        await asyncio.gather(previous_task, return_exceptions=True)

    await retire_controls(CURRENT_TRACK.get(guild_id, {}))

    # Previous Now Playing message (keep for seek edits, replace on new song)
    prev_msg_id = CURRENT_TRACK.get(guild_id, {}).get("message_id")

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
            await ctx.send("The queue is empty.")
            return
        while song_queue:
            item = song_queue.popleft()
            await save_queue(ctx.guild.id)
            song = item.get("url") if isinstance(item, dict) else item
            provided_title = (item.get("title") or "") if isinstance(item, dict) else ""

            try:
                player = await YTDLSource.from_url(
                    song, loop=bot.loop, stream=True
                )
            except Exception as e:
                print(f"Failed to load {song}: {e}")
                player = None

            if player:
                break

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
        except Exception as e:
            await ctx.send(f"Failed to load song: {song}\nError: {e}")
            return

        if not player:
            await ctx.send("Error loading the track.")
            return

    # A delayed callback can advance only its own playback session.
    playback_id = object()

    def after_playing(error):
        if error:
            print(f"Playback error: {error}")
        fut = asyncio.run_coroutine_threadsafe(
            play_next(ctx, finished_id=playback_id), bot.loop
        )
        try:
            fut.result()
        except Exception as e:
            print(f"Error in after callback: {e}")

    try:
        ctx.voice_client.play(player, after=after_playing)
    except Exception:
        player.cleanup()
        raise

    # --- Metadata & state ---
    duration_secs = int(player.data.get('duration', 0) or 0)
    title = (player.title or provided_title or "Unknown")
    web = player.data.get('webpage_url', '')
    thumb = player.data.get('thumbnail')

    # Cache direct URL for instant future seeks
    direct_url = player.data.get("url")
    CURRENT_TRACK[guild_id] = {
        "playback_id": playback_id,
        "query": song,
        "data": player.data,
        "duration": duration_secs,
        "started_at": datetime.datetime.utcnow(),
        "base_seek": int(seek_to or 0),
        "message_id": prev_msg_id,       # will be replaced if new message is sent
        "reextract_url": web or song,
        "direct_url": direct_url,
        "expires_at": _youtube_expire_ts(direct_url) if direct_url else None,
    }

    # Track recent video ids for autoplay de-dup
    vid_id = (player.data or {}).get("id")
    if vid_id:
        RECENT_TRACK_IDS[guild_id].append(vid_id)

    # --- Embed & controls ---
    duration_str = fmt_ts(duration_secs) if duration_secs else "?:??"
    embed = Embed(
        title="Now Playing",
        description=f"[{title}]({web})" if web else title,
        color=discord.Color.blue()
    )
    init_elapsed = CURRENT_TRACK[guild_id]['base_seek']
    bar20 = 0 if not duration_secs else int(20 * (init_elapsed / duration_secs))
    progress_bar = "▰" * bar20 + "▱" * (20 - bar20)
    embed.add_field(name="Duration", value=f"{progress_bar} {fmt_ts(init_elapsed)} / {duration_str}")
    if thumb:
        embed.set_thumbnail(url=thumb)

    # Skip button
    skip_button = Button(label="Skip", style=discord.ButtonStyle.red)
    async def skip_button_callback(interaction):
        if ctx.voice_client and ctx.voice_client.is_playing():
            await interaction.response.defer()
            ctx.voice_client.stop()
    skip_button.callback = skip_button_callback

    # Elapsed getter
    def get_elapsed() -> int:
        ct = CURRENT_TRACK.get(guild_id) or {}
        st = ct.get("started_at", datetime.datetime.utcnow())
        base = int(ct.get("base_seek", 0))
        return min(duration_secs or 0, base + int((datetime.datetime.utcnow() - st).total_seconds()))

    # Seek action (prefer cached direct URL)
    async def do_seek(target_seconds: int):
        if not ctx.voice_client or not ctx.voice_client.is_playing():
            return
        if duration_secs:
            target_seconds = max(0, min(target_seconds, max(0, duration_secs - 1)))
        else:
            target_seconds = max(0, int(target_seconds))

        CURRENT_TRACK[guild_id].pop("playback_id", None)
        ctx.voice_client.stop()

        ct = CURRENT_TRACK.get(guild_id) or {}
        du = ct.get("direct_url")
        exp = ct.get("expires_at") or 0
        cached_direct = du if (du and time.time() < exp - 15) else None

        resume_payload = {
            "reextract_url": ct.get("reextract_url"),
            "webpage_url": (ct.get("data") or {}).get("webpage_url"),
            "query": ct.get("query"),
            "cached_direct_url": cached_direct,
        }
        await play_next(ctx, resume_data=resume_payload, seek_to=target_seconds)

    # Build the seek view and add Skip
    seek_view = SeekView(ctx, duration_secs=duration_secs or 1, get_elapsed=get_elapsed, do_seek=do_seek)
    seek_view.add_item(skip_button)

    # --- Autoplay toggle button (NEW) ---
    def _apply_autoplay_button_state(btn: Button):
        on = AUTOPLAY_ENABLED[guild_id]
        btn.label = f"Autoplay: {'ON' if on else 'OFF'}"
        btn.style = discord.ButtonStyle.success if on else discord.ButtonStyle.secondary

    autoplay_button = Button()
    _apply_autoplay_button_state(autoplay_button)

    async def autoplay_toggle_callback(interaction: discord.Interaction):
        AUTOPLAY_ENABLED[guild_id] = not AUTOPLAY_ENABLED[guild_id]
        _apply_autoplay_button_state(autoplay_button)
        # Update the message in place (keep same embed)
        await interaction.response.edit_message(embed=embed, view=seek_view)
        # Optional ephemeral confirmation
        try:
            await interaction.followup.send(
                f"Autoplay is now **{'ON' if AUTOPLAY_ENABLED[guild_id] else 'OFF'}**.",
                ephemeral=True
            )
        except Exception:
            pass

        # Optional: if just turned ON and queue empty, prefill radio now
        if AUTOPLAY_ENABLED[guild_id] and len(song_queue) == 0:
            try:
                await maybe_fill_radio(ctx)
            except Exception:
                pass

    autoplay_button.callback = autoplay_toggle_callback
    seek_view.add_item(autoplay_button)

    # Messaging policy:
    # - Seek/resume: edit existing NP message.
    # - New song: disable old controls and send a fresh message.
    if is_seek_resume and prev_msg_id:
        try:
            old = await ctx.channel.fetch_message(prev_msg_id)
            await old.edit(content=None, embed=embed, view=seek_view)
            now_playing_msg = old
        except Exception:
            now_playing_msg = await ctx.send(embed=embed, view=seek_view)
    else:
        now_playing_msg = await ctx.send(embed=embed, view=seek_view)

    CURRENT_TRACK[guild_id]["message_id"] = now_playing_msg.id
    CURRENT_TRACK[guild_id]["view"] = seek_view
    CURRENT_TRACK[guild_id]["controls_message"] = now_playing_msg

    # --- Throttled progress updater (avoid 429s) ---
    async def update_progress():
        last_bar = None
        last_bucket = None
        last_edit_mono = 0.0
        MIN_EDIT_INTERVAL = 2.0  # raise to 3–4s if you still see 429s
        bar_len = 20
        loop = asyncio.get_running_loop()

        while ctx.voice_client and ctx.voice_client.is_playing():
            ct = CURRENT_TRACK.get(guild_id)
            if not ct or now_playing_msg.id != ct.get("message_id"):
                break

            elapsed = get_elapsed()
            if duration_secs:
                filled = int(bar_len * (elapsed / duration_secs))
            else:
                filled = 0  # unknown duration
            bucket = elapsed // 2  # mm:ss display changes every 2s

            now_mono = loop.time()
            if (filled != last_bar or bucket != last_bucket) and (now_mono - last_edit_mono) >= MIN_EDIT_INTERVAL:
                prog = "▰" * filled + "▱" * (bar_len - filled)
                embed.set_field_at(0, name="Duration", value=f"{prog} {fmt_ts(elapsed)} / {duration_str}")
                try:
                    await now_playing_msg.edit(embed=embed)
                except Exception:
                    pass
                last_bar = filled
                last_bucket = bucket
                last_edit_mono = now_mono

            await asyncio.sleep(0.5)

    CURRENT_TRACK[guild_id]["progress_task"] = asyncio.create_task(update_progress())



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
                pending.append(f"{name} by {artists} audio")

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
            # If already dict with title, nothing to do
            if isinstance(it, dict) and it.get("title") and it.get("url"):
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
                items[i] = {"title": title, "url": url}

        await asyncio.gather(*(upgrade(i) for i in range(start, end)))
        # Keep title upgrades local so an old page cannot overwrite the saved queue.

    def render_line(idx: int, it) -> str:
        if isinstance(it, dict):
            title = it.get("title") or "Unknown"
            url = it.get("url")
            return f"{idx}. {title} — <{url}>" if url else f"{idx}. {title}"
        s = str(it)
        if s.startswith(("http://", "https://")):
            vid = extract_video_id(s)
            title = QUEUE_TITLE_CACHE.get(vid) or f"YouTube Video ({vid})"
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
    if ctx.voice_client and ctx.voice_client.is_playing():
        ctx.voice_client.stop()
    else:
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
        song_queue.append({"title": title, "url": full_url})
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
