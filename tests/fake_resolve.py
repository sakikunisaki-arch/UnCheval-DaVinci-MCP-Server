"""A stand-in for DaVinci Resolve, so that the tests run without the application.

It copies what Resolve 21.1.2 was measured to do on 2026-12-25. With timelines and settings:

* A timeline shows the project settings until it has its own ("useCustomSettings").
* Importing Final Cut Pro 7 XML moves the project to the imported resolution. While no timeline
  follows the project settings, the project takes over the whole format instead, and the new
  timeline follows it. The playback frame rate of the project cannot be set back.
* The imported timeline has a single mono audio track.
* An interlaced timeline counts fields: 59.94i reports 59.94 fps, and GetCurrentTimecode
  numbers the fields 00 to 59 (field 280 after 01:00:00;00 is 01:00:04;40).
* AppendToTimeline takes the position literally: on an interlaced timeline a clip also starts on
  the second field of a frame.
* Timeline.SetSettings refuses fractional frame rates.
* Drop-frame and interlaced can only be switched on at a rate that has them, and interlaced can
  only be switched off there as well.

With the clips on a timeline:

* AppendToTimeline never overwrites. What is taken on one of the tracks is left out, and a clip that
  has no room at all comes back as None. It needs the given track. Further audio tracks are added.
* Without a position a clip goes behind the last one on its tracks.
* SetPosition and longer clips overwrite. The rest of a clip that was split is a new clip.
* SetLeftOffset and SetRightOffset set the rest of material, for all linked clips to the same value.
  The change is cut down to whole frames for a picture, and to whole fields for sound.
* DeleteClips takes what it is given. With ripple the time is gone from every track.
* A sound file has the rate of the project, but its length is told in the rate of the timeline that is
  open, in whole counts. On a timeline it ends between the two fields of a frame (2026-12-26).
* Without a range a clip goes from its In to its Out point. The picture and the sound have points of
  their own, are listed when the clip has them, and keep the distance of their In points (2026-12-26).
* Closing a gap pulls the markers from its beginning on forward. One that lands on another replaces it,
  and those that would get before the timeline are gone. The last gap comes first, unless a test asks
  for the opposite (closes_the_first_gap_first). With ripple, those in the time that goes stay where
  they are (2026-12-26). Assumed: that one from behind replaces one that stays there. Not copied: that
  Resolve also takes away the time where only locked tracks go on behind all other clips.
* Nothing happens on a locked track. Placing and deleting do the rest without a word, SetPosition and
  the offsets then do nothing at all.

From Blackmagic's documentation: the frame rate is set as a string, and that switches drop-frame
off unless the string ends in "DF".

Assumed, not measured: that an FCPXML import changes the project in the same way, that drop-frame
gets stuck like interlaced does, and that a transition goes when one of its clips is moved or trimmed.

Every call that changes something has to come through ResolveClient.change, which keeps the calls
apart. The fake notes those that do not, and each test fails if there are any.
"""

from __future__ import annotations

import itertools
import json
import math
import os
import time
import unittest
import xml.etree.ElementTree as ElementTree
from fractions import Fraction
from pathlib import Path
from typing import Any
from unittest import mock

from uncheval_davinci_mcp_server import server
from uncheval_davinci_mcp_server.resolve_client import ResolveClient

SIZE = ("timelineResolutionWidth", "timelineResolutionHeight")
OUTPUT_SIZE = ("timelineOutputResolutionWidth", "timelineOutputResolutionHeight")
FORMAT = (*SIZE, "timelineFrameRate", "timelineDropFrameTimecode", "timelineInterlaceProcessing")
NTSC_RATES = {24: 23.976, 30: 29.97, 48: 47.952, 60: 59.94, 120: 119.88}

_numbers = itertools.count(1)


def exact(fps: float) -> Fraction:
    """The rate behind a rounded one: 29.97 is 30000/1001."""
    ntsc = Fraction(round(fps * 1.001) * 1000, 1001)
    return ntsc if fps != round(fps) and abs(fps - ntsc) < 0.012 else Fraction(fps).limit_denominator(1000)


# -- timecode, counted minute by minute: on purpose not the formula under test ------------------
def _first_number(minute: int, nominal: int, drop: bool) -> int:
    return nominal // 15 if drop and minute % 10 else 0


def label(count: int, nominal: int, drop: bool) -> str:
    minute = 0
    while count >= (length := nominal * 60 - _first_number(minute, nominal, drop)):
        count -= length
        minute += 1
    second, frame = divmod(count + _first_number(minute, nominal, drop), nominal)
    return f"{minute // 60:02d}:{minute % 60:02d}:{second:02d}{';' if drop else ':'}{frame:02d}"


def count(timecode: str, nominal: int, drop: bool) -> int:
    hour, minute, second, frame = (int(part) for part in timecode.replace(";", ":").split(":"))
    minutes = hour * 60 + minute
    number = second * nominal + frame
    if frame >= nominal or number < _first_number(minutes, nominal, drop):
        raise ValueError(f"no such timecode: {timecode}")
    full = sum(nominal * 60 - _first_number(m, nominal, drop) for m in range(minutes))
    return full + number - _first_number(minutes, nominal, drop)


# -- the application ----------------------------------------------------------------------------
def _accepts(settings: dict[str, Any], key: str, value: Any) -> bool:
    rate = settings["timelineFrameRate"]
    if value == settings.get(key):
        return True
    if key == "timelineDropFrameTimecode":
        return rate in (29.97, 59.94, 119.88)
    if key == "timelineInterlaceProcessing":
        return round(rate) in (50, 60)
    return True


class FakeTimeline:
    def __init__(self, project: FakeProject, name: str, own: dict[str, Any] | None, start: int = 0) -> None:
        self.project, self.name, self.own = project, name, own
        self.uid = f"timeline-{next(_numbers)}"
        self.start = self.playhead = start  # in the unit of the timeline, fields when interlaced
        self.audio = ["stereo"]  # what kind each audio track is
        self.tracks: dict[str, list[list[FakeItem]]] = {"video": [[]], "audio": [[]], "subtitle": []}
        self.locked: list[list[FakeItem]] = []
        self.markers: dict[int, dict[str, Any]] = {}  # counted from the start of the timeline
        self.frozen = False

    @property
    def _base(self) -> tuple[int, bool]:
        settings = self.own or self.project.settings
        return round(settings["timelineFrameRate"]), settings["timelineDropFrameTimecode"] == "1"

    def detach(self, **changes: Any) -> None:
        """Give the timeline settings of its own, starting from those it shows."""
        self.own = {**{key: (self.own or self.project.settings)[key] for key in FORMAT}, **changes}

    def freeze(self, **changes: Any) -> None:
        """Give the timeline settings that cannot be changed any more."""
        self.detach(**changes)
        self.frozen = True

    def GetName(self) -> str:
        return self.name

    def GetUniqueId(self) -> str:
        return self.uid

    # -- tracks and clips ---------------------------------------------------------------------------
    @property
    def fields(self) -> int:
        settings = self.own or self.project.settings
        return 2 if settings["timelineInterlaceProcessing"] == "1" and round(settings["timelineFrameRate"]) in (50, 60) else 1

    @property
    def rate(self) -> Fraction:
        """What it counts per second."""
        return exact((self.own or self.project.settings)["timelineFrameRate"])

    @property
    def open_tracks(self) -> list[list[FakeItem]]:
        return [t for tracks in self.tracks.values() for t in tracks if not self.is_locked(t)]

    @property
    def layout(self) -> dict[str, list[tuple[int, int]]]:
        """Where all clips are, from the start of the timeline: {"V1": [(0, 100)], "A1": [(0, 100)]}."""
        return {
            f"{kind[0].upper()}{n}": [(x.start - self.start, x.end - self.start) for x in track if x.kind != "transition"]
            for kind, tracks in self.tracks.items()
            for n, track in enumerate(tracks, 1)
        }

    @property
    def items(self) -> list[FakeItem]:
        return [x for tracks in self.tracks.values() for track in tracks for x in track]

    @property
    def shots(self) -> list[FakeItem]:
        """The clips on the first video track."""
        return [x for x in self.tracks["video"][0] if x.kind != "transition"]

    def clear(self) -> None:
        for tracks in self.tracks.values():
            for track in tracks:
                track.clear()

    def is_locked(self, track: list[FakeItem]) -> bool:
        return any(track is t for t in self.locked)

    def lock(self, kind: str, index: int = 1) -> None:
        self.locked.append(self.tracks[kind][index - 1])

    def track_of(self, item: FakeItem) -> tuple[str, int]:
        return next((k, n) for k, tracks in self.tracks.items() for n, t in enumerate(tracks, 1) if item in t)

    def put(self, kind: str, start: int, end: int, track: int = 1, clip: FakeClip | None = None, **more: Any) -> FakeItem:
        """Lay a clip, title, subtitle or transition on a track, to set a scene. Counted from the start of the timeline."""
        while len(self.tracks["subtitle"]) < (track if more.get("on") == "subtitle" else 0):
            self.tracks["subtitle"].append([])
        on = more.pop("on", "audio" if kind == "audio" else "video")
        item = FakeItem(self, kind, self.start + start, self.start + end, clip, **more)
        self.overwrite(item, self.tracks[on][track - 1])
        return item

    def put_pair(
        self, start: int, end: int, clip: FakeClip | None = None, source: float = 1000, lead: int = 0
    ) -> list[FakeItem]:
        """A picture on V1 with its sound on A1, linked. The sound begins `lead` before the picture."""
        clip = clip or self.project.pool.root.clips[0]
        per = self.rate / exact(clip.fps)
        picture = self.put("video", start, end, clip=clip, source=source)
        sound = self.put("audio", start - lead, end, clip=clip, source=Fraction(source) - lead / per)
        picture.mates, sound.mates = [sound], [picture]
        return [picture, sound]

    def mark(self, *places: int, name: str = "m{}") -> None:
        """Set markers that are called after their places."""
        about = {"color": "Blue", "duration": 1.0, "note": "", "customData": ""}
        self.markers |= {n: {**about, "name": name.format(n)} for n in places}

    def overwrite(self, item: FakeItem, track: list[FakeItem]) -> None:
        """What the item covers is gone. A transition covers nothing."""
        under = [x for x in track if x is not item and x.kind != "transition" and x.start < item.end and x.end > item.start]
        for other in under if item.kind != "transition" else []:
            head, tail = other.start < item.start, other.end > item.end
            if head and tail:
                track.append(other.part(item.end, other.end))
            if head or tail:
                other.become(other.part(other.start, item.start) if head else other.part(item.end, other.end))
            else:
                track.remove(other)
        if item not in track:
            track.append(item)
        track.sort(key=lambda x: (x.start, x.kind == "transition"))

    def lose_transitions(self, items: list[FakeItem], *sides: str) -> None:
        """Those on these edges ("start", "end") of the clips are gone."""
        for item in items:
            kind, n = self.track_of(item)
            track, edges = self.tracks[kind][n - 1], [getattr(item, side) for side in sides]
            track[:] = [x for x in track if x.kind != "transition" or not any(x.start <= edge <= x.end for edge in edges)]

    def _cut_out(self, start: int, end: int) -> None:
        for track in self.open_tracks:
            for x in list(track):
                if x.end > start:
                    track.remove(x)
                    parts = [x.part(x.start, start)] if x.start < start else []
                    parts += [x.part(max(end, x.start), x.end).moved(start - end)] if x.end > end else []
                    if x.start >= end or len(parts) == 1:  # the clip itself, moved or shortened
                        x.become(parts.pop())
                        parts.append(x)
                    track += parts
            track.sort(key=lambda x: (x.start, x.kind == "transition"))

    def _pull_markers(self, start: int, by: int) -> None:
        """Those from here on go forward."""
        start -= self.start
        moved = {n - by: about for n, about in self.markers.items() if n >= max(start, by)}
        self.markers = {n: about for n, about in self.markers.items() if n < start} | moved

    def GetTrackCount(self, kind: str) -> int:
        return len(self.tracks[kind])

    def GetItemListInTrack(self, kind: str, index: int) -> list[FakeItem] | None:
        if 1 <= index <= len(self.tracks[kind]):
            return list(self.tracks[kind][index - 1]) or None
        return None

    def GetTrackSubType(self, kind: str, index: int) -> str:
        return self.audio[index - 1] if kind == "audio" and index <= len(self.audio) else ""

    def GetTrackName(self, kind: str, index: int) -> str:
        return f"{kind.title()} {index}"

    def GetIsTrackEnabled(self, kind: str, index: int) -> bool:
        return True

    def GetMarkers(self) -> dict[float, Any]:
        return {float(n): dict(about) for n, about in self.markers.items()}

    def GetIsTrackLocked(self, kind: str, index: int) -> bool:
        return self.is_locked(self.tracks[kind][index - 1])

    def GetEndFrame(self) -> int:
        return max([x.end for x in self.items], default=self.start)

    def SetTrackLock(self, kind: str, index: int, locked: bool) -> bool:
        self.project.touch("SetTrackLock")
        track = self.tracks[kind][index - 1]
        self.locked = [t for t in self.locked if t is not track] + ([track] if locked else [])
        return True

    def SetTrackName(self, kind: str, index: int, name: str) -> bool:
        self.project.touch("SetTrackName")
        return True

    def SetTrackEnable(self, kind: str, index: int, enabled: bool) -> bool:
        self.project.touch("SetTrackEnable")
        return True

    def AddTrack(self, kind: str, sub_type: str = "mono") -> bool:
        self.project.touch("AddTrack")
        self._add_track(kind, sub_type)
        return True

    def _add_track(self, kind: str, sub_type: str = "mono") -> None:
        self.tracks[kind].append([])
        if kind == "audio":
            self.audio.append(sub_type)

    def DeleteTrack(self, kind: str, index: int) -> bool:
        self.project.touch("DeleteTrack")
        if self.GetIsTrackLocked(kind, index) or (kind != "subtitle" and len(self.tracks[kind]) == 1):
            return False
        del self.tracks[kind][index - 1]
        if kind == "audio":
            del self.audio[index - 1]
        return True

    def DeleteClips(self, items: list[FakeItem], ripple: bool = False) -> bool:
        self.project.touch("DeleteClips")
        items = [] if self.project.refuses_to_edit else [x for x in items if not self.GetIsTrackLocked(*self.track_of(x))]
        for track in self.open_tracks:
            track[:] = [x for x in track if x not in items]
        for start, end in reversed(_merged([(x.start, x.end) for x in items]) if ripple else []):
            self._cut_out(start, end)
            self._pull_markers(end, end - start)
        return bool(items)

    def DeleteGaps(self) -> bool:
        self.project.touch("DeleteGaps")
        at, gaps = self.start, []
        for start, end in _merged([(x.start, x.end) for t in self.open_tracks for x in t]):
            gaps += [(at, start)] if start > at else []
            at = end
        closed, first = 0, self.project.closes_the_first_gap_first
        for start, end in gaps if first else reversed(gaps):
            self._cut_out(start - closed, end - closed)
            self._pull_markers(start - closed, end - start)
            closed += (end - start) * first
        return bool(gaps)

    # -- settings and timecode ------------------------------------------------------------------------
    def GetSettings(self) -> dict[str, Any]:
        return dict(self.project.settings) if self.own is None else {**self.own, "useCustomSettings": "1"}

    def SetSettings(self, values: dict[str, Any]) -> bool:
        self.project.touch("timeline.SetSettings")
        self.project.log.append(("timeline.SetSettings", self.name, dict(values)))
        values = dict(values)
        if values.pop("useCustomSettings", None) == "1":
            self.detach()
        return all([self._set(key, value) for key, value in values.items()])

    def _set(self, key: str, value: Any) -> bool:
        if self.own is None or self.frozen or not _accepts(self.own, key, value):
            return False
        if key == "timelineFrameRate" and float(value) != int(float(value)):
            return False
        self.own[key] = float(value) if key == "timelineFrameRate" else str(value)
        return True

    def GetStartFrame(self) -> int:
        return self.start

    def GetStartTimecode(self) -> str:
        return label(self.start, *self._base)

    def SetStartTimecode(self, timecode: str) -> bool:
        self.project.touch("SetStartTimecode")
        self.project.log.append(("timeline.SetStartTimecode", self.name, timecode))
        try:
            self.start = self.playhead = count(timecode, *self._base)
        except ValueError:
            return False
        return True

    def GetCurrentTimecode(self) -> str:
        return label(self.playhead, *self._base)

    def SetCurrentTimecode(self, timecode: str) -> bool:
        self.project.touch("SetCurrentTimecode")
        try:
            position = count(timecode, *self._base)
        except ValueError:
            return False
        if position < self.start:
            return False
        self.playhead = position
        return True


def _merged(stretches: list[tuple[int, int]]) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for start, end in sorted(stretches):
        if out and start <= out[-1][1]:
            out[-1] = (out[-1][0], max(end, out[-1][1]))
        else:
            out.append((start, end))
    return out


class FakeClip:
    """Material in the media pool. A still has a single frame, a sound file has no picture.

    Timelines are listed there too. As measured, 30 seconds of 59.94i have 59.94 fps and 1800 frames.
    """

    def __init__(
        self, name: str, fps: float = 25.0, frames: int = 140, sounds: tuple[str, ...] = ("stereo",), picture: bool = True
    ) -> None:
        self.name, self.fps, self.frames, self.sounds, self.picture = name, fps, frames, sounds, picture
        self.channels = str(sum(2 if sound == "stereo" else 1 for sound in sounds))
        self.marks: dict[str, dict[str, int]] = {}  # In and Out points of the "video" and of the "audio"
        self.timeline: FakeTimeline | None = None
        self.project: FakeProject | None = None

    def GetName(self) -> str:
        return self.name

    def GetUniqueId(self) -> str:
        return f"clip-{self.name}"

    def GetTimeline(self) -> FakeTimeline | None:
        return self.timeline

    def GetMarkInOut(self) -> dict[str, Any]:
        kinds = ["video"] * self.picture + ["audio"] * bool(self.sounds)
        return {kind: dict(self.marks.get(kind, {})) for kind in kinds}

    def SetMarkInOut(self, first: int, last: int, kind: str = "all") -> bool:
        self.project.touch("SetMarkInOut")
        self.marks |= {k: {"in": first, "out": last} for k in ("video", "audio") if kind in (k, "all")}
        return True

    def ClearMarkInOut(self, kind: str = "all") -> bool:
        self.project.touch("ClearMarkInOut")
        self.marks = {k: points for k, points in self.marks.items() if kind not in (k, "all")}
        return True

    def SetName(self, name: str) -> bool:
        self.project.touch("SetName")
        self.name = name
        return True

    def between_points(self, kind: str) -> tuple[int, int]:
        points = self.marks.get(kind, {})
        return points.get("in", 0), points.get("out", self.frames - 1) + 1

    def GetClipProperty(self) -> dict[str, Any]:
        if self.picture:
            length = label(self.frames, round(self.fps), False)
        else:
            shown = (self.project.current or self.project).GetSettings()
            rate, drop = shown["timelineFrameRate"], shown["timelineDropFrameTimecode"] == "1"
            length = label(int(self.frames * exact(rate) / exact(self.fps)), round(rate), drop)
        return {
            "FPS": self.fps,
            "Frames": str(self.frames) if self.picture else "",
            "Duration": length,
            "Resolution": "1920x1080" if self.picture else "",
            "Audio Ch": self.channels,
        }

    def GetAudioMapping(self) -> str:
        return json.dumps({"track_mapping": {str(n): {"type": kind} for n, kind in enumerate(self.sounds, 1)}})


class FakeItem:
    """Something on a track. Its position is in the unit of the timeline.

    `source` is the first frame of the material that is shown. A title that comes as "video" has as much
    material as it was long at first. Generators and subtitles have none that scripts can read.
    """

    def __init__(
        self,
        timeline: FakeTimeline,
        kind: str,
        start: int,
        end: int,
        clip: FakeClip | None = None,
        source: Any = 0,
        name: str = "",
    ) -> None:
        self.timeline, self.kind, self.start, self.end, self.clip = timeline, kind, start, end, clip
        self.source, self.name = Fraction(source), name or (clip.name if clip else kind)
        self.material = clip.frames if clip else end - start
        self.uid, self.mates, self.enabled = f"item-{next(_numbers)}", [], True  # mates are linked to it

    def __repr__(self) -> str:
        return f"<{self.kind} {self.name} {self.start - self.timeline.start}-{self.end - self.timeline.start}>"

    # -- setting a scene, and what the edits have in common
    @property
    def _per_frame(self) -> Fraction:
        """Counts of the timeline for one frame of the material."""
        return self.timeline.rate / exact(self.clip.fps) if self.clip else Fraction(1)

    def part(self, start: int, end: int) -> FakeItem:
        """This part of its time as a clip of its own."""
        new = FakeItem(
            self.timeline,
            self.kind,
            start,
            end,
            self.clip,
            self.source + (start - self.start) / self._per_frame,
            self.name,
        )
        new.material = self.material
        return new

    def become(self, other: FakeItem) -> None:
        self.start, self.end, self.source = other.start, other.end, other.source

    def moved(self, by: int) -> FakeItem:
        self.start, self.end = self.start + by, self.end + by
        return self

    def rest(self, side: str) -> Fraction:
        """How much longer it could get on that side."""
        before = self.source * self._per_frame
        return before if side == "left" else self.material * self._per_frame - before - (self.end - self.start)

    # -- what Resolve tells
    def GetUniqueId(self) -> str:
        return self.uid

    def GetName(self) -> str:
        return self.name

    def GetType(self) -> str:
        return self.kind

    def GetStart(self, subframe: bool = False) -> float:
        return self.start if subframe else int(self.start)

    def GetEnd(self, subframe: bool = False) -> float:
        return self.end if subframe else int(self.end)

    def GetDuration(self) -> int:
        return self.end - self.start

    def GetMediaPoolItem(self) -> FakeClip | None:
        return self.clip

    def GetTrackTypeAndIndex(self) -> list[Any]:
        return list(self.timeline.track_of(self))

    def GetLinkedItems(self) -> list[FakeItem]:
        return [x for x in self.mates if x in self.timeline.items]

    def _offset(self, side: str, precise: bool) -> float | None:
        if self.kind in ("generator", "subtitle"):
            return None
        return float(self.rest(side)) + 5.3e-12 if precise else int(self.rest(side))

    def GetLeftOffset(self, precise: bool = False) -> float | None:
        return self._offset("left", precise)

    def GetRightOffset(self, precise: bool = False) -> float | None:
        return self._offset("right", precise)

    # -- what it does
    def SetLeftOffset(self, rest: float, precise: bool = False, linked: bool = True) -> bool:
        return self._trim("left", rest, linked)

    def SetRightOffset(self, rest: float, precise: bool = False, linked: bool = True) -> bool:
        return self._trim("right", rest, linked)

    def _trim(self, side: str, rest: float, linked: bool) -> bool:
        project = self.timeline.project
        project.touch(f"Set{side.title()}Offset", self.uid, rest, linked)
        if rest < 0 or rest != int(rest):
            raise AssertionError(f"Nobody has measured what Resolve does with an offset of {rest}.")
        goals = {}
        for item in [self, *self.GetLinkedItems()] if linked else [self]:
            cut = int(rest - item.rest(side))  # towards zero
            if item.kind == "video" and self.timeline.fields == 2:
                cut = int(cut / 2) * 2
            goals[item] = (item.start + cut, item.end) if side == "left" else (item.start, item.end - cut)
        locked = any(self.timeline.GetIsTrackLocked(*self.timeline.track_of(x)) for x in goals)
        if project.refuses_to_edit or locked or any(start >= end for start, end in goals.values()):
            return False
        self.timeline.lose_transitions(list(goals), "start" if side == "left" else "end")
        for item, (start, end) in goals.items():
            item.become(item.part(start, end))
            kind, index = self.timeline.track_of(item)
            self.timeline.overwrite(item, self.timeline.tracks[kind][index - 1])
        return True

    def SetPosition(self, position: dict[str, Any], linked: bool = True) -> bool:
        timeline = self.timeline
        timeline.project.touch("SetPosition", self.uid, position, linked)
        moving = [(x, *timeline.track_of(x)) for x in ([self, *self.GetLinkedItems()] if linked else [self])]
        shift = position.get("startFrame", self.start) - self.start
        side = position.get("trackIndex", moving[0][2]) - moving[0][2]
        if timeline.project.refuses_to_edit or any(n + side < 1 or x.start + shift < timeline.start for x, _, n in moving):
            return False
        for _, kind, n in moving:
            while len(timeline.tracks[kind]) < n + side:
                timeline._add_track(kind)
        if any(timeline.GetIsTrackLocked(kind, n + by) for _, kind, n in moving for by in (0, side)):
            return False
        timeline.lose_transitions([x for x, _, _ in moving], "start", "end")
        for x, kind, n in moving:
            timeline.tracks[kind][n - 1].remove(x)
        for x, kind, n in moving:
            timeline.overwrite(x.moved(shift), timeline.tracks[kind][n + side - 1])
        return True

    def SetClipEnabled(self, enabled: bool) -> bool:
        self.timeline.project.touch("SetClipEnabled")
        if self.timeline.GetIsTrackLocked(*self.timeline.track_of(self)):
            return False
        self.enabled = enabled
        return True

    def SetClipColor(self, color: str) -> bool:
        self.timeline.project.touch("SetClipColor")
        return True

    def SetFades(self, fades: dict[str, int]) -> bool:
        self.timeline.project.touch("SetFades")
        return max(fades.values()) <= self.end - self.start

    def AddTransition(self, options: dict[str, Any]) -> FakeItem | None:
        self.timeline.project.touch("AddTransition")
        half = options.get("duration", 24) // 2
        if self.rest("right") < half:
            return None
        kind, index = self.timeline.track_of(self)
        at = self.end - self.timeline.start
        return self.timeline.put("transition", at - half, at + half, index, on=kind, name=options["type"])


class FakeFolder:
    def __init__(self, clips: list[FakeClip]) -> None:
        self.clips = clips

    def GetName(self) -> str:
        return "Master"

    def GetClipList(self) -> list[FakeClip]:
        return self.clips

    def GetSubFolderList(self) -> list[Any]:
        return []


class FakeMediaPool:
    def __init__(self, project: FakeProject) -> None:
        self.project = project
        self.root = FakeFolder([FakeClip("A.mxf")])

    def GetRootFolder(self) -> FakeFolder:
        for clip in self.root.clips:
            clip.project = self.project
        return self.root

    def _add(self, timeline: FakeTimeline) -> FakeTimeline:
        self.project.timelines.append(timeline)
        self.project.current = timeline
        return timeline

    def CreateEmptyTimeline(self, name: str, timecode: str | None = None) -> FakeTimeline | None:
        self.project.touch("CreateEmptyTimeline")
        self.project.log.append(("CreateEmptyTimeline", name, timecode))
        if name in self.project.names:
            return None
        timeline = FakeTimeline(self.project, name, None)
        timeline.start = timeline.playhead = count(timecode or "01:00:00:00", *timeline._base)
        return self._add(timeline)

    def CreateTimelineFromClips(self, name: str, infos: list[dict[str, Any]]) -> FakeTimeline | None:
        self.project.touch("CreateTimelineFromClips")
        self.project.log.append(("CreateTimelineFromClips", name, [i["mediaPoolItem"].name for i in infos]))
        if name in self.project.names:
            return None
        timeline = self._add(FakeTimeline(self.project, name, None, 86400))
        self._place(timeline, infos)
        return timeline

    def AppendToTimeline(self, infos: list[dict[str, Any]]) -> list[FakeItem | None]:
        self.project.touch("AppendToTimeline", *infos)
        self.project.log.append(
            ("AppendToTimeline", self.project.current.name, [i["mediaPoolItem"].name for i in infos])
        )
        return self._place(self.project.current, infos)

    def _place(self, timeline: FakeTimeline, infos: list[dict[str, Any]]) -> list[FakeItem | None]:
        added: list[FakeItem | None] = []
        for info in infos:
            clip, index, media = info["mediaPoolItem"], info.get("trackIndex", 1), info.get("mediaType")
            if not clip.picture and not clip.sounds:  # a subtitle file
                added.append(timeline.put("generator", 0, 48, on="subtitle", name="a line"))
                continue
            still = clip.frames == 1
            kinds = ["video"] * (clip.picture and media != 2) + ["audio"] * (len(clip.sounds) if media != 1 else 0)
            per, fields = timeline.rate / exact(clip.fps), timeline.fields if clip.picture else 1
            whole = {kind: clip.between_points(kind) for kind in kinds}
            if len(set(whole.values())) > 1 and not still and not info.keys() & {"startFrame", "endFrame"}:
                at, begin = info.get("recordFrame", timeline.GetEndFrame()), min(whole.values())[0]
                for n, (first, last) in enumerate(whole.values(), 1):  # each by its own points
                    own = {"mediaType": n, "startFrame": first, "endFrame": last, "recordFrame": at + int((first - begin) * per)}
                    parts = self._place(timeline, [{**info, **own}])
                    added += parts if n == 1 else []
                continue
            first, last = whole[kinds[0]] if kinds and not info.keys() & {"startFrame", "endFrame"} else (0, clip.frames)
            first, last = (0, 1) if still else (info.get("startFrame", first), info.get("endFrame", last))
            length = 120 if still else self.project.rounding((last - first) * per / fields)
            there = {kind: len(tracks) for kind, tracks in timeline.tracks.items()}
            if last <= first or any(index > there[kind] for kind in kinds):
                added.append(None)
                continue
            places = [(kind, index + n - kinds.index(kind)) for n, kind in enumerate(kinds)]
            for kind, n in places:
                if n > len(timeline.tracks[kind]):
                    timeline._add_track(kind, clip.sounds[0])
            if self.project.leaves_new_tracks_empty:
                places = [(kind, n) for kind, n in places if n <= there[kind]]
            places = [place for place in places if not timeline.GetIsTrackLocked(*place)]
            others = [x for kind, n in places for x in timeline.tracks[kind][n - 1] if x.kind != "transition"]
            asked = info.get("recordFrame", max((x.end for x in others), default=timeline.GetEndFrame()))
            start, end = asked, asked + max(1, length) * fields
            for x in sorted(others, key=lambda x: x.start):
                start = x.end if x.start <= start < x.end else start
            end = min([x.start for x in others if x.start > start] + [end])
            if start >= end or not places:
                added.append(None)
                continue
            new = [FakeItem(timeline, kind, start, end, clip, first + (start - asked) / per) for kind, _ in places]
            for item, (kind, n) in zip(new, places):
                if still:  # as measured: it could begin an hour earlier, and go on for fifteen more
                    item.source, item.material = Fraction(3600 * 24), 60000 * 24
                item.mates = [x for x in new if x is not item]
                timeline.overwrite(item, timeline.tracks[kind][n - 1])
            added.append(new[0])
        return added

    def DeleteClips(self, clips: list[FakeClip]) -> bool:
        self.project.touch("pool.DeleteClips")
        self.root.clips = [clip for clip in self.root.clips if clip not in clips]
        return True

    def DeleteTimelines(self, timelines: list[FakeTimeline]) -> bool:
        self.project.touch("DeleteTimelines")
        self.project.log.append(("DeleteTimelines", [t.name for t in timelines]))
        if self.project.refuses_to_delete:
            return False
        self.project.timelines = [t for t in self.project.timelines if t not in timelines]
        if self.project.current in timelines:
            self.project.current = self.project.timelines[-1] if self.project.timelines else None
        return True

    def ImportTimelineFromFile(self, path: str, options: dict[str, Any]) -> FakeTimeline | None:
        self.project.touch("ImportTimelineFromFile")
        document = Path(path).read_text(encoding="utf-8")
        self.project.log.append(("ImportTimelineFromFile", options["timelineName"], Path(path).suffix))
        self.project.imported.append((path, document))
        if self.project.refuses_to_import:
            return None
        fmt, start = _read_document(document)
        project = self.project
        followed = any(t.own is None for t in project.timelines)
        project.settings.update({key: fmt[key] for key in (SIZE if followed else FORMAT)})
        project.settings.update({out: fmt[key] for out, key in zip(OUTPUT_SIZE, SIZE)})
        if not followed:
            project.settings["timelinePlaybackFrameRate"] = f"{fmt['timelineFrameRate']:g}"
        same = all(project.settings[key] == fmt[key] for key in FORMAT)
        timeline = FakeTimeline(project, options["timelineName"], None if same else fmt, start)
        timeline.audio = ["mono"]
        project.spoil(timeline)
        return self._add(timeline)


def _read_document(document: str) -> tuple[dict[str, Any], int]:
    """Format and first frame of an imported file, in the units that Resolve reports."""
    root = ElementTree.fromstring(document.split("?>", 1)[1])
    if root.tag == "xmeml":
        sequence = root.find("sequence")
        picture = sequence.find("media/video/format/samplecharacteristics")
        nominal, ntsc = int(sequence.findtext("rate/timebase")), sequence.findtext("rate/ntsc") == "TRUE"
        fields = 1 if picture.findtext("fielddominance") == "none" else 2
        drop = sequence.findtext("timecode/displayformat") == "DF"
        width, height = picture.findtext("width"), picture.findtext("height")
        start = int(sequence.findtext("timecode/frame")) * fields
    else:
        picture = root.find("resources/format")
        numerator, denominator = (int(n) for n in picture.get("frameDuration").rstrip("s").split("/"))
        nominal, ntsc, fields = round(denominator / numerator), numerator == 1001, 1
        drop = root.find(".//sequence").get("tcFormat") == "DF"
        width, height, start = picture.get("width"), picture.get("height"), 0
    nominal *= fields
    rate = NTSC_RATES[nominal] if ntsc else float(nominal)
    return {
        "timelineResolutionWidth": width,
        "timelineResolutionHeight": height,
        "timelineFrameRate": rate,
        "timelineDropFrameTimecode": "1" if drop else "0",
        "timelineInterlaceProcessing": "1" if fields == 2 else "0",
    }, start


class FakeProject:
    """`log` lists the calls that create or change timelines, `imported` every file that was imported.

    `calls` lists every change with the time and the arguments, `unpaced` those that came past ResolveClient.change.
    """

    def __init__(
        self, fps: float = 24.0, size: tuple[int, int] = (3840, 2160), drop: bool = False, interlaced: bool = False
    ) -> None:
        self.settings: dict[str, Any] = {
            "timelineFrameRate": fps,
            "timelineDropFrameTimecode": "1" if drop else "0",
            "timelineInterlaceProcessing": "1" if interlaced else "0",
            **dict(zip(SIZE, map(str, size))),
            **dict(zip(OUTPUT_SIZE, map(str, size))),
            "timelineOutputResMatchTimelineRes": "1",
            "timelinePlaybackFrameRate": f"{fps:g}",
            "colorScienceMode": "davinciYRGB",
        }
        self.timelines: list[FakeTimeline] = []
        self.current: FakeTimeline | None = None
        self.pool = FakeMediaPool(self)
        self.log: list[tuple[Any, ...]] = []
        self.imported: list[tuple[str, str]] = []
        self.calls: list[tuple[Any, ...]] = []
        self.unpaced: list[str] = []
        self.paced = False
        self.refuses_to_import = self.refuses_to_delete = self.refuses_to_edit = False
        self.leaves_new_tracks_empty = self.closes_the_first_gap_first = False
        self.rounding: Any = math.floor  # how a length comes out between two frame rates
        self.spoil: Any = lambda timeline: None  # makes something else of an imported timeline

    def touch(self, name: str, *args: Any) -> None:
        """Called by everything that changes something."""
        self.calls.append((name, time.perf_counter(), *args))
        if not self.paced:
            self.unpaced.append(name)

    def add(self, name: str, **own: Any) -> FakeTimeline:
        """A timeline that was there before. Without settings of its own it follows the project."""
        timeline = FakeTimeline(self, name, None)
        if own:
            timeline.detach(**own)
        timeline.start = timeline.playhead = count("01:00:00:00", *timeline._base)
        self.timelines.append(timeline)
        self.current = timeline
        return timeline

    @property
    def names(self) -> list[str]:
        return [t.name for t in self.timelines]

    def GetSettings(self) -> dict[str, Any]:
        return dict(self.settings)

    def SetSettings(self, values: dict[str, Any]) -> bool:
        self.touch("project.SetSettings")
        self.log.append(("project.SetSettings", dict(values)))
        return all([self._set(key, value) for key, value in values.items()])

    def _set(self, key: str, value: Any) -> bool:
        if key == "timelinePlaybackFrameRate" or not _accepts(self.settings, key, value):
            return False
        if key == "timelineFrameRate":
            if not isinstance(value, str) or any(t.own is None for t in self.timelines):
                return False
            self.settings.update(timelineFrameRate=float(value), timelineDropFrameTimecode="0")
            return True
        self.settings[key] = str(value)
        if key in SIZE:
            self.settings[OUTPUT_SIZE[SIZE.index(key)]] = str(value)
        return True

    def GetMediaPool(self) -> FakeMediaPool:
        return self.pool

    def GetCurrentTimeline(self) -> FakeTimeline | None:
        return self.current

    def SetCurrentTimeline(self, timeline: FakeTimeline) -> bool:
        self.touch("SetCurrentTimeline")
        self.log.append(("SetCurrentTimeline", timeline.name))
        self.current = timeline
        return True

    def GetTimelineCount(self) -> int:
        return len(self.timelines)

    def GetTimelineByIndex(self, index: int) -> FakeTimeline | None:
        return self.timelines[index - 1] if 1 <= index <= len(self.timelines) else None


class ResolveTest(unittest.TestCase):
    """Runs the tools of the server against a FakeProject, never against the real application."""

    #: Seconds between two changes. There is nothing to wait for here.
    pause = 0.0

    def open(self, project: FakeProject) -> FakeProject:
        resolve = mock.Mock(spec=["GetVersionString", "GetProjectManager"])
        resolve.GetVersionString.return_value = "21.1.2"
        resolve.GetProjectManager.return_value.GetCurrentProject.return_value = project
        with mock.patch.dict(os.environ, RESOLVE_MCP_ALLOW_WRITE="1"):
            client = ResolveClient()
        client._resolve = resolve
        client._load_module = mock.Mock(side_effect=AssertionError("The tests must not connect to Resolve."))
        client.PAUSE = self.pause
        change = client.change

        def paced(call: Any, *args: Any) -> Any:
            return change(self._paced(project, call), *args)

        client.change = paced
        patcher = mock.patch.object(server, "client", client)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(lambda: self.assertEqual(project.unpaced, [], "changes that came past ResolveClient.change"))
        return project

    @staticmethod
    def _paced(project: FakeProject, call: Any) -> Any:
        def watched(*args: Any) -> Any:
            project.paced = True
            try:
                return call(*args)
            finally:
                project.paced = False

        return watched

    def timeline(self, fps: float, drop: bool = False, interlaced: bool = False) -> FakeTimeline:
        """A project with one timeline in the given format, starting at one hour, and a clip of the same rate."""
        project = self.open(FakeProject(fps=fps, size=(1920, 1080), drop=drop, interlaced=interlaced))
        project.pool.root.clips = [FakeClip("A.mxf", round(fps / 2, 3) if interlaced else fps, 3000)]
        return project.add("cut")
