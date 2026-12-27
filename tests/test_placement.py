"""Clips placed and moved on the timeline, by seconds and by frame number."""

import unittest

from uncheval_davinci_mcp_server import server
from fake_resolve import ResolveTest


class Placement(ResolveTest):
    def add(self, timeline, **position):
        """Place a clip on the empty timeline and return how far from the start it begins."""
        timeline.clear()
        answer = server.edit_add_clips(["A.mxf"], **position)
        self.assertTrue(answer["ok"], answer)
        self.assertEqual(answer["items"][0]["start_frame"], timeline.shots[0].start)
        return timeline.shots[0].start - timeline.start

    def move(self, timeline, **position):
        """Move that clip and return how far from the start it begins now."""
        answer = server.edit_move_clip(timeline.shots[0].uid, **position)
        self.assertTrue(answer["ok"], answer)
        self.assertEqual(answer["item"]["start_frame"], timeline.shots[0].start)
        return timeline.shots[0].start - timeline.start

    def assert_both(self, timeline, seconds, expected):
        self.assertEqual(self.add(timeline, position_sec=seconds), expected)
        self.move(timeline, position_sec=0)
        self.assertEqual(self.move(timeline, position_sec=seconds), expected)

    def test_59_94i_starts_with_a_whole_frame(self):
        timeline = self.timeline(59.94, drop=True, interlaced=True)
        self.assert_both(timeline, 0, 0)
        self.assert_both(timeline, 9, 540)  # 539.46 fields: number 539 is the second field of a frame
        self.assert_both(timeline, 280 / 59.94, 280)

    def test_59_94i_never_starts_on_the_second_field(self):
        timeline = self.timeline(59.94, drop=True, interlaced=True)
        for tenths in range(1, 1300):
            seconds = tenths / 10
            for start in (self.add(timeline, position_sec=seconds), self.move(timeline, position_sec=seconds)):
                self.assertEqual(start % 2, 0, f"{seconds} s")
                self.assertLess(abs(start - seconds * 59.94), 1.001, f"{seconds} s is nearer to another frame")

    def test_50i(self):
        timeline = self.timeline(50.0, interlaced=True)
        self.assert_both(timeline, 1, 50)
        self.assert_both(timeline, 0.3, 16)  # 7.5 frames round to frame 8

    def test_progressive_rates_use_every_number(self):
        for fps, drop, seconds, expected in (
            (59.94, True, 9, 539),  # unlike 59.94i
            (59.94, False, 9, 539),
            (50.0, False, 0.3, 15),
            (29.97, True, 0.1, 3),
            (23.976, False, 0.2, 5),
        ):
            with self.subTest(fps=fps, drop=drop):
                self.assert_both(self.timeline(fps, drop=drop), seconds, expected)

    def test_frame_numbers_are_used_as_they_are(self):
        timeline = self.timeline(59.94, drop=True, interlaced=True)
        self.assertEqual(self.add(timeline, record_frame=timeline.start + 539, position_sec=3), 539)
        self.assertEqual(self.move(timeline, start_frame=timeline.start + 541, position_sec=3), 541)

    def test_the_playhead_goes_to_the_first_frame_of_a_clip_placed_at_the_same_second(self):
        for fps, interlaced in ((29.97, False), (59.94, True), (59.94, False)):
            timeline = self.timeline(fps, drop=True, interlaced=interlaced)
            for tenths in range(0, 1300, 7):
                self.add(timeline, position_sec=tenths / 10)
                server.edit_playhead(offset_sec=tenths / 10)
                self.assertEqual(timeline.playhead, timeline.shots[0].start)


if __name__ == "__main__":
    unittest.main()
