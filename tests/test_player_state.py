from collections import deque
import unittest
from unittest.mock import patch

from player_state import Session, pause_clock, position, seconds, stamp


class PlayerStateTests(unittest.TestCase):
    def test_pause_freezes_and_resume_excludes_paused_time(self):
        track = dict(base_seek=30, clock=100, duration=240)
        with patch("player_state.time.monotonic", side_effect=[110, 170, 173]):
            pause_clock(track, True)
            self.assertEqual(position(track), 40)
            pause_clock(track, False)
            self.assertEqual(position(track), 43)

    def test_repeat_count_means_additional_plays(self):
        state, queue = Session(), deque()
        state.set_loop("2")
        for _ in range(3):
            state.finish("track", queue)
        self.assertEqual(list(queue), ["track", "track"])
        self.assertEqual(state.mode, "off")

    def test_section_validation_preserves_existing_mode(self):
        state = Session()
        state.set_loop("1:02:00 1:04:30", 6500)
        for invalid in ("0:01 0:03", "2:00 1:00", "0:00 2:00:00", "-1", "100"):
            with self.assertRaises(ValueError):
                state.set_loop(invalid, 6500)
        self.assertEqual(state.section, (3720, 3870))

    def test_long_sets_and_invalid_times(self):
        self.assertEqual(stamp(7322), "2:02:02")
        self.assertEqual(seconds("122:02"), 7322)
        for value in ("1:70", "a:b", "-2", "1:2:3:4"):
            with self.assertRaises(ValueError):
                seconds(value)

    def test_history_is_bounded(self):
        state = Session()
        for i in range(60):
            state.history.appendleft(i)
        self.assertEqual((len(state.history), state.history[0], state.history[-1]), (50, 59, 10))
