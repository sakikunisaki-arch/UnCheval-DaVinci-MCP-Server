"""timeline_create: scan type, reading the result back, and leaving the project as it was."""

import asyncio
import json
import os
import unittest
from fractions import Fraction

from uncheval_davinci_mcp_server import server
from uncheval_davinci_mcp_server.resolve_client import build_fcp7_xml
from fake_resolve import FakeClip, FakeProject, ResolveTest, exact

HD_59_94I = {"fps": 29.97, "width": 1920, "height": 1080, "scan_type": "interlaced", "drop_frame": True}


class Creating(ResolveTest):
    def create(self, project, **request):
        """Create a timeline. Whatever happens, no temporary file may be left behind."""
        answer = server.timeline_create(**{"name": "New", **request})
        for path, _ in project.imported:
            self.assertFalse(os.path.exists(path), path)
        return answer

    def assert_untouched(self, project, before):
        self.assertEqual(project.settings, before)

    # -- interlaced -----------------------------------------------------------------------------
    def test_59_94i_in_an_empty_uhd_project(self):
        """The case in which Resolve would turn the whole project into 59.94i."""
        project = self.open(FakeProject(fps=24.0, size=(3840, 2160)))
        before = dict(project.settings)
        answer = self.create(project, **HD_59_94I, start_timecode="01:00:00:00")
        self.assertEqual(
            answer,
            {
                "ok": True,
                "timeline_id": project.timelines[0].uid,
                "name": "New",
                "fps": 59.94,
                "resolution": "1920x1080",
                "custom_settings": True,
                "start_timecode": "01:00:00;00",
                "start_frame": 215784,
                "scan_type": "interlaced",
                "drop_frame": True,
            },
        )
        self.assert_untouched(project, before)
        self.assertNotIn("project.SetSettings", [call[0] for call in project.log], "nothing had to be put back")
        self.assertEqual(project.names, ["New"], "the temporary timeline is gone")
        self.assertEqual(project.current.name, "New")
        self.assertEqual(project.current.audio, ["stereo"])

    def test_no_temporary_timeline_if_one_follows_the_project(self):
        project = self.open(FakeProject())
        project.add("Edit")
        before = dict(project.settings)
        self.assertTrue(self.create(project, **HD_59_94I)["ok"])
        self.assertEqual(project.names, ["Edit", "New"])
        self.assertNotIn("CreateEmptyTimeline", [call[0] for call in project.log])
        self.assert_untouched(project, before)

    def test_temporary_timeline_if_all_others_have_their_own_settings(self):
        project = self.open(FakeProject())
        project.add("Other", timelineFrameRate=25.0)
        before = dict(project.settings)
        self.assertTrue(self.create(project, **HD_59_94I)["ok"])
        self.assertEqual(project.names, ["Other", "New"])
        self.assertIn("CreateEmptyTimeline", [call[0] for call in project.log])
        self.assert_untouched(project, before)

    def test_frame_rate_and_field_rate_name_the_same_format(self):
        for fps, reported in ((29.97, 59.94), (59.94, 59.94), (25, 50.0), (50, 50.0), (30, 60.0), (60, 60.0)):
            with self.subTest(fps=fps):
                project = self.open(FakeProject(size=(1920, 1080)))
                answer = self.create(project, fps=fps, scan_type="interlaced")
                self.assertTrue(answer["ok"], answer)
                self.assertEqual((answer["fps"], answer["scan_type"]), (reported, "interlaced"))

    def test_rate_and_size_come_from_an_interlaced_project(self):
        project = self.open(FakeProject(fps=59.94, size=(1920, 1080), drop=True, interlaced=True))
        answer = self.create(project, scan_type="interlaced", drop_frame=True)
        self.assertTrue(answer["ok"], answer)
        self.assertEqual((answer["fps"], answer["resolution"]), (59.94, "1920x1080"))

    def test_clips_go_into_the_new_timeline(self):
        project = self.open(FakeProject())
        project.add("Edit")
        self.assertTrue(self.create(project, **HD_59_94I, clips=["A.mxf"])["ok"])
        self.assertIn(("AppendToTimeline", "New", ["A.mxf"]), project.log)

    # -- with clips -----------------------------------------------------------------------------
    def with_clips(self, **project):
        project = self.open(FakeProject(**project))
        project.add("Edit")
        project.pool.root.clips = [
            FakeClip("PGM.mxf", 29.97, 300),
            FakeClip("two mono.mxf", 29.97, 300, ("mono", "mono")),
            FakeClip("film.mov", 23.976, 100),
            FakeClip("24p.mov", 24.0, 100),
        ]
        return project

    def test_clips_one_behind_the_other(self):
        project = self.with_clips()
        answer = self.create(project, **HD_59_94I, clips=["PGM.mxf", "film.mov", "PGM.mxf"])
        self.assertTrue(answer["ok"], answer)
        self.assertNotIn("warnings", answer)
        cuts = [(0, 600), (600, 850), (850, 1450)]  # in fields
        self.assertEqual(project.current.layout, {"V1": cuts, "A1": cuts})

    def test_unreadable_new_timeline_is_not_created_again_or_deleted(self):
        for options, clip in (({}, "24p.mov"), (HD_59_94I, "PGM.mxf")):
            with self.subTest(options=options):
                project = self.with_clips()
                place = project.pool._place

                def lose_readback(timeline, infos):
                    items = place(timeline, infos)
                    timeline.GetItemListInTrack = lambda kind, index: None
                    timeline.GetUniqueId = lambda: None
                    return items

                project.pool._place = lose_readback
                answer = self.create(project, clips=[clip], **options)
                self.assertEqual((answer["ok"], answer["uncertain"]), (False, True))
                self.assertEqual(project.names, ["Edit", "New"])

    def test_clips_that_do_not_go_with_the_frame_rate_are_refused_beforehand(self):
        for request, words in (
            ({**HD_59_94I, "clips": ["PGM.mxf", "24p.mov"]}, "'24p.mov' runs at 24 fps"),
            ({"fps": 24, "clips": ["film.mov"]}, "'film.mov' runs at 23.976 fps"),
            ({"clips": ["24p.mov", "PGM.mxf"]}, "timeline at 24 fps"),  # the rate of the project
            ({"width": 1920, "height": 1080, "clips": ["PGM.mxf"]}, "timeline at 24 fps"),
        ):
            with self.subTest(request=request):
                project = self.with_clips()
                answer = self.create(project, **request)
                self.assertIs(answer["ok"], False)
                self.assertIn(words, answer["error"])
                self.assertIn("No timeline was created", answer["error"])
                self.assertEqual(project.log, [])

    def test_points_that_put_picture_and_sound_apart_are_refused_beforehand(self):
        for request in ({**HD_59_94I, "clips": ["film.mov", "PGM.mxf"]}, {"clips": ["24p.mov"]}):
            with self.subTest(request=request):
                project = self.with_clips()
                for clip in project.pool.root.clips:
                    if clip.name != "film.mov":
                        clip.marks = {"video": {"in": 10, "out": 50}}
                answer = self.create(project, **request)
                self.assertEqual((answer["ok"], answer["error_type"]), (False, "ValueError"))
                self.assertIn(f"'{request['clips'][-1]}' has other In and Out points for its picture", answer["error"])
                self.assertIn("No timeline was created", answer["error"])
                self.assertEqual(project.log, [])
                for clip in project.pool.root.clips:
                    clip.marks = {kind: {"in": 10, "out": 50} for kind in ("video", "audio")}
                self.assertTrue(self.create(project, **request)["ok"])

    def test_clips_that_cannot_be_placed(self):
        project = self.with_clips()
        before = dict(project.settings)
        project.pool._place = lambda timeline, infos: [None for _ in infos]
        answer = self.create(project, **HD_59_94I, clips=["PGM.mxf"])
        self.assert_removed(project, before, answer, "Not placed as asked")

    def test_sound_files_while_another_timeline_is_open(self):
        """Resolve tells their length in the rate of that one, or of the project if there is none."""
        for shown in ({"timelineFrameRate": 23.976}, {"timelineFrameRate": 59.94, "timelineDropFrameTimecode": "1"}, None):
            for hundredths in range(1000, 1100, 9):
                for request in (HD_59_94I, {"fps": 24}, {"fps": 59.94}):
                    with self.subTest(shown=shown, hundredths=hundredths, fps=request["fps"]):
                        project = self.open(FakeProject(fps=29.97))
                        if shown:
                            project.add("open", **shown)
                        frames = Fraction(hundredths, 100) * exact(29.97)
                        project.pool.root.clips = [FakeClip("voice.wav", 29.97, frames, picture=False)]
                        answer = self.create(project, **request, clips=["voice.wav"])
                        self.assertTrue(answer["ok"], answer)
                        length = int(Fraction(hundredths, 100) * project.current.rate)
                        self.assertEqual((project.current.name, project.current.layout["A1"]), ("New", [(0, length)]))

    def test_a_sound_file_that_comes_out_shorter(self):
        project = self.with_clips()
        project.pool.root.clips.append(FakeClip("voice.wav", 24.0, 100, picture=False))
        project.rounding = lambda length: int(length) - 3
        before = dict(project.settings)
        self.assert_removed(project, before, self.create(project, **HD_59_94I, clips=["voice.wav"]), "Not placed as asked")

    def test_a_sound_that_is_missing_is_told(self):
        project = self.with_clips()
        project.leaves_new_tracks_empty = True
        answer = self.create(project, **HD_59_94I, clips=["two mono.mxf"])
        self.assertTrue(answer["ok"], answer)
        self.assertIn("Sound is missing on audio 2", " ".join(answer["warnings"]))

    def test_a_clip_that_is_missing_on_a_plain_timeline_is_told(self):
        project = self.with_clips()
        project.pool.root.clips += [FakeClip("other.mov", 24.0, 100), FakeClip("voice.wav", 24.0, 100, picture=False)]
        self.assertNotIn("warnings", self.create(project, clips=["24p.mov", "24p.mov", "voice.wav"]))
        place = project.pool._place
        project.pool._place = lambda timeline, infos: place(timeline, infos[:1])
        for name, clips, missing in (
            ("One", ["24p.mov", "other.mov"], "other.mov"),
            ("Two", ["24p.mov", "24p.mov"], "24p.mov"),
            ("Three", ["24p.mov", "voice.wav"], "voice.wav"),
        ):
            answer = self.create(project, name=name, clips=clips)
            self.assertTrue(answer["ok"], answer)
            self.assertEqual(answer["warnings"], [f"Missing on the new timeline: {missing}."])

    # -- progressive ----------------------------------------------------------------------------
    def test_progressive_in_an_interlaced_project(self):
        project = self.open(FakeProject(fps=59.94, size=(1920, 1080), drop=True, interlaced=True))
        project.add("Edit")
        before = dict(project.settings)
        for fps in (23.976, 24, 25, 29.97, 30, 50, 59.94, 60):
            with self.subTest(fps=fps):
                answer = self.create(project, name=f"P{fps}", fps=fps, scan_type="progressive")
                self.assertTrue(answer["ok"], answer)
                self.assertEqual((answer["fps"], answer["scan_type"]), (fps, "progressive"))
        self.assert_untouched(project, before)

    def test_same_rate_as_the_project_but_another_size(self):
        """Such a timeline follows the project at first, and has to keep its own size all the same."""
        project = self.open(FakeProject(fps=24.0, size=(3840, 2160)))
        before = dict(project.settings)
        answer = self.create(project, fps=24, width=4096, height=2160, scan_type="progressive")
        self.assertTrue(answer["ok"], answer)
        self.assertEqual(answer["resolution"], "4096x2160")
        self.assert_untouched(project, before)

    # -- if Resolve does not behave as measured -------------------------------------------------
    def test_a_setting_that_the_import_missed_is_corrected(self):
        for missed in ({"timelineInterlaceProcessing": "0"}, {"timelineDropFrameTimecode": "0"}):
            with self.subTest(missed=missed):
                project = self.open(FakeProject())
                project.spoil = lambda timeline, missed=missed: timeline.detach(**missed)
                answer = self.create(project, **HD_59_94I)
                self.assertTrue(answer["ok"], answer)
                self.assertEqual((answer["scan_type"], answer["drop_frame"]), ("interlaced", True))

    def test_a_project_that_was_changed_in_spite_of_the_temporary_timeline(self):
        project = self.open(FakeProject())
        before = dict(project.settings)

        def take_over(timeline):
            project.settings.update(timeline.own)
            timeline.own = None

        project.spoil = take_over
        answer = self.create(project, **HD_59_94I)
        self.assertTrue(answer["ok"], answer)
        self.assertEqual((answer["fps"], answer["resolution"]), (59.94, "1920x1080"))
        self.assert_untouched(project, before)

    def test_an_error_halfway_leaves_nothing_behind(self):
        project = self.open(FakeProject())
        project.add("Edit")
        project.spoil = lambda timeline: setattr(timeline, "AddTrack", None)
        answer = self.create(project, **HD_59_94I)
        self.assertIs(answer["ok"], False)
        self.assertEqual(project.names, ["Edit"])
        self.assertEqual(project.current.name, "Edit")

    # -- without a scan type ----------------------------------------------------------------------
    def test_without_scan_type_the_fcpxml_import_is_used_as_before(self):
        project = self.open(FakeProject())
        project.add("Edit")
        answer = self.create(project, fps=59.94, width=1920, height=1080, start_timecode="01:00:00:00")
        self.assertEqual(
            answer,
            {
                "ok": True,
                "timeline_id": project.timelines[1].uid,
                "name": "New",
                "fps": 59.94,
                "resolution": "1920x1080",
                "custom_settings": True,
                "start_timecode": "01:00:00:00",
                "start_frame": 216000,
            },
        )
        self.assertEqual(
            project.log,
            [
                ("ImportTimelineFromFile", "New", ".fcpxml"),
                (
                    "timeline.SetSettings",
                    "New",
                    {
                        "useCustomSettings": "1",
                        "timelineResolutionWidth": "1920",
                        "timelineResolutionHeight": "1080",
                    },
                ),
                ("timeline.SetStartTimecode", "New", "01:00:00:00"),
                ("SetCurrentTimeline", "New"),
                ("SetCurrentTimeline", "New"),
            ],
        )

    def test_a_plain_timeline_follows_the_project_as_before(self):
        project = self.open(FakeProject())
        answer = self.create(project)
        self.assertTrue(answer["ok"])
        self.assertFalse(answer["custom_settings"])
        self.assertEqual(project.log, [("CreateEmptyTimeline", "New", None), ("SetCurrentTimeline", "New")])

    def test_changes_to_the_project_are_reported(self):
        """In an empty project the FCPXML import changes the frame rate of the project itself."""
        project = self.open(FakeProject())
        answer = self.create(project, fps=59.94)
        self.assertTrue(answer["ok"])
        self.assertIn("timelineFrameRate: 24.0 -> 59.94", " ".join(answer["warnings"]))

    # -- the result differs from the request ------------------------------------------------------
    def assert_removed(self, project, before, answer, *words):
        self.assertIs(answer["ok"], False)
        self.assertNotIn("uncertain", answer)
        for word in words:
            self.assertIn(word, answer["error"])
        self.assertIn("removed again", answer["error"])
        self.assertEqual(project.names, ["Edit"])
        self.assertEqual(project.current.name, "Edit")
        self.assert_untouched(project, before)

    def test_unverifiable_rollback_stays_uncertain(self):
        project = self.open(FakeProject())
        project.add("Edit")
        project.spoil = lambda timeline: timeline.freeze(timelineFrameRate=50.0)
        remove = project.pool.DeleteTimelines

        def lose_count(timelines):
            result = remove(timelines)
            project.GetTimelineCount = lambda: None
            return result

        project.pool.DeleteTimelines = lose_count
        answer = self.create(project, **HD_59_94I)
        self.assertEqual((answer["ok"], answer["uncertain"]), (False, True))
        self.assertEqual(project.names, ["Edit"])

    def test_import_without_a_reply_can_still_be_in_flight(self):
        project = self.open(FakeProject())
        project.add("Edit")

        def disconnect(*args):
            raise ConnectionError("lost reply")

        project.pool.ImportTimelineFromFile = disconnect
        answer = self.create(project, **HD_59_94I)
        self.assertEqual((answer["ok"], answer["uncertain"]), (False, True))
        self.assertEqual(project.names, ["Edit"])

    def test_lost_reply_when_creating_a_timeline(self):
        project = self.open(FakeProject())
        create = project.pool.CreateEmptyTimeline

        def disconnect(*args):
            create(*args)
            raise ConnectionError("lost reply")

        project.pool.CreateEmptyTimeline = disconnect
        answer = self.create(project)
        self.assertEqual((answer["ok"], answer["uncertain"]), (False, True))
        self.assertEqual(project.names, ["New"])

    def test_another_format_is_not_a_success(self):
        for change, words in (
            ({"timelineInterlaceProcessing": "0"}, "scan type is progressive instead of interlaced"),
            ({"timelineFrameRate": 50.0}, "frame rate is 50 instead of 59.94"),
            ({"timelineResolutionWidth": "1440"}, "width is 1440 instead of 1920"),
            ({"timelineResolutionHeight": "540"}, "height is 540 instead of 1080"),
            ({"timelineDropFrameTimecode": "0"}, "timecode is non-drop-frame instead of drop-frame"),
        ):
            with self.subTest(change=change):
                project = self.open(FakeProject())
                project.add("Edit")
                before = dict(project.settings)
                project.spoil = lambda timeline, change=change: timeline.freeze(**change)
                answer = self.create(project, **HD_59_94I, clips=["A.mxf"])
                self.assert_removed(project, before, answer, words)
                self.assertNotIn("AppendToTimeline", [call[0] for call in project.log])

    def test_another_start_timecode_is_not_a_success(self):
        project = self.open(FakeProject())
        project.add("Edit")
        before = dict(project.settings)
        project.spoil = lambda timeline: setattr(timeline, "start", 0)
        answer = self.create(project, **HD_59_94I, start_timecode="10:00:00;00")
        self.assert_removed(project, before, answer, "start timecode is 00:00:00;00 instead of 10:00:00;00")

    def test_without_scan_type_the_result_is_read_back_as_well(self):
        for change, request, words in (
            ({"timelineFrameRate": 24.0}, {"fps": 59.94}, "frame rate is 24 instead of 59.94"),
            ({"timelineFrameRate": 30.0}, {"fps": 29.97, "drop_frame": True}, "timecode is non-drop-frame"),
        ):
            with self.subTest(change=change):
                project = self.open(FakeProject())
                project.add("Edit")
                before = dict(project.settings)
                project.spoil = lambda timeline, change=change: timeline.detach(**change)
                self.assert_removed(project, before, self.create(project, **request), words)

    def test_a_timeline_that_cannot_be_removed_is_named(self):
        project = self.open(FakeProject())
        project.add("Edit")
        project.refuses_to_delete = True
        project.spoil = lambda timeline: timeline.detach(timelineFrameRate=50.0)
        answer = self.create(project, **HD_59_94I)
        self.assertIs(answer["ok"], False)
        self.assertIn("Timeline 'New' was left in the project", answer["error"])
        self.assertNotIn("removed again", answer["error"])
        self.assertIs(answer["uncertain"], True)
        self.assertEqual(project.current.name, "Edit")

    def test_a_refused_import_leaves_nothing_behind(self):
        project = self.open(FakeProject())
        shown = project.add("Shown", timelineFrameRate=25.0)
        project.add("Other", timelineFrameRate=25.0)
        project.current = shown
        before = dict(project.settings)
        project.refuses_to_import = True
        answer = self.create(project, **HD_59_94I)
        self.assertIs(answer["ok"], False)
        self.assertNotIn("uncertain", answer)
        self.assertEqual(project.names, ["Shown", "Other"])
        self.assertEqual(project.current.name, "Shown")
        self.assert_untouched(project, before)

    def test_an_older_timeline_is_never_taken_for_the_new_one(self):
        project = self.open(FakeProject())
        older = project.add("Older")
        project.pool.ImportTimelineFromFile = lambda path, options: older
        answer = self.create(project, **HD_59_94I)
        self.assertIs(answer["ok"], False)
        self.assertIn("could not create timeline 'New'", answer["error"])
        self.assertEqual(project.names, ["Older"])

    def test_an_empty_project_gets_its_settings_back_after_a_failure(self):
        """Without a scan type an empty project takes over the format. Only the playback rate stays changed."""
        for project, request in (
            (FakeProject(fps=23.976), {"fps": 59.94, "drop_frame": True}),
            (FakeProject(fps=59.94, size=(1920, 1080), drop=True, interlaced=True), {"fps": 23.976}),
        ):
            with self.subTest(request=request):
                self.open(project)
                before = dict(project.settings)
                project.spoil = lambda timeline: timeline.detach(timelineFrameRate=48.0)
                answer = self.create(project, **request)
                self.assertIs(answer["ok"], False)
                self.assertEqual(project.names, [])
                left = {key: value for key, value in project.settings.items() if value != before[key]}
                self.assertEqual(list(left), ["timelinePlaybackFrameRate"])
                self.assertIn("timelinePlaybackFrameRate", answer["error"])
                self.assertIs(answer["uncertain"], True)

    def test_start_timecode_with_clips(self):
        """Used to be ignored without a word."""
        project = self.open(FakeProject(fps=29.97, drop=True))
        answer = self.create(project, clips=["A.mxf"], start_timecode="10:00:00;00")
        self.assertTrue(answer["ok"], answer)
        self.assertEqual(answer["start_timecode"], "10:00:00;00")

    def test_drop_frame_start_in_a_project_without_drop_frame(self):
        project = self.open(FakeProject())
        project.add("Edit")
        before = dict(project.settings)
        answer = self.create(project, start_timecode="10:00:00;00")
        self.assert_removed(project, before, answer, "start timecode is 10:00:00:00 instead of 10:00:00;00")

    # -- requests that cannot work ------------------------------------------------------------------
    def test_impossible_requests_change_nothing(self):
        interlaced = {"scan_type": "interlaced", "width": 1920, "height": 1080}
        for request, words in (
            ({**interlaced}, "no interlaced format at 24 fps"),
            ({**interlaced, "fps": 23.976}, "no interlaced format at 23.976 fps"),
            ({"scan_type": "interlaced", "fps": 29.97}, "The project is 3840x2160"),
            ({**interlaced, "fps": 25, "drop_frame": True}, "Drop-frame timecode needs 29.97 or 59.94"),
            ({"fps": 24, "drop_frame": True}, "Drop-frame timecode needs 29.97 or 59.94"),
            ({"drop_frame": True}, "would run at 24 fps"),
            ({**HD_59_94I, "start_timecode": "01:00:00;12"}, "full second"),
            ({**HD_59_94I, "start_timecode": "00:59:00;00"}, "does not exist"),
            ({**HD_59_94I, "start_timecode": "10 o'clock:00"}, "is not a timecode"),
            ({**HD_59_94I, "drop_frame": False, "start_timecode": "01:00:00;00"}, "drop_frame is False"),
            ({"fps": 29.97, "start_timecode": "01:00:00;00"}, "drop_frame is False"),
            ({"fps": 12.5, "scan_type": "progressive"}, "not a standard frame rate"),
            ({**HD_59_94I, "name": "Edit"}, "already exists"),
            ({**HD_59_94I, "scan_type": "psf"}, "Invalid scan_type"),
        ):
            with self.subTest(request=request):
                project = self.open(FakeProject())
                project.add("Edit")
                answer = self.create(project, **request)
                self.assertIs(answer["ok"], False)
                self.assertIn(words, answer["error"])
                self.assertEqual(project.log, [])


class Document(unittest.TestCase):
    def test_xml_of_59_94i(self):
        xml = build_fcp7_xml("番組 & <A>", 29.97, 1920, 1080, True, True, "01:00:00:00")
        for part in (
            "<name>番組 &amp; &lt;A&gt;</name>",
            "<rate><timebase>30</timebase><ntsc>TRUE</ntsc></rate>",
            "<string>01:00:00;00</string><frame>107892</frame><displayformat>DF</displayformat>",
            "<width>1920</width><height>1080</height>",
            "<fielddominance>upper</fielddominance>",
        ):
            self.assertIn(part, xml)

    def test_xml_of_progressive_rates(self):
        for fps, base in (
            (23.976, "<timebase>24</timebase><ntsc>TRUE</ntsc>"),
            (23.98, "<timebase>24</timebase><ntsc>TRUE</ntsc>"),
            (24, "<timebase>24</timebase><ntsc>FALSE</ntsc>"),
            (25, "<timebase>25</timebase><ntsc>FALSE</ntsc>"),
            (59.94, "<timebase>60</timebase><ntsc>TRUE</ntsc>"),
            (60, "<timebase>60</timebase><ntsc>FALSE</ntsc>"),
        ):
            xml = build_fcp7_xml("A", fps, 3840, 2160, False, False)
            self.assertIn(base, xml)
            self.assertIn("<fielddominance>none</fielddominance>", xml)
            self.assertIn("<string>00:00:00:00</string><frame>0</frame><displayformat>NDF</displayformat>", xml)


class ThroughMcp(ResolveTest):
    def test_scan_type_is_offered_and_checked(self):
        self.open(FakeProject())
        tool = next(t for t in asyncio.run(server.create_server().list_tools()) if t.name == "timeline_create")
        schema = tool.model_dump(by_alias=True)["inputSchema"]
        self.assertEqual(
            list(schema["properties"]),
            ["name", "clips", "start_timecode", "fps", "width", "height", "drop_frame", "scan_type"],
        )
        self.assertEqual(schema["required"], ["name"])
        self.assertEqual(schema["properties"]["scan_type"]["default"], None)
        self.assertIn(
            ["progressive", "interlaced"], [o.get("enum") for o in schema["properties"]["scan_type"]["anyOf"]]
        )

    def test_a_call_as_a_client_makes_it(self):
        self.open(FakeProject())
        result = asyncio.run(server.create_server().call_tool("timeline_create", {"name": "New", **HD_59_94I}))
        answer = json.loads(result.content[0].text)
        self.assertTrue(answer["ok"], answer)
        self.assertEqual((answer["fps"], answer["scan_type"], answer["drop_frame"]), (59.94, "interlaced", True))


if __name__ == "__main__":
    unittest.main()
