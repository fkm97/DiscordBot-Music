# DiscordBot-Music

A Python music bot for Discord with independent queues per server, YouTube audio playback, Spotify playlist imports, autoplay and interactive seeking.

## Run locally

Use Python 3.10 or later. Install FFmpeg on the host and make sure the `ffmpeg` executable is on your PATH. From the repository root on Ubuntu, run the following commands.

```bash
sudo apt update
sudo apt install -y python3-venv ffmpeg
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
ffmpeg -version
```

1. Create a Discord bot and enable the Message Content and Presence intents requested by `music_bot.py`. Invite it to your server with permission to view channels, send messages, embed links, read message history, connect and speak.
2. Create a Spotify application for playlist metadata. The bot imports track and artist names and searches for audio with yt-dlp.
3. Create a private `credentials.py` beside `music_bot.py` with these three values. The bot imports all three at startup.

```python
DISCORD_BOT_TOKEN = "replace-me"
SPOTIFY_CLIENT_ID = "replace-me"
SPOTIFY_CLIENT_SECRET = "replace-me"
```

Keep credentials, cookie files and token caches private. Only use a Firefox profile you control. On startup and every six hours the bot attempts to export Google and YouTube cookies from the service user's Firefox profile to `cookies.txt`. An export error is logged and the refresh task retries at its next interval.

Start the bot from the repository root.

```bash
python music_bot.py
```

Join a voice channel, then send `!play song name` in a text channel. Once the bot is connected, join its voice channel to change playback or the queue.

## Commands

| Command | Behaviour |
| --- | --- |
| `!join` / `!leave` | Connect or disconnect. Leaving keeps the pending queue. |
| `!play <name or URL>` | Queue a search or link and start playback when idle. |
| `!start` | Start a waiting queue, including after a restart. |
| `!queue` | Browse ten pending tracks per page. |
| `!remove 2` / `!shift 2` | Remove the second pending track or move it to the front. Positions start at 1. |
| `!shuffle` / `!clear` | Shuffle or empty the pending queue. |
| `!skip` / `!skip_command` | Stop the current song and advance. |
| `!spotify <playlist URL>` | Import a Spotify playlist in order. Join voice to start it. |
| `!ytplaylist <URL> --limit 25` | Import a YouTube or YouTube Music playlist. The default limit is 100. Aliases are `!ytpl` and `!ytmplaylist`. |
| `!autoplay` / `!radio` | Show status. Use `!autoplay on`, `!autoplay off` or `!autoplay limit 10` to configure related tracks. The limit ranges from 1 to 25. |
| `!help` / `!help play` | List commands or show help for a specific command. |

The Now Playing controls support skipping, toggling autoplay, moving by 5 or 10 seconds, and jumping to a percentage or timestamp.

## Automatic updates at startup

Running `python music_bot.py` with regular Python or a virtual environment runs pip through that same interpreter before importing the bot libraries. Each process start, including a systemd restart, checks and upgrades the packages in `requirements.txt` and their dependencies. Discord reconnects within the same process skip this step. With regular Python, upgrades can affect other projects sharing that installation. Packaged executables skip this step. The host FFmpeg installation is unchanged.

Startup waits for pip. Each network request has a 10-second socket timeout and one retry. There is no overall deadline. If pip fails, the bot logs the error and tries to start with the packages available. An incompatible release or a partial install can still prevent startup. There is no automatic rollback.

For troubleshooting, run `MUSIC_BOT_AUTO_UPDATE=0 python music_bot.py`. In Windows Command Prompt, run `set MUSIC_BOT_AUTO_UPDATE=0` before starting the bot. Run `set MUSIC_BOT_AUTO_UPDATE=` to restore automatic updates. For systemd, set `Environment=MUSIC_BOT_AUTO_UPDATE=0` in the service's `[Service]` section and reload and restart the unit. Inspect logs with `journalctl -u discordbot -b`.

## Storage and deployment

The bot stores pending track names and URLs under `~/.discordbot-music/queues/` in the account running the process. Use persistent storage and the same service account across deployments. A restart restores pending tracks without reconnecting to voice or resuming the current song.

See [EC2 setup](instructionsEC2.txt) for the systemd service. After updating the code and dependencies, restart and inspect the service.

```bash
sudo systemctl restart discordbot
journalctl -u discordbot -f
```

## Offline tests

From the repository root, run the standard-library test suite.

```bash
python3 -B -m unittest discover -s tests -v
```

Tests use temporary storage and simulated services. They require no account credentials. Verify real voice playback separately in a test server.

## Windows builds

The PyInstaller configuration lives in `music_bot.spec`. Generated `build/` and `dist/` directories stay local. The bot imports private credentials, so a packaged executable may contain those values. Keep builds private.
