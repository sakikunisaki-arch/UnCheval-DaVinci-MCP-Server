"""Changes are made one at a time with a pause in between, since Resolve has crashed without one."""

import ast
import asyncio
import re
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from uncheval_davinci_mcp_server import server
from uncheval_davinci_mcp_server.resolve_client import ResolveClient
from fake_resolve import FakeClip, FakeProject, ResolveTest


class Pacing(ResolveTest):
    pause = ResolveClient.PAUSE

    def setUp(self):
        """A clock that only moves on while somebody sleeps."""
        self.now = 1000.0
        self.later = []  # what Resolve will have finished by then: (time, function)
        for name, stand_in in (("perf_counter", lambda: self.now), ("sleep", self.sleep)):
            patcher = mock.patch.object(time, name, stand_in)
            patcher.start()
            self.addCleanup(patcher.stop)

    def sleep(self, seconds):
        self.assertGreater(seconds, 0)
        self.now += seconds
        for due in [x for x in self.later if x[0] <= self.now]:
            self.later.remove(due)
            due[1]()

    def assert_paced(self, project, at_least):
        times = [at for _, at, *_ in project.calls]
        self.assertGreaterEqual(len(times), at_least)
        for (name, at, *_), following in zip(project.calls, times[1:]):
            self.assertGreaterEqual(round(following - at, 6), 0.3, name)

    def test_between_all_changes_of_all_edits(self):
        timeline = self.timeline(59.94, interlaced=True)
        for add in (("video", "titles"), ("audio", "music")):
            server.timeline_manage_track("add", add[0], name=add[1])
        item = server.edit_add_clips(["A.mxf"], source_start_frame=100, source_end_frame=200)["items"][0]["item_id"]
        for answer in (
            server.edit_move_clip(item, position_sec=5),
            server.edit_trim_clip(item, trim_start_sec=0.5, trim_end_sec=-0.5),
            server.edit_clip_properties(item, clip_color="Blue", fade_in_frames=10, enabled=False),
            server.edit_playhead(offset_sec=3),
            server.edit_delete_clips([item], ripple=True, delete_all_gaps=True),
        ):
            self.assertIn("ok", answer)
        self.assert_paced(timeline.project, at_least=14)

    def test_between_the_changes_of_a_new_timeline(self):
        """This one also puts project settings back and removes a temporary timeline."""
        project = self.open(FakeProject())
        answer = server.timeline_create("New", ["A.mxf"], fps=29.97, width=1920, height=1080, scan_type="interlaced")
        self.assertTrue(answer["ok"], answer)
        project.spoil = lambda timeline: timeline.freeze(timelineFrameRate=50.0)
        self.assertFalse(
            server.timeline_create("Other", fps=29.97, width=1920, height=1080, scan_type="interlaced")["ok"]
        )
        self.assert_paced(project, at_least=12)

    def test_reading_waits_until_the_last_change_is_done(self):
        timeline = self.timeline(29.97)
        read_at = []
        timeline.GetEndFrame = lambda: read_at.append(self.now) or timeline.start
        server.edit_playhead(offset_sec=1)
        changed_at = self.now
        self.assertTrue(server.timeline_get_overview()["ok"])
        self.assertGreaterEqual(round(read_at[0] - changed_at, 6), 0.3)

    def test_sound_files_are_read_when_the_new_timeline_is_really_open(self):
        """Resolve tells their length in the rate of the timeline that is open."""
        project = self.open(FakeProject(fps=29.97))
        sound = FakeClip("voice.wav", 29.97, 300, picture=False)
        project.pool.root.clips, read_at, properties = [sound], [], sound.GetClipProperty
        sound.GetClipProperty = lambda: read_at.append(self.now) or properties()
        self.assertTrue(server.timeline_create("New", ["voice.wav"], fps=59.94)["ok"])
        placed = next(at for name, at, *_ in project.calls if name == "AppendToTimeline")
        opened = max(at for name, at, *_ in project.calls if name == "SetCurrentTimeline" and at < placed)
        self.assertGreaterEqual(round(read_at[-1] - opened, 6), 0.3)

    def test_no_pause_that_is_not_needed(self):
        self.timeline(29.97)
        server.timeline_get_overview()
        server.edit_playhead(offset_sec=1)
        self.assertEqual(self.now, 1000.0)
        self.now += 5
        server.edit_playhead(offset_sec=2)
        self.assertEqual(self.now, 1005.0)

    def test_a_change_that_takes_long_or_fails(self):
        """The pause begins when Resolve has answered, whatever the answer is."""
        timeline = self.timeline(29.97)

        def slow(*args):
            timeline.project.touch("AddTrack")
            self.now += 2
            raise RuntimeError("lost")

        timeline.AddTrack = slow
        self.assertEqual(server.timeline_manage_track("add", "video")["error"], "lost")
        server.edit_playhead(offset_sec=1)
        self.assertEqual([round(at, 6) for _, at, *_ in timeline.project.calls], [1000.0, 1002.3])

    def test_a_result_that_comes_late(self):
        for delay, comes in ((0.2, True), (0.8, True), (5, False)):
            with self.subTest(delay=delay):
                timeline = self.timeline(29.97)
                picture, _ = timeline.put_pair(0, 100)
                move = picture.SetPosition

                def later(*args, move=move, delay=delay, project=timeline.project):
                    project.touch("SetPosition")
                    self.later.append((self.now + delay, lambda: (setattr(project, "paced", True), move(*args))))
                    return True

                picture.SetPosition = later
                self.assertIs(server.edit_move_clip(picture.uid, position_sec=1)["ok"], comes)

    def test_what_else_has_changed_is_read_after_the_pause(self):
        """The clip itself is there at once, but the one below it is only cut a moment later."""
        timeline = self.timeline(29.97)
        picture, _ = timeline.put_pair(0, 100)
        below = timeline.put("video", 200, 300, name="below")
        move = picture.SetPosition

        def cut_late(*args):
            answer = move(*args)
            goal, below.end = below.end, timeline.start + 300
            self.later.append((self.now + 0.2, lambda: setattr(below, "end", goal)))
            return answer

        picture.SetPosition = cut_late
        answer = server.edit_move_clip(picture.uid, start_frame=timeline.start + 250)
        self.assertIn("'below' on video 1", " ".join(answer["warnings"]))


class RealClock(ResolveTest):
    pause = ResolveClient.PAUSE

    def test_as_long_as_it_should_be(self):
        """To the millisecond. The usual clock is too coarse for this on Windows."""
        timeline = self.timeline(29.97)
        for _ in range(4):
            server.timeline_manage_track("add", "video")
        times = [at for _, at, *_ in timeline.project.calls]
        self.assertGreaterEqual(min(b - a for a, b in zip(times, times[1:])), 0.299)


class SideBySide(ResolveTest):
    def test_calls_at_the_same_time_run_one_after_the_other(self):
        """As a client makes them. The server hands each one to a thread of its own."""
        timeline = self.timeline(29.97)
        inside, most, threads = [], [], set()
        read, add = timeline.GetTrackCount, timeline.AddTrack

        def slowly(call):
            def inner(*args):
                inside.append(1)
                most.append(len(inside))
                threads.add(threading.get_ident())
                time.sleep(0.005)
                inside.pop()
                return call(*args)

            return inner

        timeline.GetTrackCount, timeline.AddTrack = slowly(read), slowly(add)

        async def client():
            add = "timeline_manage_track", {"action": "add", "track_type": "video"}
            look = "timeline_get_overview", {}
            return await asyncio.gather(*(server.mcp.call_tool(*call) for call in (add, look, add, look, add, add)))

        self.assertEqual(len(asyncio.run(client())), 6)
        self.assertEqual((len(timeline.tracks["video"]), max(most)), (5, 1))
        self.assertGreater(len(threads), 1, "otherwise this shows nothing")


class NoWayAround(unittest.TestCase):
    def test_no_change_is_made_directly(self):
        """The code may name such a function, to hand it to ResolveClient.change, but not call it."""
        changes = re.compile(
            "(Add|Append|Apply|Clear|Copy|Create|Delete|Import|Insert|Link|Load|Move|Open|Refresh|Relink|Rename"
            "|Replace|Ripple|Save|Set|Unlink|Update)[A-Z]"
        )
        files = list(Path(server.__file__).parent.glob("*.py"))
        self.assertGreater(len(files), 3)
        for path in files:
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Call):
                    called = [node.func.attr] if isinstance(node.func, ast.Attribute) else []
                    if isinstance(node.func, ast.Name) and node.func.id == "safe_call":
                        called.append(getattr(node.args[1], "value", ""))
                    self.assertEqual([name for name in called if changes.match(name)], [], f"{path.name}:{node.lineno}")


if __name__ == "__main__":
    unittest.main()
