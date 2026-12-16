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
| `!pause` / `!resume` | Pause or resume the track and progress display. |
| `!volume` / `!vol 65` | Show or set volume (0–100). The buttons adjust by 10. |
| `!loop one` / `!loop queue` / `!loop off` | Repeat a track, rotate completed tracks to the back, or turn repeat off. |
| `!loop 3` / `!loop 1:20 2:15` | Request 3 additional plays (1–99) or loop a section of at least 5 seconds. Section timing is approximate. |
| `!history 10` / `!recent` | Browse up to 25 recent starts and select a track to replay. |
| `!replay 1` / `!previous` | Replay the latest start or the preceding track immediately. History includes the current song. |
| `!skip` / `!skip_command` | Stop the current song and advance. |
| `!spotify <playlist URL>` | Import a Spotify playlist in order. Join voice to start it. |
| `!ytplaylist <URL> --limit 25` | Import a YouTube or YouTube Music playlist. The default limit is 100. Aliases are `!ytpl` and `!ytmplaylist`. |
| `!autoplay` / `!radio` | Show status. Use `!autoplay on`, `!autoplay off` or `!autoplay limit 10` to configure related tracks. The limit ranges from 1 to 25. |
| `!help` / `!help play` | List commands or show help for a specific command. |

The player reuses its message as songs change in the same channel. Select **Seek** to reveal 5- and 10-second jumps, a timestamp entry and a percentage menu for tracks with a known length. The queue summary includes a total when every pending duration is known. Skipping cancels single-track and section repeats and excludes the skipped song from queue rotation.

Each server starts with 50% volume. Volume, repeat settings and up to 50 recent starts live in memory and reset on process restart. Seeking does not create a history entry. Use `!replay 26` through `!replay 50` to access older entries.

## Audio playback

The bot requests yt-dlp’s best available audio-only format, with a combined stream as fallback. Streaming, downloaded tracks and seeking use the same FFmpeg processing. Single-pass loudness normalization targets −16 LUFS with a −2 dBTP true-peak target. A final limiter leaves approximately 1 dB of sample headroom before the existing volume control.

Use an FFmpeg build with the `loudnorm`, `aresample` and `alimiter` filters. Processing can increase CPU use and add delay when starting or seeking, particularly on live streams. Set `MUSIC_BOT_NORMALIZE=0` before starting the bot to bypass both loudness processing and the final limiter while retaining buffering. In Windows Command Prompt, run `set MUSIC_BOT_NORMALIZE=0` in the same window before `python music_bot.py`.

Playback starts after one second of decoded audio is ready, or sooner for shorter clips. Each active player holds up to two seconds of PCM. If the buffer runs dry, Discord receives silence while the track position waits for music. An uninterrupted 15-second stall ends that playback attempt. Look for `[audio]` in the console after a track ends or is skipped to see how much silence the bot inserted. This reports source stalls, not network loss between Discord and a listener.

## Storage and deployment

The bot stores pending track names, URLs and available duration and requester metadata under `~/.discordbot-music/queues/` in the account running the process. Use persistent storage and the same service account across deployments. A restart restores pending tracks without reconnecting to voice or resuming the current song.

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
