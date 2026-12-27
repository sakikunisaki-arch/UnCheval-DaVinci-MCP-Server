"""Timecode arithmetic, and the playhead moved by seconds."""

import unittest

from uncheval_davinci_mcp_server import server
from uncheval_davinci_mcp_server.resolve_client import (
    frames_to_timecode,
    offset_frames_to_timecode,
    seconds_to_frames,
    timecode_to_frames,
)
from fake_resolve import ResolveTest


def every_timecode(nominal: int, dropped: int, minutes: int):
    """All timecodes that exist, written out one after the other."""
    for minute in range(minutes):
        for second in range(60):
            for frame in range(nominal):
                if not (dropped and minute % 10 and second == 0 and frame < dropped):
                    yield f"{minute // 60:02d}:{minute % 60:02d}:{second:02d}{';' if dropped else ':'}{frame:02d}"


class Arithmetic(unittest.TestCase):
    def test_drop_frame_agrees_with_a_list_of_all_timecodes(self):
        for nominal, dropped in ((30, 2), (60, 4)):
            for number, timecode in enumerate(every_timecode(nominal, dropped, minutes=71)):
                if frames_to_timecode(number, nominal, True) != timecode:
                    self.fail(f"frame {number} is {timecode}, not {frames_to_timecode(number, nominal, True)}")
                if timecode_to_frames(timecode, nominal, True) != number:
                    self.fail(f"{timecode} is frame {number}, not {timecode_to_frames(timecode, nominal, True)}")

    def test_minute_boundary(self):
        self.assertEqual(frames_to_timecode(1799, 30, True), "00:00:59;29")
        self.assertEqual(frames_to_timecode(1800, 30, True), "00:01:00;02")
        self.assertEqual(frames_to_timecode(3599, 60, True), "00:00:59;59")
        self.assertEqual(frames_to_timecode(3600, 60, True), "00:01:00;04")

    def test_ten_minute_boundary_skips_nothing(self):
        self.assertEqual(frames_to_timecode(17981, 30, True), "00:09:59;29")
        self.assertEqual(frames_to_timecode(17982, 30, True), "00:10:00;00")
        self.assertEqual(frames_to_timecode(35963, 60, True), "00:09:59;59")
        self.assertEqual(frames_to_timecode(35964, 60, True), "00:10:00;00")

    def test_numbers_that_resolve_reported_for_59_94i(self):
        for field, timecode in ((215784, "01:00:00;00"), (215784 + 280, "01:00:04;40"), (86400, "00:24:01;28")):
            self.assertEqual(frames_to_timecode(field, 60, True), timecode)
            self.assertEqual(timecode_to_frames(timecode, 60, True), field)

    def test_non_drop_frame_only_counts(self):
        for nominal in (24, 25, 30, 50, 60):
            self.assertEqual(frames_to_timecode(nominal * 60, nominal, False), "00:01:00:00")
            self.assertEqual(timecode_to_frames("01:00:00:00", nominal, False), nominal * 3600)

    def test_timecodes_that_do_not_exist_are_refused(self):
        for timecode, nominal, drop in (
            ("00:01:00;00", 30, True),
            ("00:01:00;01", 30, True),
            ("00:01:00;03", 60, True),
            ("00:00:00:30", 30, False),
            ("00:60:00:00", 30, False),
            ("00:00:60:00", 30, False),
            ("01:00:00", 30, False),
            ("", 30, False),
        ):
            with self.subTest(timecode), self.assertRaises(ValueError):
                timecode_to_frames(timecode, nominal, drop)
        self.assertEqual(timecode_to_frames("00:10:00;00", 30, True), 17982)

    def test_offset_from_the_start_of_the_timeline(self):
        self.assertEqual(offset_frames_to_timecode("01:00:00;00", 1800, 29.97), "01:01:00;02")
        self.assertEqual(offset_frames_to_timecode("00:59:50;00", 300, 29.97), "01:00:00;00")
        self.assertEqual(offset_frames_to_timecode("01:00:00:00", 1800, 29.97), "01:01:00:00")
        self.assertEqual(offset_frames_to_timecode("00:00:01:00", -100, 24.0), "00:00:00:00")


class Playhead(ResolveTest):
    def move(self, timeline, seconds):
        """Move the playhead and return the timecode, after checking that it went where it was sent."""
        answer = server.edit_playhead(offset_sec=seconds)
        self.assertTrue(answer["ok"], answer)
        self.assertEqual(answer["requested_timecode"], answer["current_timecode"])
        return answer["requested_timecode"]

    def test_29_97_drop_frame(self):
        timeline = self.timeline(29.97, drop=True)
        for seconds, timecode in (
            (0, "01:00:00;00"),
            (10, "01:00:10;00"),
            (60.06, "01:01:00;02"),
            (600, "01:10:00;00"),
            (1500, "01:24:59;29"),  # 25 minutes: 44 numbers skipped until here, 46 from the next frame on
            (1500 + 1 / 29.97, "01:25:00;02"),
        ):
            with self.subTest(seconds=seconds):
                self.assertEqual(self.move(timeline, seconds), timecode)
                self.assertEqual(timeline.playhead - timeline.start, round(seconds * 29.97))

    def test_59_94i_uses_the_numbers_of_resolve(self):
        timeline = self.timeline(59.94, drop=True, interlaced=True)
        for seconds, timecode in (
            (280 / 59.94, "01:00:04;40"),  # the pair that was read from Resolve: field 280 is 04;40
            (10, "01:00:10;00"),
            (60.06, "01:01:00;04"),
            (600, "01:10:00;00"),
            (1500, "01:24:59;58"),
            (1500 + 1 / 29.97, "01:25:00;04"),
        ):
            with self.subTest(seconds=seconds):
                self.assertEqual(self.move(timeline, seconds), timecode)

    def test_59_94i_always_lands_on_a_whole_frame_between_0_and_29(self):
        timeline = self.timeline(59.94, drop=True, interlaced=True)
        for step in range(0, 700):
            seconds = 595 + step / 100
            number = int(self.move(timeline, seconds)[-2:])
            self.assertEqual(number % 2, 0, f"{seconds} s ends on the second field of a frame")
            self.assertLessEqual(number // 2, 29)
            # The same picture as on a 29.97 timeline.
            self.assertEqual((timeline.playhead - timeline.start) // 2, seconds_to_frames(seconds, 29.97))

    def test_50i(self):
        timeline = self.timeline(50.0, interlaced=True)
        self.assertEqual(self.move(timeline, 1500.5), "01:25:00:24")  # 12.5 frames round to frame 12

    def test_progressive_rates_use_every_number(self):
        for fps, drop, frames, timecode in (
            (23.976, False, 241, "01:00:10:01"),
            (25.0, False, 251, "01:00:10:01"),
            (59.94, True, 603, "01:00:10;03"),  # an odd number, unlike 59.94i
            (59.94, False, 603, "01:00:10:03"),
        ):
            with self.subTest(fps=fps, drop=drop):
                self.assertEqual(self.move(self.timeline(fps, drop=drop), frames / fps), timecode)

    def test_a_position_from_the_overview_leads_back_to_the_same_frame(self):
        for fps, interlaced in ((29.97, False), (59.94, True)):
            timeline = self.timeline(fps, drop=True, interlaced=interlaced)
            for offset in range(0, 200_000, 1234):  # even, as cuts are on interlaced timelines
                self.move(timeline, round(offset / fps, 3))
                self.assertEqual(timeline.playhead - timeline.start, offset)

    def test_a_given_timecode_is_passed_on_unchanged(self):
        timeline = self.timeline(59.94, drop=True, interlaced=True)
        answer = server.edit_playhead(timecode="01:00:04;41")
        self.assertEqual(answer, {"ok": True, "requested_timecode": "01:00:04;41", "current_timecode": "01:00:04;41"})
        self.assertEqual(timeline.playhead - timeline.start, 281)

    def test_reading_the_position(self):
        self.timeline(29.97, drop=True)
        self.assertEqual(
            server.edit_playhead(),
            {"ok": True, "current_timecode": "01:00:00;00", "start_timecode": "01:00:00;00", "fps": 29.97},
        )


if __name__ == "__main__":
    unittest.main()
