"""Per-server player preferences, repeat policy and recent listening activity."""
from collections import deque
from dataclasses import dataclass, field
import time


def stamp(seconds):
    minutes, seconds = divmod(max(0, int(seconds)), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{seconds:02}" if hours else f"{minutes}:{seconds:02}"


def seconds(value):
    parts = value.strip().split(":")
    if not 1 <= len(parts) <= 3 or not all(p.isascii() and p.isdigit() for p in parts):
        raise ValueError("Use seconds, mm:ss or hh:mm:ss.")
    result = 0
    for i, part in enumerate(parts):
        if i and int(part) >= 60:
            raise ValueError("Minutes and seconds must be below 60.")
        result = result * 60 + int(part)
    return result


def title_of(item):
    if isinstance(item, str):
        return item.removesuffix(" audio")
    return item.get("title") or item.get("url") or "Unknown track"


def position(track):
    # Count delivered music frames so buffering silence never advances A–B loops.
    played = getattr(track.get("source"), "played_seconds", None)
    if played is None:
        end = track.get("paused_at")
        played = (time.monotonic() if end is None else end) - track["clock"]
    elapsed = track["base_seek"] + played
    return max(0, min(int(elapsed), track["duration"] or int(elapsed)))


def pause_clock(track, paused):
    now = time.monotonic()
    if paused and track.get("paused_at") is None:
        track["paused_at"] = now
    elif not paused and track.get("paused_at") is not None:
        track["clock"] += now - track.pop("paused_at")


@dataclass
class Session:
    volume: int = 50
    mode: str = "off"
    repeats: int = 0
    section: tuple | None = None
    history: deque = field(default_factory=lambda: deque(maxlen=50))

    @property
    def label(self):
        if self.section:
            return "A–B " + "–".join(stamp(n) for n in self.section)
        if self.mode == "count":
            return f"{self.repeats} left"
        return self.mode.title()

    def set_loop(self, value, duration=0):
        args = value.lower().split()
        repeats, section = 0, None
        if len(args) == 2:
            a, b = map(seconds, args)
            if not (0 <= a < b <= duration and b - a >= 5):
                raise ValueError("Choose a section at least 5 seconds long inside the track.")
            section = (a, b)
            mode = "section"
        elif len(args) == 1 and args[0].isascii() and args[0].isdigit():
            repeats = int(args[0])
            if not 1 <= repeats <= 99:
                raise ValueError("Choose 1–99 additional plays.")
            mode = "count"
        elif args in (["off"], ["one"], ["queue"]):
            mode = args[0]
        else:
            raise ValueError("Use !loop off, one, queue, 3 or 1:20 2:15.")
        self.mode, self.repeats, self.section = mode, repeats, section

    def finish(self, item, queue, skipped=False):
        """Schedule only successful natural completions. Manual skips always advance."""
        if skipped:
            if self.mode != "queue":
                self.set_loop("off")
            return False
        if self.mode == "off":
            return False
        if self.mode == "queue":
            queue.append(item)
        else:
            queue.appendleft(item)
            if self.mode == "count":
                self.repeats -= 1
                if not self.repeats:
                    self.set_loop("off")
        return True
