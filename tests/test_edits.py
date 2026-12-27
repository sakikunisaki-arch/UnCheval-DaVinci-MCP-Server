"""Placing, moving, trimming and deleting: what is refused, what is done, and what is told about it.

A layout such as {"V1": [(0, 100)], "A1": [(0, 100)]} counts from the start of the timeline. On an
interlaced timeline it counts fields, two for each frame.
"""

import math
import random
import re
import unittest
from fractions import Fraction

from uncheval_davinci_mcp_server import server
from fake_resolve import FakeClip, FakeProject, ResolveTest, exact


class EditCase(ResolveTest):
    def done(self, answer, *warnings):
        """It did what was asked. Each of these texts is in a warning of its own, and there are no others."""
        self.assertTrue(answer["ok"], answer)
        self.assertNotIn("error", answer)
        told = answer.get("warnings", [])
        self.assertEqual(len(told), len(warnings), told)
        for text, warning in zip(warnings, told):
            self.assertIn(text, warning)
        return answer

    def failed(self, answer, *words):
        """It was tried and came out differently."""
        self.assertIs(answer["ok"], False, answer)
        self.assertNotIn("error_type", answer)
        for text in words:
            self.assertIn(text, answer["error"])
        return answer

    def refused(self, timeline, call, *words):
        """It says no and why, without having touched anything."""
        calls, layout = len(timeline.project.calls), timeline.layout
        answer = call()
        self.assertEqual((answer["ok"], answer.get("error_type")), (False, "ValueError"), answer)
        for text in words:
            self.assertIn(text, answer["error"])
        self.assertNotIn("uncertain", answer)
        self.assertEqual((timeline.project.calls[calls:], timeline.layout), ([], layout))
        return answer["error"]

    def calls(self, timeline):
        """The changes that were made in Resolve, by name."""
        return [name for name, *_ in timeline.project.calls]


class Placing(EditCase):
    """Material: A.mxf has 3000 frames in the rate of the timeline, and one stereo sound."""

    def add(self, *clips, first=0, last=50, **args):
        return server.edit_add_clips(list(clips) or ["A.mxf"], source_start_frame=first, source_end_frame=last, **args)

    def material(self, timeline, *args, **more):
        clip = FakeClip(*args, **more)
        timeline.project.pool.root.clips.append(clip)
        return clip

    # -- where it goes --------------------------------------------------------------------------
    def test_without_a_position_it_goes_behind_the_last_clip_of_its_tracks(self):
        timeline = self.timeline(29.97)
        timeline.put_pair(0, 100)
        timeline.put("audio", 150, 160)
        self.done(self.add())
        self.assertEqual(timeline.layout, {"V1": [(0, 100), (160, 210)], "A1": [(0, 100), (150, 160), (160, 210)]})
        self.done(self.add(media_type="audio"))
        self.done(self.add(media_type="video"))
        self.assertEqual((timeline.layout["V1"][-1], timeline.layout["A1"][-1]), ((210, 260), (210, 260)))

    def test_on_an_empty_track_it_goes_behind_everything_else(self):
        timeline = self.timeline(29.97)
        timeline.put_pair(0, 100)
        timeline._add_track("video")
        self.done(self.add(track_index=2, media_type="video"))
        self.assertEqual(timeline.layout["V2"], [(100, 150)])

    def test_behind_a_sound_that_ends_between_two_fields(self):
        """The picture begins with a whole frame all the same."""
        timeline = self.timeline(59.94, interlaced=True)
        timeline.put("audio", 0, 101)
        self.done(self.add())
        self.assertEqual(timeline.layout, {"V1": [(102, 202)], "A1": [(0, 101), (102, 202)]})

    def test_a_transition_takes_no_room(self):
        timeline = self.timeline(29.97)
        timeline.put_pair(0, 100)
        timeline.put("transition", 92, 108)
        self.done(self.add())
        self.assertEqual(timeline.layout["V1"], [(0, 100), (100, 150)])

    def test_several_clips_into_a_gap(self):
        """Resolve would send the second one behind the last clip of the track."""
        timeline = self.timeline(29.97)
        self.material(timeline, "B.mxf", 29.97, 3000)
        timeline.put_pair(0, 100)
        timeline.put_pair(200, 300)
        answer = self.done(self.add("A.mxf", "B.mxf", position_sec=100 / 29.97))
        self.assertEqual(timeline.layout["V1"], [(0, 100), (100, 150), (150, 200), (200, 300)])
        self.assertEqual(timeline.layout["A1"], timeline.layout["V1"])
        self.assertEqual((answer["added_count"], [i["name"] for i in answer["items"]]), (2, ["A.mxf", "B.mxf"]))
        self.assertEqual(self.calls(timeline), ["AppendToTimeline"])

    def test_clips_of_another_rate_follow_each_other_without_a_gap(self):
        """33 frames at 23.976 fps are 82.5 at 59.94, and only Resolve knows which way it rounds."""
        for interlaced in (False, True):
            for rounding, length in ((math.floor, 82), (math.ceil, 84 if interlaced else 83)):
                with self.subTest(interlaced=interlaced, rounding=rounding.__name__):
                    timeline = self.timeline(59.94, interlaced=interlaced)
                    timeline.project.rounding = rounding
                    self.material(timeline, "film.mov", 23.976, 3000)
                    self.done(self.add("film.mov", "film.mov", last=33, record_frame=timeline.start))
                    self.assertEqual(timeline.layout["V1"], [(0, length), (length, 2 * length)])

    def sound(self, seconds, fps, drop="0", interlaced="0", project=24.0):
        """A timeline with settings of its own, and a sound file, which has the rate of the project."""
        timeline = self.open(FakeProject(fps=project)).add(
            "cut",
            timelineFrameRate=fps,
            timelineDropFrameTimecode=drop,
            timelineInterlaceProcessing=interlaced,
        )
        frames = Fraction(seconds) * exact(project)
        return timeline, self.material(timeline, "voice.wav", project, frames, picture=False)

    def test_a_sound_file_as_it_was_measured(self):
        """Ten seconds of sound in a project at 24 fps, and the second and third of them, on timelines of other rates."""
        for fps, drop, interlaced, shown, *lengths in (
            (24.0, "0", "0", "00:00:10:00", 240, 48),
            (23.976, "0", "0", "00:00:09:23", 239, 47),
            (29.97, "1", "0", "00:00:09;29", 299, 59),
            (59.94, "1", "1", "00:00:09;59", 599, 119),
            (50.0, "0", "1", "00:00:10:00", 500, 100),
            (59.94, "1", "0", "00:00:09;59", 599, 119),
        ):
            with self.subTest(fps=fps, interlaced=interlaced):
                timeline, tone = self.sound(10, fps, drop, interlaced)
                self.done(self.add("voice.wav", first=None, last=None, record_frame=timeline.start))
                self.assertEqual(tone.GetClipProperty()["Duration"], shown)
                self.done(self.add("voice.wav", first=24, last=72, record_frame=timeline.start + 1000))
                self.assertEqual([end - start for start, end in timeline.layout["A1"]], lengths)

    def test_sound_files_of_any_length(self):
        """What Resolve says about them in the rate of the open timeline is something else in that of the project."""
        for project, fps, drop, interlaced in (
            (29.97, 59.94, "1", "1"), (24.0, 59.94, "1", "0"), (59.94, 23.976, "0", "0"), (24.0, 50.0, "0", "1"), (60.0, 24.0, "0", "0")
        ):
            for hundredths in (*range(1000, 1200, 7), 18530, 62017):  # and some minutes, for drop-frame timecode
                with self.subTest(project=project, fps=fps, interlaced=interlaced, hundredths=hundredths):
                    timeline, _ = self.sound(Fraction(hundredths, 100), fps, drop, interlaced, project)
                    self.done(self.add("voice.wav", first=None, last=None))
                    self.assertEqual(timeline.layout["A1"], [(0, int(Fraction(hundredths, 100) * timeline.rate))])

    def test_a_sound_file_that_just_fits(self):
        """10.2 seconds are 611 fields. That goes for the room, and for the part that can be asked for."""
        timeline, _ = self.sound(Fraction("10.2"), 59.94, "1", "1", 29.97)
        timeline.put("audio", 610, 700)
        whole = {"first": None, "last": None, "record_frame": timeline.start}
        self.refused(timeline, lambda: self.add("voice.wav", **whole), "room for 610 fields")
        timeline.clear()
        timeline.put("audio", 611, 700)
        self.done(self.add("voice.wav", **whole))
        self.assertEqual(timeline.layout["A1"], [(0, 611), (611, 700)])
        self.done(self.add("voice.wav", first=300, last=305))  # 305.69 frames at the rate of the project
        self.refused(timeline, lambda: self.add("voice.wav", first=300, last=307), "which has the frames 0 to 305")
        timeline, _ = self.sound(10, 59.94, "1")
        timeline.put("audio", 119, 200)
        self.done(self.add("voice.wav", first=24, last=72, record_frame=timeline.start))
        self.assertEqual(timeline.layout["A1"], [(0, 119), (119, 200)])

    def test_a_picture_that_tells_no_number_of_frames(self):
        """None has been seen so far. Its length is taken to be in its own rate."""
        timeline = self.timeline(59.94, interlaced=True)
        clip = self.material(timeline, "comp", 29.97, 315)
        properties = {**clip.GetClipProperty(), "Frames": ""}
        clip.GetClipProperty = lambda: properties
        self.done(self.add("comp", first=None, last=None))
        self.assertEqual(timeline.layout["V1"], [(0, 630)])
        self.refused(timeline, lambda: self.add("comp", last=316), "which has the frames 0 to 315")

    def test_a_sound_file_that_comes_out_shorter(self):
        timeline, _ = self.sound(Fraction("10.2"), 59.94, "1", "1", 29.97)
        timeline.project.rounding = lambda length: math.floor(length) - 3
        self.failed(self.add("voice.wav", first=None, last=None), "Not placed as asked", "'voice.wav' on audio 1")

    def test_sound_files_that_end_within_a_frame(self):
        """The next clip goes to where the sound really ends."""
        timeline = self.timeline(24)
        timeline.project.rounding = lambda length: math.floor(length) - 1
        self.material(timeline, "voice.wav", 24.0, 240, picture=False)
        self.done(self.add("voice.wav", "voice.wav", first=None, last=None))
        self.assertEqual(timeline.layout["A1"], [(0, 239), (239, 478)])
        timeline = self.timeline(59.94, interlaced=True)
        self.material(timeline, "voice.wav", 24.0, 40, picture=False)  # 99.9 fields
        self.done(self.add("voice.wav", "voice.wav", first=None, last=None))
        self.assertEqual(timeline.layout["A1"], [(0, 99), (100, 199)])

    def test_the_used_part_of_the_material(self):
        timeline = self.timeline(59.94, interlaced=True)
        for first, last, source, length in (
            (100, 200, 100, 200), (None, 40, 0, 80), (2990, None, 2990, 20), (None, None, 0, 6000)
        ):
            with self.subTest(first=first, last=last):
                timeline.clear()
                self.done(self.add(first=first, last=last))
                self.assertEqual((timeline.shots[0].source, timeline.layout["V1"]), (source, [(0, length)]))

    # -- no room --------------------------------------------------------------------------------
    def test_nothing_is_overwritten(self):
        timeline = self.timeline(29.97)
        timeline.put_pair(100, 200)
        self.refused(
            timeline,
            lambda: self.add(position_sec=150 / 29.97),
            "'A.mxf' on video 1 (3.337-6.673 s)",
            "does not overwrite",
        )
        error = self.refused(timeline, lambda: self.add(position_sec=80 / 29.97), "room for 20 frames (0.667 s)")
        self.assertNotIn("media_type", error)
        self.done(self.add(position_sec=50 / 29.97))
        self.done(self.add(position_sec=200 / 29.97))
        self.assertEqual(timeline.layout["V1"], [(50, 100), (100, 200), (200, 250)])

    def test_all_clips_need_room(self):
        timeline = self.timeline(29.97)
        timeline.put_pair(80, 200)
        self.refused(
            timeline,
            lambda: self.add("A.mxf", "A.mxf", record_frame=timeline.start),
            "'A.mxf' needs 1.668-3.337 s",
            "room for 30 frames",
        )

    def test_every_sound_needs_room(self):
        timeline = self.timeline(29.97)
        self.material(timeline, "two mono.mxf", 29.97, 3000, ("mono", "mono"))
        timeline._add_track("audio", "mono")
        music = timeline.put("audio", 30, 400, track=2, name="music")
        at = {"record_frame": timeline.start}
        self.refused(timeline, lambda: self.add("two mono.mxf", **at), "'music' on audio 2", "or media_type='video'")
        self.done(self.add("two mono.mxf", **at, media_type="video"))
        self.assertEqual((timeline.layout["V1"], music.start), ([(0, 50)], timeline.start + 30))

    # -- tracks ---------------------------------------------------------------------------------
    def test_a_track_that_does_not_exist(self):
        timeline = self.timeline(29.97)
        self.refused(
            timeline,
            lambda: self.add(track_index=2),
            "There is no video track 2, the timeline has 1",
            "timeline_manage_track",
        )
        timeline._add_track("video")
        self.refused(timeline, lambda: self.add(track_index=2), "There is no audio track 2")
        self.refused(timeline, lambda: self.add(track_index=0), "There is no video track 0")
        self.done(self.add(track_index=2, media_type="video"))

    def test_audio_tracks_that_resolve_adds(self):
        timeline = self.timeline(29.97)
        self.material(timeline, "two mono.mxf", 29.97, 3000, ("mono", "mono"))
        self.done(self.add("two mono.mxf"))
        self.assertEqual(timeline.layout, {"V1": [(0, 50)], "A1": [(0, 50)], "A2": [(0, 50)]})

    def test_an_added_track_that_stays_empty(self):
        """This was seen once: two mono sounds on a timeline with a single stereo track."""
        timeline = self.timeline(29.97)
        self.material(timeline, "two mono.mxf", 29.97, 3000, ("mono", "mono"))
        timeline.project.leaves_new_tracks_empty = True
        self.done(self.add("two mono.mxf"), "Sound is missing on audio 2, which did not exist before")
        self.done(self.add("two mono.mxf"))  # now it does exist
        self.assertEqual(timeline.layout["A2"], [(50, 100)])

    def test_a_locked_track(self):
        """Resolve would place the picture alone, or nothing at all, and call it a success."""
        timeline = self.timeline(29.97)
        timeline.lock("audio")
        self.refused(timeline, self.add, "Locked: audio 1", "Ask the user")
        self.done(self.add(media_type="video"))

    # -- what goes together -----------------------------------------------------------------------
    def test_frame_rates(self):
        for fps, interlaced, clip, goes in (
            (59.94, True, 29.97, True),
            (59.94, True, 59.94, True),
            (59.94, True, 23.976, True),
            (59.94, True, 24, False),
            (59.94, True, 30, False),
            (59.94, True, 60, False),
            (59.94, True, 25, True),
            (59.94, True, 50, True),
            (50, True, 29.97, False),
            (50, True, 24, True),
            (24, False, 23.976, False),
            (24, False, 59.94, False),
            (24, False, 30, True),
            (23.976, False, 24, False),
            (30, False, 29.97, False),
            (24, False, 27.43, True),  # the average rate of a phone belongs to no family
            (29.97, False, 27.43, True),
        ):
            with self.subTest(timeline=fps, clip=clip):
                timeline = self.timeline(fps, interlaced=interlaced)
                self.material(timeline, "B.mov", clip, 3000)
                if goes:
                    self.done(self.add("B.mov"))
                else:
                    self.refused(
                        timeline,
                        lambda: self.add("A.mxf", "B.mov"),
                        f"'B.mov' runs at {clip:g} fps",
                        f"timeline at {fps:g} fps",
                    )

    def test_stills_and_sound_files_have_no_rate(self):
        timeline = self.timeline(59.94, interlaced=True)
        self.material(timeline, "logo.png", 24.0, 1, ())
        self.material(timeline, "voice.wav", 24.0, 240, picture=False)
        self.done(self.add("logo.png", first=None, last=None))
        self.done(self.add("voice.wav", first=None, last=None, record_frame=timeline.start))
        self.assertEqual(timeline.layout["V1"], [(0, 240)])
        self.assertEqual(timeline.layout["A1"][0][0], 0)

    def test_a_still_that_resolve_cuts_off(self):
        """Its length is a preference in Resolve that scripts cannot read."""
        timeline = self.timeline(29.97)
        self.material(timeline, "logo.png", 24.0, 1, ())
        timeline.put("video", 300, 400, name="next")
        still = {"first": None, "last": None}
        self.done(self.add("logo.png", **still, record_frame=timeline.start))
        self.done(
            self.add("logo.png", **still, record_frame=timeline.start + 200),
            "Ends where the next clip begins, it may have been cut",
        )
        self.assertEqual(timeline.layout["V1"], [(0, 120), (200, 300), (300, 400)])
        self.refused(
            timeline,
            lambda: self.add("logo.png", "logo.png", **still, record_frame=timeline.start + 130),
            "Place the clips one at a time",
        )
        self.done(self.add("logo.png", "logo.png", **still))
        self.assertEqual(timeline.layout["V1"][-2:], [(400, 520), (520, 640)])

    def test_a_timeline_as_material(self):
        """It is listed with the length that it has as a timeline, in fields if it is interlaced."""
        timeline = self.timeline(59.94, interlaced=True)
        self.material(timeline, "part 1", 59.94, 1800).GetAudioMapping = lambda: ""
        self.done(self.add("part 1", "part 1", first=None, last=None))
        self.assertEqual(timeline.layout, {"V1": [(0, 1800), (1800, 3600)], "A1": [(0, 1800), (1800, 3600)]})

    def test_in_and_out_points(self):
        """Without a range Resolve goes by them. The length is left to it."""
        timeline = self.timeline(29.97)
        self.material(timeline, "marked.mxf", 29.97, 3000).marks = dict.fromkeys(("video", "audio"), {"in": 100, "out": 699})
        timeline.put_pair(500, 600)
        at = {"record_frame": timeline.start}
        self.refused(timeline, lambda: self.add("marked.mxf", last=501, **at), "there is room for 500 frames")
        self.done(self.add("marked.mxf", first=None, last=None, **at), "it may have been cut there")
        self.done(self.add("marked.mxf", first=None, last=None))
        self.assertEqual(timeline.layout["V1"], [(0, 500), (500, 600), (600, 1200)])
        self.assertEqual([x.source for x in timeline.tracks["audio"][0]], [100, 1000, 100])

    def test_points_that_put_picture_and_sound_apart(self):
        """The two keep the distance of their In points, so one of them would begin later than asked for."""
        picture, sound = {"in": 100, "out": 219}, {"in": 300, "out": 359}
        for marks, said, lengths in (
            ({"video": picture}, "its picture (frames 100 to 220) than for its sound (frames 0 to 3000)", (120, 3000)),
            ({"audio": sound}, "its picture (frames 0 to 3000) than for its sound (frames 300 to 360)", (3000, 60)),
            ({"video": picture, "audio": sound}, "(frames 100 to 220) than for its sound (frames 300 to 360)", (120, 60)),
        ):
            with self.subTest(marks=marks):
                timeline = self.timeline(59.94)
                self.material(timeline, "B.mxf", 59.94, 50)
                timeline.project.pool.root.clips[0].marks = marks
                for clips in (["A.mxf"], ["B.mxf", "A.mxf"]):
                    self.refused(timeline, lambda: self.add(*clips, first=None, last=None), said, "Nothing was placed")
                for kind in ("video", "audio"):
                    self.done(self.add(first=None, last=None, media_type=kind, record_frame=timeline.start))
                self.assertEqual(timeline.layout, {"V1": [(0, lengths[0])], "A1": [(0, lengths[1])]})
                self.done(self.add(first=2990, last=None))
                self.done(self.add(first=None, last=10))
                at = max(lengths)
                self.assertEqual([timeline.layout[track][1:] for track in ("V1", "A1")], [[(at, at + 10), (at + 10, at + 20)]] * 2)

    def test_points_that_keep_picture_and_sound_together(self):
        """That needs the same beginning, or that there is only one of the two."""
        points = {"in": 100, "out": 219}
        nested = FakeClip("nested", 59.94, 3000, ())
        nested.channels = ""  # Resolve does not tell whether it has any sound
        for clip, marks, layout in (
            (FakeClip("both", 59.94, 3000), {"video": points, "audio": points}, {"V1": [(0, 120)], "A1": [(0, 120)]}),
            (FakeClip("longer", 59.94, 3000), {"video": points, "audio": {"in": 100, "out": 300}}, {"V1": [(0, 120)], "A1": [(0, 201)]}),
            (FakeClip("from 0", 59.94, 3000), {"video": {"in": 0, "out": 2999}}, {"V1": [(0, 3000)], "A1": [(0, 3000)]}),
            (FakeClip("silent", 59.94, 3000, ()), {"video": points}, {"V1": [(0, 120)], "A1": []}),
            (nested, {"video": points}, {"V1": [(0, 120)], "A1": []}),
            (FakeClip("a sound", 59.94, 3000, picture=False), {"audio": points}, {"V1": [], "A1": [(0, 120)]}),
        ):
            with self.subTest(clip.name):
                timeline = self.timeline(59.94)
                clip.marks = marks
                timeline.project.pool.root.clips.append(clip)
                self.done(self.add(clip.name, first=None, last=None))
                self.assertEqual(timeline.layout, layout)

    def test_points_of_what_the_clip_does_not_have(self):
        """Resolve does not list them. If it did, they would not count."""
        for kind, more in (("video", {"sounds": ()}), ("audio", {"picture": False})):
            with self.subTest(kind):
                timeline = self.timeline(59.94)
                clip = self.material(timeline, "only one", 59.94, 3000, **more)
                clip.GetMarkInOut = lambda: {"video": {}, "audio": {}, kind: {"in": 100, "out": 219}}
                self.done(self.add("only one", first=None, last=None))

    def test_parts_that_do_not_exist(self):
        timeline = self.timeline(29.97)
        for first, last in ((0, 3001), (3000, None), (-1, 50), (200, 100), (100, 100)):
            with self.subTest(first=first, last=last):
                self.refused(
                    timeline, lambda: self.add(first=first, last=last), "'A.mxf', which has the frames 0 to 3000"
                )

    def test_a_clip_without_the_wanted_kind(self):
        timeline = self.timeline(29.97)
        self.material(timeline, "voice.wav", 24.0, 240, picture=False)
        self.material(timeline, "silent.mov", 29.97, 240, ())
        self.refused(timeline, lambda: self.add("voice.wav", media_type="video"), "'voice.wav' has no picture")
        self.refused(timeline, lambda: self.add("silent.mov", media_type="audio"), "'silent.mov' has no sound")
        self.done(self.add("silent.mov"))
        self.assertEqual(timeline.layout, {"V1": [(0, 50)], "A1": []})

    def test_a_position_before_the_timeline(self):
        timeline = self.timeline(29.97)
        self.refused(
            timeline,
            lambda: self.add(record_frame=100),
            f"Frame 100 is before the start of the timeline (frame {timeline.start})",
        )

    def test_a_subtitle_file_is_left_to_resolve(self):
        timeline = self.timeline(29.97)
        self.material(timeline, "subtitles.srt", 24.0, 0, (), picture=False)
        self.assertEqual(self.done(self.add("subtitles.srt", first=None, last=None))["added_count"], 1)
        self.assertEqual(timeline.layout["S1"], [(0, 48)])
        timeline.project.pool._place = lambda timeline, infos: [None]
        self.failed(self.add("subtitles.srt", first=None, last=None), "Resolve placed nothing")

    # -- read back -------------------------------------------------------------------------------
    def test_a_result_that_is_not_what_was_asked_for(self):
        timeline = self.timeline(29.97)
        timeline.project.rounding = lambda length: math.floor(length) - 3
        self.failed(
            self.add(), "Not placed as asked, from 0.0 s on video 1, audio 1", "'A.mxf' on video 1 (0.0-1.568 s)"
        )
        timeline.project.pool._place = lambda timeline, infos: [None]
        self.failed(self.add(), "New on the timeline: nothing")
        timeline.project.pool._place = lambda timeline, infos: None
        self.failed(self.add("A.mxf", "A.mxf"), "New on the timeline: nothing")

    def test_no_further_clip_after_one_that_was_not_placed(self):
        timeline = self.timeline(59.94)
        self.material(timeline, "film.mov", 23.976, 3000)
        timeline.project.pool._place = lambda timeline, infos: [None]
        self.failed(self.add("film.mov", "film.mov"), "New on the timeline: nothing")
        self.assertEqual(self.calls(timeline), ["AppendToTimeline"])


class Safety(EditCase):
    def test_failed_readback_stops_before_closing_gaps(self):
        timeline = self.timeline(29.97)
        shot, _ = timeline.put_pair(10, 20)
        read = timeline.GetItemListInTrack

        def duplicate(kind, index):
            items = read(kind, index)
            return items * 2 if items and timeline.project.calls else items

        timeline.GetItemListInTrack = duplicate
        answer = server.edit_delete_clips([shot.uid], delete_all_gaps=True)
        self.assertEqual((answer["ok"], answer["uncertain"]), (False, True))
        self.assertEqual(self.calls(timeline), ["DeleteClips"])

    def test_unreadable_lock_on_other_track_prevents_ripple(self):
        timeline = self.timeline(29.97)
        shot, sound = timeline.put_pair(10, 20)
        timeline._add_track("audio")
        timeline.put("audio", 30, 50, track=2)

        def unreadable(kind, index):
            if index == 2:
                raise RuntimeError("offline")
            return False

        timeline.GetIsTrackLocked = unreadable
        self.refused(timeline, lambda: server.edit_delete_clips([shot.uid], ripple=True), "lock", "audio 2")
        self.refused(timeline, lambda: server.edit_ripple_delete_silence(sound.uid), "lock", "audio 2")

    def test_speed_refuses_the_entire_request_before_writing(self):
        timeline = self.timeline(29.97)
        picture, _ = timeline.put_pair(0, 100)
        picture.SetProperties = lambda props: timeline.project.touch("SetProperties") or True
        for args in ({"speed_percent": 0}, {"speed_percent": 50, "zoom_x": 2}, {"ripple_on_speed": True}):
            self.refused(timeline, lambda: server.edit_clip_properties(picture.uid, **args), "Speed changes")
        self.done(server.edit_clip_properties(picture.uid, zoom_x=2, ripple_on_speed=False))
        self.assertEqual(self.calls(timeline), ["SetProperties"])

    def test_silence_respects_locks_on_the_target_and_links(self):
        for kind in ("audio", "video"):
            timeline = self.timeline(29.97)
            _, sound = timeline.put_pair(0, 100)
            timeline.lock(kind)
            self.refused(timeline, lambda: server.edit_ripple_delete_silence(sound.uid), f"Locked: {kind} 1")

    def test_silence_checks_the_result_on_other_tracks(self):
        timeline = self.timeline(29.97)
        _, sound = timeline.put_pair(0, 100)
        other = timeline.put("video", 100, 200, name="next")
        timeline._add_track("audio")
        timeline.put("audio", 0, 250, track=2)
        timeline.lock("audio", 2)

        def ripple(options):
            timeline.project.touch("RippleDeleteSilence")
            sound.end -= 10
            other.end -= 10
            return True

        sound.RippleDeleteSilence = ripple
        self.done(server.edit_ripple_delete_silence(sound.uid), "'next' on video 1", "locked tracks: audio 2", "Linked clips")
        sound.RippleDeleteSilence = lambda options: True
        self.done(server.edit_ripple_delete_silence(sound.uid), "No change")
        sound.RippleDeleteSilence = lambda options: False
        self.failed(server.edit_ripple_delete_silence(sound.uid), "reported failure")


class Moving(EditCase):
    def test_failed_readback_retries_only_the_read(self):
        for failures in (1, 2, 3):
            with self.subTest(failures=failures):
                timeline = self.timeline(29.97)
                shot = timeline.put("video", 0, 10)
                read = timeline.GetItemListInTrack
                attempts = 0

                def flaky(kind, index):
                    nonlocal attempts
                    if timeline.project.calls:
                        attempts += 1
                        if attempts <= failures:
                            raise RuntimeError("Resolve busy")
                    return read(kind, index)

                timeline.GetItemListInTrack = flaky
                answer = self.move(shot, 100)
                self.assertEqual(self.calls(timeline), ["SetPosition"])
                self.assertEqual(timeline.layout["V1"], [(100, 110)])
                self.assertEqual(attempts, min(3, failures + 1))
                if failures < 3:
                    self.done(answer)
                else:
                    self.assertFalse(answer["ok"])
                    self.assertIs(answer["uncertain"], True)
                    self.assertNotEqual(answer.get("error_type"), "ValueError")
                    self.assertIn("Resolve", answer["error"])

    def test_unknown_lock_blocks_the_move_before_writing(self):
        timeline = self.timeline(29.97)
        picture, _ = timeline.put_pair(0, 10)
        timeline.GetIsTrackLocked = lambda kind, index: None if kind == "audio" else False
        self.refused(timeline, lambda: self.move(picture, 100), "lock", "audio 1")

    def test_move_subframe_audio_to_an_exact_fit(self):
        timeline = self.timeline(29.97)
        sound = timeline.put("audio", 10.5, 20.5)
        timeline.put("audio", 110, 120, name="next")
        self.refused(timeline, lambda: self.move(sound, 101), "next")
        self.done(self.move(sound, 100))
        self.assertEqual(timeline.layout["A1"], [(100, 110), (110, 120)])

    def test_subframe_audio_is_verified_after_moving(self):
        timeline = self.timeline(29.97)
        sound = timeline.put("audio", 10.5, 20.5)
        self.done(self.move(sound, 100))
        self.assertEqual(timeline.layout["A1"], [(100, 110)])

    def move(self, item, to=None, **args):
        start = None if to is None else item.timeline.start + to
        return server.edit_move_clip(item.uid, start_frame=start, **args)

    def test_linked_clips_go_along(self):
        timeline = self.timeline(29.97)
        picture, sound = timeline.put_pair(100, 200, lead=20)
        self.done(self.move(picture, 300))
        self.assertEqual(timeline.layout, {"V1": [(300, 400)], "A1": [(280, 400)]})
        self.done(self.move(sound, 0, move_linked=False))
        self.assertEqual(timeline.layout, {"V1": [(300, 400)], "A1": [(0, 120)]})

    def test_overwrite_is_refused_and_conflicts_are_named(self):
        timeline = self.timeline(29.97)
        picture, _ = timeline.put_pair(0, 100)
        timeline.put("video", 200, 300, name="gone")
        timeline.put("video", 300, 400, name="cut")
        timeline.put("audio", 100, 900, name="music")
        self.refused(
            timeline, lambda: self.move(picture, 210), "would overwrite",
            "'gone' on video 1 (6.673-10.01 s)", "'cut' on video 1", "'music' on audio 1",
        )

    def test_touching_is_allowed_but_one_frame_of_linked_audio_is_not(self):
        timeline = self.timeline(29.97)
        picture, _ = timeline.put_pair(0, 100)
        timeline.put("audio", 200, 300, name="music")
        self.refused(timeline, lambda: self.move(picture, 101), "'music' on audio 1")
        self.done(self.move(picture, 100))
        self.done(self.move(picture, 101, move_linked=False))

    def test_subframe_audio_is_not_free_space(self):
        timeline = self.timeline(29.97)
        picture, _ = timeline.put_pair(100, 200)
        timeline.put("audio", 0, 50, name="music").end += 0.25
        self.refused(timeline, lambda: self.move(picture, 50), "'music' on audio 1")
        self.done(self.move(picture, 51))

    def test_unreadable_destination_is_not_free_space(self):
        timeline = self.timeline(29.97)
        picture, _ = timeline.put_pair(0, 100)
        timeline._add_track("video")
        timeline.GetUniqueId = lambda: None
        self.refused(timeline, lambda: self.move(picture, track_index=2), "Could not read")
        self.assertFalse(server.timeline_get_overview()["ok"])

    def test_moving_to_empty_v2_and_back_then_deleting_the_last_clip(self):
        timeline = self.timeline(29.97)
        picture = timeline.put("video", 0, 100)
        timeline._add_track("video")
        for destination, source in ((2, 1), (1, 2)):
            self.assertIsNone(timeline.GetItemListInTrack("video", destination))
            self.done(self.move(picture, track_index=destination))
            self.assertIsNone(timeline.GetItemListInTrack("video", source))
            self.assertEqual(timeline.layout[f"V{destination}"], [(0, 100)])
        self.done(server.edit_delete_clips([picture.uid]))
        self.assertIsNone(timeline.GetItemListInTrack("video", 1))
        self.assertEqual(self.calls(timeline), ["SetPosition", "SetPosition", "DeleteClips"])

    def test_retry_finds_a_clip_on_the_destination_and_blocks_overwrite(self):
        timeline = self.timeline(29.97)
        picture = timeline.put("video", 0, 100)
        timeline._add_track("video")
        timeline.put("video", 10, 20, track=2, name="occupied")
        read = timeline.GetItemListInTrack
        replies = iter([None, read("video", 2)])
        timeline.GetItemListInTrack = lambda kind, i: next(replies) if i == 2 else read(kind, i)
        self.refused(timeline, lambda: self.move(picture, track_index=2), "occupied")

    def test_empty_track_needs_stable_count_and_id(self):
        for failure in ("count", "missing", "id"):
            with self.subTest(failure=failure):
                timeline = self.timeline(29.97)
                picture = timeline.put("video", 0, 100)
                timeline._add_track("video")
                read = timeline.GetItemListInTrack
                attempts = 0

                def losing_track(kind, index):
                    nonlocal attempts
                    if index == 2:
                        attempts += 1
                        if attempts == 2:
                            if failure == "id":
                                timeline.GetUniqueId = lambda: "other"
                            else:
                                timeline.GetTrackCount = lambda kind: None if failure == "missing" else 1
                    return read(kind, index)

                timeline.GetItemListInTrack = losing_track
                self.refused(timeline, lambda: self.move(picture, track_index=2), "Could not read")
                self.assertEqual(attempts, 2)

    def test_lost_reply_after_move_marks_only_that_call_uncertain(self):
        timeline = self.timeline(29.97)
        picture = timeline.put("video", 0, 100)
        move = picture.SetPosition

        def disconnect(*args):
            move(*args)
            raise ConnectionError("lost reply")

        picture.SetPosition = disconnect
        answer = self.move(picture, 100)
        self.assertEqual((answer["ok"], answer["uncertain"]), (False, True))
        self.assertEqual(timeline.layout["V1"], [(100, 200)])
        self.assertEqual(self.calls(timeline), ["SetPosition"])
        self.assertNotIn("uncertain", server.edit_move_clip("missing", start_frame=timeline.start))

    def test_exception_after_successful_change_is_also_uncertain(self):
        timeline = self.timeline(29.97)

        def disconnected(kind):
            raise ValueError("lost count")

        timeline.GetTrackCount = disconnected
        answer = server.timeline_manage_track("add", "video")
        self.assertEqual((answer["ok"], answer["uncertain"]), (False, True))
        self.assertEqual(self.calls(timeline), ["AddTrack"])

    def test_a_short_way_does_not_name_the_clip_itself(self):
        timeline = self.timeline(29.97)
        picture, _ = timeline.put_pair(100, 200)
        self.done(self.move(picture, 130))
        self.done(self.move(picture, 60))

    def test_to_another_track(self):
        timeline = self.timeline(29.97)
        picture, _ = timeline.put_pair(0, 100)
        self.done(self.move(picture, track_index=2))
        self.assertEqual(timeline.layout, {"V1": [], "V2": [(0, 100)], "A1": [], "A2": [(0, 100)]})
        self.done(self.move(picture, track_index=1, move_linked=False))
        self.refused(
            timeline,
            lambda: self.move(picture.mates[0], 0, track_index=1),
            "There is no track 0 for 'A.mxf' on video 1",
            "move_linked=False",
        )

    def test_before_the_timeline(self):
        timeline = self.timeline(29.97)
        picture, _ = timeline.put_pair(100, 200, lead=20)
        error = self.refused(
            timeline, lambda: self.move(picture, 19), "'A.mxf' on audio 1", "before the start of the timeline"
        )
        self.assertIn("move_linked=False", error)
        self.done(self.move(picture, 20))
        self.assertNotIn(
            "move_linked", self.refused(timeline, lambda: self.move(picture, -1, move_linked=False), "on video 1")
        )

    def test_locked_tracks(self):
        timeline = self.timeline(29.97)
        picture, _ = timeline.put_pair(0, 100)
        timeline._add_track("video")
        timeline._add_track("audio")
        timeline.lock("audio")
        self.refused(timeline, lambda: self.move(picture, 50), "Locked: audio 1")
        self.done(self.move(picture, 50, move_linked=False))
        timeline.lock("video", 2)
        self.refused(timeline, lambda: self.move(picture, track_index=2, move_linked=False), "Locked: video 2")

    def test_transitions(self):
        timeline = self.timeline(29.97)
        picture, _ = timeline.put_pair(0, 100)
        timeline.put_pair(100, 200)
        timeline.put("transition", 92, 108, name="Cross Dissolve")
        timeline.put("transition", 192, 208, name="another one")
        answer = self.done(
            self.move(picture, 300), "Transitions that are gone: 'Cross Dissolve' on video 1 (3.07-3.604 s)."
        )
        self.assertNotIn("another", answer["warnings"][0])

    def test_a_refusal_by_resolve(self):
        timeline = self.timeline(29.97)
        picture, _ = timeline.put_pair(0, 100)
        timeline.project.refuses_to_edit = True
        answer = self.failed(
            self.move(picture, 50),
            "Resolve refused it and gave no reason",
            "Asked for: 'A.mxf' on video 1 (1.668-5.005 s)",
            "Now: 'A.mxf' on video 1 (0.0-3.337 s)",
        )
        self.assertEqual(answer["item"]["start_frame"], timeline.start)

    def test_a_success_that_is_none(self):
        timeline = self.timeline(29.97)
        picture, _ = timeline.put_pair(0, 100)
        picture.SetPosition = lambda position, linked: timeline.project.touch("SetPosition") or True
        self.assertNotIn("refused", self.failed(self.move(picture, 50), "Asked for")["error"])


class Trimming(EditCase):
    def trim(self, item, start=None, end=None, **args):
        return server.edit_trim_clip(item.uid, trim_start_frames=start, trim_end_frames=end, **args)

    def test_picture_and_sound_together(self):
        timeline = self.timeline(29.97)
        picture, _ = timeline.put_pair(100, 200)
        answer = self.done(self.trim(picture, 10, -30))
        self.assertEqual(timeline.layout, {"V1": [(110, 230)], "A1": [(110, 230)]})
        self.assertEqual(
            answer["trim"],
            {
                "left_trim_ok": True,
                "left_offset_before": 1000.0,
                "left_offset_after": 1010.0,
                "right_trim_ok": True,
                "right_offset_before": 1900.0,
                "right_offset_after": 1870.0,
            },
        )
        self.assertEqual(self.calls(timeline), ["SetRightOffset", "SetLeftOffset"], "one call for both clips")
        self.assertEqual(
            list(self.done(self.trim(picture, end=1))["trim"]),
            ["right_trim_ok", "right_offset_before", "right_offset_after"],
        )

    def test_a_split_edit_keeps_its_distance(self):
        """Resolve would make picture and sound begin together, and pull out the one that began later."""
        timeline = self.timeline(29.97)
        timeline.put_pair(0, 80)
        picture, sound = timeline.put_pair(100, 200, lead=20)
        self.done(self.trim(picture, 10))
        self.assertEqual(timeline.layout, {"V1": [(0, 80), (110, 200)], "A1": [(0, 80), (90, 200)]})
        self.done(self.trim(sound, -10, 15))
        self.assertEqual(timeline.layout, {"V1": [(0, 80), (100, 185)], "A1": [(0, 80), (80, 185)]})
        self.done(self.trim(picture, 5, update_linked=False))
        self.assertEqual(timeline.layout, {"V1": [(0, 80), (105, 185)], "A1": [(0, 80), (80, 185)]})

    def test_sound_that_goes_on_after_its_picture(self):
        """It gets longer by the same amount, and so covers the beginning of the next sound."""
        timeline = self.timeline(59.94, interlaced=True)
        picture, sound = timeline.put_pair(200, 400)
        sound.end += 48
        timeline.put("video", 400, 600, name="next picture")
        timeline.put("audio", 448, 600, name="next sound")
        self.refused(
            timeline, lambda: self.trim(picture, end=-20),
            "'next picture' on video 1 (6.673-10.01 s), 'next sound' on audio 1",
        )

    def test_linked_clips_on_the_same_track(self):
        """If both get longer, one of them grows over the other."""
        timeline = self.timeline(29.97)
        clip = timeline.project.pool.root.clips[0]
        first, second = (timeline.put("video", at, at + 100, clip=clip, source=1000 + at) for at in (300, 400))
        first.mates, second.mates = [second], [first]
        for item, amounts in ((first, (None, -1)), (second, (None, -1)), (first, (-1, None)), (second, (-200, 50)), (first, (10, -10))):
            self.refused(timeline, lambda: self.trim(item, *amounts), "on video 1 would overlap", "update_linked=False")
        self.done(self.trim(second, 10, 10))
        self.done(self.trim(first, -10, -10))
        self.assertEqual(timeline.layout["V1"], [(300, 400), (400, 500)])
        self.refused(timeline, lambda: self.trim(first, end=-30, update_linked=False), "would overwrite 'A.mxf' on video 1")

    def test_material_of_another_rate(self):
        """23.976p on 59.94p: every second position leaves half a frame of material over."""
        for start in (400, 401):
            timeline = self.timeline(59.94)
            film = FakeClip("film.mov", 23.976, 3000)
            picture, _ = timeline.put_pair(200, 350, film, source=start)
            self.assertEqual(picture.rest("left") % 1, start % 2 / 2)
            for by in (10, -10, 1, -1, 2, -2, 33, -33):
                with self.subTest(start=start, by=by):
                    self.done(self.trim(picture, by, -by))
                    self.done(self.trim(picture, -by, by))
                    self.done(self.trim(picture, by))
                    self.assertEqual(timeline.layout, {"V1": [(200 + by, 350)], "A1": [(200 + by, 350)]})
                    self.done(self.trim(picture, -by))
                    self.assertEqual(timeline.layout, {"V1": [(200, 350)], "A1": [(200, 350)]})

    def test_interlaced(self):
        timeline = self.timeline(59.94, interlaced=True)
        picture, sound = timeline.put_pair(200, 400)
        self.done(self.trim(picture, 10, -8))
        self.assertEqual(timeline.layout, {"V1": [(210, 408)], "A1": [(210, 408)]})
        self.refused(
            timeline, lambda: self.trim(picture, 5), "5 fields are not a whole number of frames", "even number"
        )
        self.refused(timeline, lambda: self.trim(sound, end=-7), "-7 fields")
        self.done(self.trim(sound, 5, update_linked=False))  # sound can be cut between two fields
        self.assertEqual(timeline.layout, {"V1": [(210, 408)], "A1": [(215, 408)]})
        self.done(self.trim(picture, 2))
        self.assertEqual(timeline.layout, {"V1": [(212, 408)], "A1": [(217, 408)]})

    def test_interlaced_material_of_another_rate(self):
        """23.976p on 59.94i: 2.5 fields for each frame."""
        for start in range(400, 404):
            timeline = self.timeline(59.94, interlaced=True)
            film = FakeClip("film.mov", 23.976, 3000)
            picture, _ = timeline.put_pair(200, 400, film, source=start)
            for by in (2, -2, 10, -10, 34, -34):
                with self.subTest(start=start, by=by):
                    self.done(self.trim(picture, by, by))
                    self.assertEqual(timeline.layout, {"V1": [(200 + by, 400 - by)], "A1": [(200 + by, 400 - by)]})
                    self.done(self.trim(picture, -by, -by))
                    self.assertEqual(timeline.layout, {"V1": [(200, 400)], "A1": [(200, 400)]})

    def test_seconds_come_to_whole_frames(self):
        for fps, interlaced, seconds, expected in (
            (59.94, True, 0.35, 20), (59.94, True, -0.1, -6), (59.94, False, 0.35, 21), (23.976, False, 1, 24)
        ):
            with self.subTest(fps=fps, interlaced=interlaced, seconds=seconds):
                timeline = self.timeline(fps, interlaced=interlaced)
                picture, _ = timeline.put_pair(100, 200)
                self.done(server.edit_trim_clip(picture.uid, trim_start_sec=seconds))
                self.assertEqual(timeline.layout, {"V1": [(100 + expected, 200)], "A1": [(100 + expected, 200)]})
        timeline = self.timeline(59.94, interlaced=True)
        picture, _ = timeline.put_pair(100, 200)
        self.refused(timeline, lambda: server.edit_trim_clip(picture.uid, trim_start_sec=0.01), "0 frames")

    def test_longer_than_the_material(self):
        """Resolve would go as far as it can, and call that a success."""
        timeline = self.timeline(29.97)
        picture, sound = timeline.put_pair(100, 200, source=30)
        self.refused(
            timeline,
            lambda: self.trim(picture, -31),
            "only 30 frames (1.001 s) of material before the start of 'A.mxf'",
            "not 31 frames",
        )
        self.refused(timeline, lambda: self.trim(picture, end=-2871), "only 2870 frames", "behind the end")
        self.done(self.trim(sound, -20, update_linked=False))
        error = self.refused(
            timeline, lambda: self.trim(picture, -20), "only 10 frames", "on audio 1", "update_linked=False"
        )
        self.assertNotIn("on video 1", error)
        self.done(self.trim(picture, -30, -2870, update_linked=False))
        self.assertEqual(timeline.layout, {"V1": [(70, 3070)], "A1": [(80, 200)]})

    def test_a_still_has_room_on_both_sides(self):
        """The same frames as in the measurement."""
        timeline = self.timeline(23.976)
        timeline.project.pool.root.clips.append(FakeClip("logo.png", 24.0, 1, ()))
        self.done(server.edit_add_clips(["logo.png"], record_frame=timeline.start + 400))
        still = timeline.items[0]
        self.assertEqual((timeline.layout["V1"], still.GetLeftOffset()), ([(400, 520)], 86313))
        self.done(self.trim(still, end=-60))
        self.done(self.trim(still, -30))
        self.assertEqual(timeline.layout["V1"], [(370, 580)])

    def test_before_the_timeline(self):
        timeline = self.timeline(29.97)
        picture, _ = timeline.put_pair(30, 100, lead=10)
        self.refused(
            timeline, lambda: self.trim(picture, -21), "'A.mxf' on audio 1", "before the start of the timeline"
        )
        self.done(self.trim(picture, -20))
        self.assertEqual(timeline.layout, {"V1": [(10, 100)], "A1": [(0, 100)]})

    def test_nothing_left(self):
        timeline = self.timeline(29.97)
        picture, _ = timeline.put_pair(0, 100)
        for amounts in ((100, None), (None, 100), (60, 40), (200, -100)):
            self.refused(timeline, lambda: self.trim(picture, *amounts), "Nothing would be left of 'A.mxf'")
        self.refused(timeline, lambda: self.trim(picture, 0, 0), "nothing to trim")
        self.done(self.trim(picture, 99))

    def test_both_ends_in_the_same_direction(self):
        """The end has to go first, or the clip would have no length in between."""
        timeline = self.timeline(29.97)
        picture, _ = timeline.put_pair(100, 120)
        self.done(self.trim(picture, 30, -40))
        self.assertEqual(timeline.layout["V1"], [(130, 160)])
        self.done(self.trim(picture, -40, 30))
        self.assertEqual(timeline.layout, {"V1": [(90, 130)], "A1": [(90, 130)]})

    def test_overwrite_is_refused_and_conflicts_are_named(self):
        timeline = self.timeline(29.97)
        timeline.put_pair(0, 100)
        picture, _ = timeline.put_pair(100, 200)
        timeline.put("audio", 210, 260, name="effect")
        self.refused(
            timeline, lambda: self.trim(picture, -10, -20),
            "'A.mxf' on video 1 (0.0-3.337 s), 'A.mxf' on audio 1 (0.0-3.337 s), 'effect' on audio 1",
        )
        self.refused(timeline, lambda: self.trim(picture, 5, -11), "'effect' on audio 1")
        self.done(self.trim(picture, end=-10))

    def test_what_is_overwritten_on_the_way(self):
        """Both ends go far to the left, and so the clip has to get longer first."""
        timeline = self.timeline(29.97)
        timeline.put("video", 0, 70, name="far")
        timeline.put("video", 70, 100, name="between")
        clip = timeline.put("video", 100, 120, clip=timeline.project.pool.root.clips[0], source=1000)
        self.refused(
            timeline, lambda: self.trim(clip, -60, 60),
            "'far' on video 1 (0.0-2.336 s), 'between' on video 1",
        )

    def test_a_title_gets_no_longer_than_it_was(self):
        """Text+ comes as "video", and Resolve only gives back what has been trimmed off."""
        timeline = self.timeline(29.97)
        title = timeline.put("video", 100, 220, name="Text+")
        self.refused(timeline, lambda: self.trim(title, -1), "only 0 frames (0.0 s) of material before the start")
        self.refused(timeline, lambda: self.trim(title, end=-1), "behind the end of 'Text+'")
        self.done(self.trim(title, 20, 30))
        self.done(self.trim(title, -20, -30))
        self.assertEqual(timeline.layout["V1"], [(100, 220)])

    def test_what_scripts_cannot_trim(self):
        timeline = self.timeline(29.97)
        color = timeline.put("generator", 0, 100, name="Solid Color")
        line = timeline.put("subtitle", 0, 100, on="subtitle", name="a line")
        for item in (color, line):
            self.refused(timeline, lambda: self.trim(item, 10), f"cannot trim '{item.name}'", "in Resolve itself")

    def test_locked_tracks(self):
        timeline = self.timeline(29.97)
        picture, _ = timeline.put_pair(0, 100)
        timeline.lock("audio")
        self.refused(timeline, lambda: self.trim(picture, 10), "Locked: audio 1")
        self.done(self.trim(picture, 10, update_linked=False))

    def test_transitions(self):
        timeline = self.timeline(29.97)
        picture, _ = timeline.put_pair(0, 100)
        timeline.put("transition", 92, 108, name="Cross Dissolve")
        self.done(self.trim(picture, 10))
        self.done(self.trim(picture, end=10), "Transitions that are gone: 'Cross Dissolve'")

    def test_a_refusal_by_resolve(self):
        timeline = self.timeline(29.97)
        picture, _ = timeline.put_pair(100, 200)
        timeline.project.refuses_to_edit = True
        answer = self.failed(
            self.trim(picture, 10, 10),
            "Resolve refused it and gave no reason",
            "Asked for: 'A.mxf' on video 1",
            "on audio 1",
        )
        self.assertEqual((answer["trim"]["left_trim_ok"], answer["trim"]["right_trim_ok"]), (False, False))
        self.assertEqual(len(timeline.project.calls), 1, "no second try after a refusal")

    def test_a_linked_clip_that_does_not_follow(self):
        timeline = self.timeline(29.97)
        picture, sound = timeline.put_pair(100, 200, lead=20)
        sound.SetLeftOffset = lambda *args: timeline.project.touch("SetLeftOffset") or True
        answer = self.failed(
            self.trim(picture, 10, 10),
            "Asked for: 'A.mxf' on audio 1 (3.003-6.34 s)",
            "Now: 'A.mxf' on audio 1 (2.669-6.34 s)",
        )
        self.assertEqual((answer["trim"]["left_trim_ok"], answer["trim"]["right_trim_ok"]), (False, True))


class Deleting(EditCase):
    def delete(self, *items, **args):
        return server.edit_delete_clips([item.uid for item in items], **args)

    def test_linked_sound_stays_and_is_named(self):
        timeline = self.timeline(29.97)
        picture, _ = timeline.put_pair(0, 100)
        both = timeline.put_pair(100, 200)
        answer = self.done(
            self.delete(picture), "Still there, although linked to a deleted clip: 'A.mxf' on audio 1 (0.0-3.337 s)."
        )
        self.assertEqual(
            {k: answer[k] for k in ("deleted_ok", "deleted_count", "deleted_names", "ripple")},
            {"deleted_ok": True, "deleted_count": 1, "deleted_names": ["A.mxf"], "ripple": False},
        )
        self.assertEqual(self.done(self.delete(*both, both[0]))["deleted_count"], 2, "one of them was named twice")
        self.assertEqual(timeline.layout, {"V1": [], "A1": [(0, 100)]})

    def test_ripple_names_what_it_cuts(self):
        timeline = self.timeline(29.97)
        timeline._add_track("video")
        picture, _ = timeline.put_pair(100, 200)
        timeline.put_pair(200, 300)
        timeline.put("generator", 150, 250, track=2, name="title")
        timeline.put("subtitle", 0, 400, on="subtitle", name="a line")
        answer = self.done(self.delete(picture, ripple=True), "also cut this time out of: ")
        self.assertIn("'title' on video 2 (5.005-8.342 s), 'a line' on subtitle 1", answer["warnings"][0])
        self.assertNotIn("audio", answer["warnings"][0], "its own sound goes with it")
        self.assertEqual(
            timeline.layout, {"V1": [(100, 200)], "V2": [(100, 150)], "A1": [(100, 200)], "S1": [(0, 100), (100, 300)]}
        )

    def test_ripple_by_a_sound_takes_the_picture(self):
        timeline = self.timeline(29.97)
        _, sound = timeline.put_pair(0, 100)
        self.done(self.delete(sound, ripple=True), "also cut this time out of: 'A.mxf' on video 1 (0.0-3.337 s).")
        self.assertEqual(timeline.layout, {"V1": [], "A1": []})

    def test_ripple_with_a_sound_that_begins_earlier(self):
        timeline = self.timeline(29.97)
        picture, _ = timeline.put_pair(100, 200, lead=20)
        self.done(self.delete(picture, ripple=True), "also cut this time out of: 'A.mxf' on audio 1 (2.669-6.673 s)")
        self.assertEqual(timeline.layout, {"V1": [], "A1": [(80, 100)]})

    def test_locked_tracks(self):
        """Resolve would delete the picture alone and call that a success."""
        timeline = self.timeline(29.97)
        picture, sound = timeline.put_pair(0, 100)
        timeline.put_pair(100, 200)
        timeline.lock("audio")
        self.refused(timeline, lambda: self.delete(picture, sound), "Locked: audio 1")
        self.done(
            self.delete(picture, ripple=True),
            "Out of sync with the other tracks from 3.337 s on, because locked tracks did not move: audio 1.",
        )
        self.assertEqual(timeline.layout, {"V1": [(0, 100)], "A1": [(0, 100), (100, 200)]})

    def test_locked_tracks_that_end_before(self):
        timeline = self.timeline(29.97)
        timeline.put("audio", 0, 100)
        picture = timeline.put("video", 100, 200)
        timeline.put("video", 200, 300)
        timeline.lock("audio")
        self.done(self.delete(picture, ripple=True))

    def test_gaps(self):
        timeline = self.timeline(29.97)
        timeline.put_pair(50, 100)
        timeline.put_pair(150, 200)
        self.assertEqual(
            self.done(server.edit_delete_clips(delete_all_gaps=True)), {"ok": True, "delete_gaps_ok": True}
        )
        self.assertEqual(timeline.layout, {"V1": [(0, 50), (50, 100)], "A1": [(0, 50), (50, 100)]})
        self.assertIs(
            self.failed(server.edit_delete_clips(delete_all_gaps=True), "There may be none")["delete_gaps_ok"], False
        )

    def test_gaps_with_a_locked_track(self):
        timeline = self.timeline(29.97)
        timeline.put("video", 50, 100)
        timeline.put("audio", 50, 100)
        timeline.lock("audio")
        self.done(server.edit_delete_clips(delete_all_gaps=True), "Out of sync with the other tracks from 1.668 s on")

    def test_markers_and_gaps(self):
        """What became of them in Resolve on 2026-12-26. Those from a gap land in front of it, in place of others, or are gone."""
        for clips, stay, moved, gone, strayed in (
            ((0, 200, 400), (), {100: 0, 150: 50, 199: 99, 200: 100, 250: 150, 320: 120, 399: 199, 400: 200, 450: 250}, [0, 50], [100, 150, 199, 320, 399]),
            ((100, 300, 400), (), {200: 0, 250: 50, 299: 99, 300: 100, 350: 150, 400: 200, 450: 250}, [0, 50, 100, 150, 199], [200, 250, 299]),
            ((0, 100, 200, 400), (0, 50, 100, 150, 199, 299), {300: 200, 350: 250, 400: 300, 450: 350}, [200, 250], [300, 350]),
            ((0, 300, 400), (), {200: 0, 250: 50, 299: 99, 300: 100, 350: 150, 400: 200, 450: 250}, [0, 50, 100, 150, 199], [200, 250, 299]),
        ):
            with self.subTest(clips=clips):
                timeline = self.timeline(29.97)
                for start in clips:
                    timeline.put_pair(start, start + 100)
                timeline.mark(*stay, *moved, *gone)
                answer = self.done(server.edit_delete_clips(delete_all_gaps=True), "Markers that are gone", "Markers that now mark something else")
                self.assertEqual({int(about["name"][1:]): n for n, about in timeline.markers.items()}, {**dict(zip(stay, stay)), **moved})
                self.assertEqual([[int(n) for n in re.findall(r"'m(\d+)'", text)] for text in answer["warnings"]], [gone, strayed])

    def test_how_markers_are_named(self):
        timeline = self.timeline(59.94, interlaced=True)  # and so they are counted in fields
        timeline.put_pair(0, 100)
        timeline.put_pair(200, 300)
        timeline.mark(0, 150, 250)
        timeline.mark(40, 100, 140, name="")
        timeline.markers[150]["name"], timeline.markers[150]["note"] = "", "too long"
        self.assertEqual(
            self.done(server.edit_delete_clips(delete_all_gaps=True), "", "")["warnings"],
            [
                "Markers that are gone since the gaps were closed (times before that): Blue 'm0' (0.0 s), Blue (2.336 s).",
                "Markers that now mark something else: Blue (from 1.668 to 0.0 s), Blue 'too long' (from 2.503 to 0.834 s).",
            ],
        )

    def test_many_markers(self):
        timeline = self.timeline(29.97)
        timeline.put_pair(0, 100)
        timeline.put_pair(200, 300)
        timeline.mark(*range(100, 125))
        text = self.done(server.edit_delete_clips(delete_all_gaps=True), "Markers that now mark something else")["warnings"][0]
        self.assertIn("Blue 'm119' (from 3.971 to 0.634 s), 5 more.", text)

    def test_markers_that_keep_their_clips(self):
        """They need no words, wherever they are now. Neither do those behind the last clip."""
        timeline = self.timeline(29.97)
        timeline.put_pair(0, 100)
        timeline.put_pair(200, 300)
        timeline.mark(99, 200, 299, 300, 350)
        self.done(server.edit_delete_clips(delete_all_gaps=True))
        self.assertEqual(sorted(timeline.markers), [99, 100, 199, 200, 250])
        timeline.DeleteGaps = lambda: timeline.project.touch("DeleteGaps") or True  # as Resolve says without any gap, too
        self.done(server.edit_delete_clips(delete_all_gaps=True))
        timeline.put_pair(300, 400)  # and if it left this gap open
        self.done(server.edit_delete_clips(delete_all_gaps=True))
        timeline.clear()
        self.done(server.edit_delete_clips(delete_all_gaps=True))

    def test_markers_of_clips_that_are_deleted_with_the_gaps(self):
        """What is deleted leaves a gap. With ripple its time is gone before the gaps are closed, but its markers stay."""
        for ripple, stay, warnings in (
            (False, {"m50": 50}, ["gone since the gaps were closed (times before that): Blue 'm150' (5.005 s)."]),
            (True, {"m150": 50}, ["(times before that): Blue 'm50' (1.668 s).", "Blue 'm150' (from 5.005 to 1.668 s)."]),
        ):
            with self.subTest(ripple=ripple):
                timeline = self.timeline(29.97)
                timeline.put_pair(0, 100)
                both = timeline.put_pair(100, 200)
                timeline.put_pair(300, 400)
                timeline.mark(50, 150, 350)
                self.done(self.delete(*both, ripple=ripple, delete_all_gaps=True), *warnings)
                self.assertEqual(timeline.layout["V1"], [(0, 100), (100, 200)])
                self.assertEqual({about["name"]: n for n, about in timeline.markers.items()}, {**stay, "m350": 150})

    def test_markers_that_get_in_front_of_an_earlier_gap(self):
        """Resolve closes the last gap first. Whichever comes first, they are named with the place where they are."""
        for first, place, seconds in ((False, 75, 2.503), (True, 65, 2.169)):
            with self.subTest(first=first):
                timeline = self.timeline(29.97)
                timeline.project.closes_the_first_gap_first = first
                for start, end in ((0, 80), (90, 110), (150, 250)):
                    timeline.put_pair(start, end)
                timeline.mark(30, 115)
                told = f"now mark something else: Blue 'm115' (from 3.837 to {seconds} s)."
                self.done(server.edit_delete_clips(delete_all_gaps=True), told)
                self.assertEqual({about["name"]: n for n, about in timeline.markers.items()}, {"m30": 30, "m115": place})

    def test_markers_that_land_on_one_another(self):
        """Those that are gone are not taken for others that are where nobody expected them."""
        for name, gone, moved in (
            ("m{}", "Blue 'm112' (3.737 s).", "Blue 'm115' (from 3.837 to 2.503 s), Blue 'm122' (from 4.071 to 2.402 s)."),
            ("", "Blue (3.837 s).", "Blue (from 3.737 to 2.503 s), Blue (from 4.071 to 2.402 s)."),
        ):
            with self.subTest(name=name):
                timeline = self.timeline(29.97)
                for start, end in ((0, 80), (90, 110), (150, 250)):
                    timeline.put_pair(start, end)
                timeline.mark(30, 112, 115, 122, name=name)
                self.done(server.edit_delete_clips(delete_all_gaps=True), f"before that): {gone}", f"mark something else: {moved}")
                self.assertEqual(sorted(timeline.markers), [30, 72, 75])

    def test_markers_that_look_the_same(self):
        """As many are named as are gone."""
        timeline = self.timeline(29.97)
        for start in (100, 300, 400):
            timeline.put_pair(start, start + 100)
        timeline.mark(0, 50, 100, 150, 200, 250, 299, 300, 350, name="")
        answer = server.edit_delete_clips(delete_all_gaps=True)
        self.done(answer, "Blue (0.0 s), Blue (1.668 s), Blue (6.673 s), Blue (8.342 s).", ": Blue (from 9.977 to 3.303 s).")
        self.assertEqual(sorted(timeline.markers), [0, 50, 99, 100, 150])

    def test_a_marker_on_a_transition_that_is_made_anew(self):
        timeline = self.timeline(29.97)
        for start in (0, 200, 300):
            timeline.put_pair(start, start + 100)
        transition, close = timeline.put("transition", 290, 310), timeline.DeleteGaps
        timeline.DeleteGaps = lambda: close() and setattr(transition, "uid", "another one") is None
        timeline.mark(305)
        self.done(server.edit_delete_clips(delete_all_gaps=True))
        self.assertEqual(sorted(timeline.markers), [205])

    def test_markers_beside_a_locked_track(self):
        """What lies there does not keep a gap open."""
        timeline = self.timeline(29.97)
        timeline.put("video", 0, 100)
        timeline.put("video", 200, 300)
        timeline.put("audio", 0, 300)
        timeline.lock("audio")
        timeline.mark(50, 150, 250)
        self.done(server.edit_delete_clips(delete_all_gaps=True), "Out of sync", "'m50' (1.668 s)", "'m150' (from 5.005 to 1.668 s)")

    def test_markers_that_do_not_move_at_all(self):
        """Nobody has seen that, but then they are not gone: other pictures are under them now."""
        timeline = self.timeline(29.97)
        timeline._pull_markers = lambda start, by: None
        timeline.put_pair(0, 100)
        timeline.put_pair(200, 300)
        timeline.mark(50, 150, 250)
        told = "something else: Blue 'm150' (from 5.005 to 5.005 s), Blue 'm250' (from 8.342 to 8.342 s)."
        self.done(server.edit_delete_clips(delete_all_gaps=True), told)

    def test_a_refusal_by_resolve(self):
        timeline = self.timeline(29.97)
        timeline.mark(20, 60)
        picture, sound = timeline.put_pair(50, 100)
        timeline.project.refuses_to_edit = True
        answer = self.failed(
            self.delete(picture, sound, delete_all_gaps=True),
            "Resolve refused it and gave no reason",
            "Not deleted: 'A.mxf' on video 1",
        )
        self.assertEqual((answer["deleted_ok"], answer["deleted_count"], answer["delete_gaps_ok"]), (False, 0, False))
        self.assertEqual(self.calls(timeline), ["DeleteClips"], "the gaps stay as they are then")
        self.assertNotIn("warnings", self.delete(picture), "its sound has not been left behind")

    def test_only_what_is_still_there_is_called_so(self):
        timeline = self.timeline(29.97)
        picture, sound = timeline.put_pair(0, 100)
        delete = timeline.DeleteClips
        timeline.DeleteClips = lambda items, ripple: delete([*items, sound], ripple)
        self.done(self.delete(picture))


class Tracks(EditCase):
    def manage(self, action, kind="video", index=None, **args):
        return server.timeline_manage_track(action, kind, index, **args)

    def test_clips_that_go_with_a_track_are_named(self):
        timeline = self.timeline(29.97)
        self.done(self.manage("add", name="titles"))
        timeline.put("video", 0, 100, track=2, name="title")
        answer = self.done(self.manage("delete", index=2), "Deleted with the track: 'title' on video 2 (0.0-3.337 s).")
        self.assertEqual(
            {k: v for k, v in answer.items() if k != "warnings"},
            {"ok": True, "action": "delete", "track_type": "video", "track_index": 2, "track_count": 1},
        )
        self.manage("add")
        self.done(self.manage("delete", index=2))

    def test_tracks_that_cannot_go(self):
        timeline = self.timeline(29.97)
        self.refused(timeline, lambda: self.manage("delete", index=1), "does not delete the last video track")
        self.refused(timeline, lambda: self.manage("delete", "audio", 1), "does not delete the last audio track")
        timeline._add_track("video")
        timeline.lock("video", 2)
        self.refused(timeline, lambda: self.manage("delete", index=2), "Locked: video 2")
        timeline.put("subtitle", 0, 100, on="subtitle")
        self.done(self.manage("delete", "subtitle", 1), "Deleted with the track")

    def test_tracks_that_do_not_exist(self):
        timeline = self.timeline(29.97)
        for action in ("delete", "rename", "enable", "disable", "lock", "unlock"):
            self.refused(timeline, lambda: self.manage(action, index=2, name="new"), "There is no video track 2")

    def test_the_other_actions(self):
        timeline = self.timeline(29.97)
        for action in ("rename", "enable", "disable", "lock", "unlock"):
            self.assertEqual(self.done(self.manage(action, index=1, name="new"))["action"], action)
        self.assertEqual(
            self.calls(timeline), ["SetTrackName", "SetTrackEnable", "SetTrackEnable", "SetTrackLock", "SetTrackLock"]
        )


class OtherTools(EditCase):
    def test_switching_a_clip_off_on_a_locked_track(self):
        timeline = self.timeline(29.97)
        picture, _ = timeline.put_pair(0, 100)
        timeline.lock("video")
        self.refused(
            timeline,
            lambda: server.edit_clip_properties(picture.uid, enabled=False, clip_color="Blue"),
            "Locked: video 1",
        )
        self.assertEqual(
            self.done(server.edit_clip_properties(picture.uid, clip_color="Blue"))["applied"], {"set_clip_color": True}
        )

    def test_a_property_that_resolve_refuses(self):
        timeline = self.timeline(29.97)
        picture, _ = timeline.put_pair(0, 100)
        answer = self.failed(
            server.edit_clip_properties(picture.uid, fade_in_frames=200, enabled=False), "gave no reason: set_fades."
        )
        self.assertEqual(answer["applied"], {"set_fades": False, "set_enabled": True})

    def test_a_transition(self):
        timeline = self.timeline(29.97)
        picture, _ = timeline.put_pair(0, 100)
        self.assertEqual(
            self.done(server.edit_add_transition(picture.uid))["transition_id"], timeline.tracks["video"][0][-1].uid
        )
        last, _ = timeline.put_pair(200, 300, source=2900)
        answer = self.failed(server.edit_add_transition(last.uid), "It needs unused material beyond the cut")
        self.assertIsNone(answer["transition_id"])
        timeline.lock("video")
        self.refused(timeline, lambda: server.edit_add_transition(picture.uid), "Locked: video 1")

    def test_a_timeline_in_the_media_pool(self):
        """There it looks like a clip, and deleting that deletes the edit."""
        timeline = self.timeline(29.97)
        listed = FakeClip("the edit", 29.97, 100)
        listed.timeline = timeline
        timeline.project.pool.root.clips.append(listed)
        answer = server.mediapool_delete_clips(["the edit", "A.mxf"])
        self.assertEqual((answer["ok"], answer["target_clips"]), (False, ["the edit", "A.mxf"]))
        self.assertEqual(answer["warnings"], ["These are timelines, and the whole edit would be lost: the edit."])
        self.assertNotIn("warnings", server.mediapool_delete_clips(["A.mxf"]))
        answer = self.done(server.mediapool_delete_clips(["the edit"], confirm=True), "the edit is gone: the edit.")
        self.assertEqual(answer["deleted_count"], 1)
        self.done(server.mediapool_delete_clips(["A.mxf"], confirm=True))

    def test_in_and_out_points_of_a_clip(self):
        """One without the other is refused before anything else has been changed."""
        timeline = self.timeline(29.97)
        clip = timeline.project.pool.root.clips[0]
        update = lambda **points: server.mediapool_update_clip(clip.name, new_name="B.mxf", **points)  # noqa: E731
        for points in ({"mark_in_frame": 0}, {"mark_in_frame": 10}, {"mark_out_frame": 0}, {"mark_out_frame": 20}):
            with self.subTest(points):
                self.refused(timeline, lambda: update(**points), "must be provided together. Nothing was changed.")
                self.assertEqual((clip.name, clip.marks), ("A.mxf", {}))
        answer = self.done(update(mark_in_frame=0, mark_out_frame=20))
        self.assertEqual((answer["applied"], answer["clip"]["name"]), ({"set_name": True, "set_mark_in_out": True}, "B.mxf"))
        self.assertEqual(clip.marks, dict.fromkeys(("video", "audio"), {"in": 0, "out": 20}))
        self.done(update())
        self.assertEqual(self.done(update(clear_mark_in_out=True, mark_in_frame=10))["applied"], {"set_name": True, "clear_mark_in_out": True})
        self.assertEqual(clip.marks, {})


class AnyEdit(EditCase):
    """Random edits on random timelines, held against what a caller is told about them."""

    seed, rounds = 20261225, 60

    def test_nothing_happens_without_a_word(self):
        dice = random.Random(self.seed)
        seen = {"refused": 0, "as asked": 0, "with a warning": 0}
        for _ in range(self.rounds):
            timeline = self.a_timeline(dice)
            for _ in range(12):
                name, args = self.an_edit(dice, timeline)
                before = self.state(timeline)
                self.links = {x.uid: {mate.uid for mate in x.GetLinkedItems()} for x in timeline.items}
                calls = len(timeline.project.calls)
                answer = getattr(server, name)(**args)
                now = self.state(timeline)
                if not answer["ok"]:
                    self.assertEqual(answer.get("error_type"), "ValueError", (name, args, answer))
                    self.assertEqual((now, len(timeline.project.calls)), (before, calls), (name, args, answer))
                    seen["refused"] += 1
                    continue
                told = " ".join(answer.get("warnings", []))
                own = self.as_asked(name, args, before, now)
                for uid, (track, start, end, clip) in before.items():
                    if uid not in own and (uid not in now or now[uid][2] - now[uid][1] != end - start):
                        first, last = (round((x - timeline.start) / 59.94, 3) for x in (start, end))
                        if " more" not in told:  # only the first five are listed
                            self.assertIn(f"'{clip}' on {track[0]} {track[1]} ({first}-{last} s)", told, (name, args))
                seen["with a warning" if told else "as asked"] += 1
        self.assertGreater(min(seen.values()), 60, f"the dice have to reach every case: {seen}")

    def test_no_marker_leaves_its_clip_without_a_word(self):
        dice = random.Random(self.seed)
        seen = {"with its clip": 0, "in a gap": 0, "replaced": 0}
        for _ in range(self.rounds * 2):
            timeline = self.a_timeline(dice)
            timeline.project.closes_the_first_gap_first = dice.random() < 0.5
            timeline.mark(*dice.sample(range(0, timeline.GetEndFrame() - timeline.start + 60, 10), 20))
            before, close = {}, timeline.DeleteGaps
            timeline.DeleteGaps = lambda: before.update(self.marked(timeline)) or close()
            there = [x.uid for x in timeline.items if x.kind != "transition"]
            chosen = dice.sample(there, dice.choice([0, 1, 3]))
            answer = server.edit_delete_clips(chosen, ripple=dice.random() < 0.5, delete_all_gaps=True)
            if answer.get("error_type"):
                continue
            now, told = self.marked(timeline), " ".join(answer.get("warnings", []))
            for name, place in before.items():
                with self.subTest(name, told=told, before=before, now=now):
                    if place and now.get(name) == place:
                        self.assertNotIn(f"'{name}'", told)
                        seen["with its clip"] += 1
                    else:
                        where = f" to {round(self.places[name] / 59.94, 3)} s" if name in now else " s"
                        self.assertRegex(told, rf"'{name}' \([^()]*{re.escape(where)}\)")
                        seen["replaced" if place else "in a gap"] += 1
        self.assertGreater(min(seen.values()), 25, f"the dice have to reach every case: {seen}")

    def marked(self, timeline):
        """What each marker is on, among the clips that Resolve can move, and where on it. Nothing if it is in a gap."""
        clips = [x for track in timeline.open_tracks for x in track if x.kind != "transition"]
        last = max(clips, key=lambda x: x.end)
        self.places, found = {about["name"]: n for n, about in timeline.markers.items()}, {}
        for name, n in self.places.items():
            at = timeline.start + n
            found[name] = {(x.uid, at - x.start) for x in clips if x.start <= at < x.end or x is last and x.end <= at}
        return found

    def state(self, timeline):
        return {
            x.uid: ((kind, n), x.start, x.end, x.name)
            for kind, tracks in timeline.tracks.items()
            for n, track in enumerate(tracks, 1)
            for x in track
        }

    def a_timeline(self, dice):
        interlaced = dice.random() < 0.5
        timeline = self.timeline(59.94, interlaced=interlaced)
        timeline.project.pool.root.clips.append(FakeClip("film.mov", 23.976, 3000, ("mono", "mono")))
        for _ in range(2):
            timeline._add_track("video")
            timeline._add_track("audio")
        at = 0
        for n in range(6):
            at += dice.choice([0, 0, 40])
            clip = dice.choice(timeline.project.pool.root.clips)
            end = at + 2 * dice.randint(20, 60)
            pair = timeline.put_pair(
                at, end, clip, source=dice.randint(300, 400), lead=dice.choice([0, 0, 10]) if at else 0
            )
            for item in pair:
                item.name = f"cut {n}"
            at = end
        timeline.put("generator", 100, 260, track=2, name="title")
        if dice.random() < 0.2:
            timeline.lock(*dice.choice([("video", 1), ("video", 2), ("audio", 1)]))
        return timeline

    def an_edit(self, dice, timeline):
        there = list(self.state(timeline))
        place = timeline.start + 2 * dice.randint(-10, (timeline.GetEndFrame() - timeline.start) // 2 + 20)
        kinds = ["edit_move_clip", "edit_trim_clip", "edit_trim_clip", "edit_delete_clips"] if there else []
        name = dice.choice(["edit_add_clips", *kinds])
        if name == "edit_add_clips":
            first = dice.randint(0, 2900)
            args = {"clips": [c.name for c in dice.choices(timeline.project.pool.root.clips, k=dice.choice([1, 1, 2]))]}
            args.update(source_start_frame=first, source_end_frame=first + dice.randint(1, 60))
            args.update(track_index=dice.randint(1, 3), **dice.choice([{}, {"record_frame": place}, {"record_frame": place}]))
            args.update(dice.choice([{}, {"media_type": "video"}, {"media_type": "audio"}]))
        elif name == "edit_move_clip":
            args = {"item_id": dice.choice(there), "start_frame": place, "move_linked": dice.random() < 0.7}
            args.update(dice.choice([{}, {"track_index": dice.randint(1, 3)}]))
        elif name == "edit_trim_clip":
            args = {"item_id": dice.choice(there), "update_linked": dice.random() < 0.7}
            for side in dice.choice([["start"], ["end"], ["start", "end"]]):
                args[f"trim_{side}_frames"] = dice.randint(-40, 60) * dice.choice([1, 2, 2])
        else:
            args = {"item_ids": dice.sample(there, min(len(there), dice.randint(1, 2))), "ripple": dice.random() < 0.5}
        return name, args

    def as_asked(self, name, args, before, now):
        """Checks the clips that the edit is about, and returns them."""
        if name == "edit_add_clips":
            new = [row for uid, row in now.items() if uid not in before and row[3] in args["clips"]]
            self.assertTrue(new, args)
            if "record_frame" in args:
                self.assertEqual(min(row[1] for row in new), args["record_frame"], args)
            for row in new:
                others = [r for r in now.values() if r[0] == row[0] and r is not row and r[1] < row[2] and r[2] > row[1]]
                self.assertEqual(others, [], args)
            return set()
        if name == "edit_delete_clips":
            self.assertFalse(set(args["item_ids"]) & now.keys())
            with_picture = {mate for uid in args["item_ids"] if before[uid][0][0] == "video" for mate in self.links[uid]}
            return {*args["item_ids"], *(uid for uid in with_picture if uid not in now and before[uid][0][0] == "audio")}
        uid = args["item_id"]
        track, start, end, _ = before[uid]
        if name == "edit_move_clip":
            shift, side = args["start_frame"] - start, args.get("track_index", track[1]) - track[1]
            goal = (shift, shift, side)
        else:
            goal = (args.get("trim_start_frames", 0), -args.get("trim_end_frames", 0), 0)
        group = {uid, *(self.links[uid] if args.get("move_linked", True) and args.get("update_linked", True) else [])}
        for one in group:
            old, new = before[one], now[one]
            self.assertEqual((new[1] - old[1], new[2] - old[2], new[0][1] - old[0][1]), goal, (name, args))
        return group


if __name__ == "__main__":
    unittest.main()
