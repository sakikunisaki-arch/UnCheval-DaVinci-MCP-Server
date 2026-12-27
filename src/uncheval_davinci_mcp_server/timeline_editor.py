"""Edits that are checked before Resolve is asked, and read back afterwards.

Blackmagic does not document what a scripted edit does to the clips around it, and Resolve reports
success for a good deal that nobody asked for. Measured with Resolve Studio 21.1.2 on 2026-12-25:

* Placing never overwrites. What is taken, on any track that the clip needs, is left out of it: the
  clip begins later, ends earlier, or is not placed at all.
* A clip without a position goes behind the last clip of its tracks, even if the clip that was named
  before it was sent into a gap. So every clip is given a position here.
* The picture goes to the given track, and each sound of the clip to an audio track of its own, from
  that number on. Resolve adds audio tracks that are missing, but one of them stayed empty.
* Moving a clip, or pulling out one of its edges, does overwrite. A longer clip is split.
* Resolve takes 23.976 and 24, 29.97 and 30, 59.94 and 60 for one another. It then places a part of
  the material that is a thousandth of its timecode away from the one that was asked for.
* Trimming linked clips in one call gives all of them the same rest of material. If the sound began
  before its picture, the two begin together afterwards, and one of them even gets longer. The change
  is cut down to whole frames, and at another frame rate the rest of material has a fraction. Without
  enough material a clip gets as long as it can.
* Deleting takes only the clips that were named. A ripple delete cuts their time out of every track.
* A sound file has the rate of the project, which its frames are counted in. Its length is told in the
  rate of the timeline that is open, and it gets just as long there. So it may end between the two
  fields of a frame (measured on 2026-12-26).
* Without a range a clip goes from its In to its Out point. The picture and the sound have points of
  their own. Where these do not begin together, one of the two is placed behind the position by as much
  (measured on 2026-12-26).
* Closing a gap pulls everything from its beginning on forward, markers too. Those inside land on what
  was in front of it and take the place of markers there, or are gone if that would be before the
  timeline. The last gap is closed first, so a marker that gets in front of an earlier one stays there.
  Locked tracks do not count, and do not hold markers back. Where only these go on behind all other
  clips, that time is taken away like a gap (measured on 2026-12-26).
* A locked track is left as it is. Placing and deleting do the rest all the same. Moving and trimming
  do nothing at all if one of the linked clips is on a locked track.

So a request that would end in any of this is refused here before anything has changed (ValueError),
and whatever comes out differently in spite of that is told to the caller.
"""

from __future__ import annotations

import json
import math
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from fractions import Fraction
from typing import TYPE_CHECKING, Any

from uncheval_davinci_mcp_server.resolve_client import (
    VALID_TRACK_TYPES,
    frames_to_seconds,
    is_interlaced,
    parse_fps,
    rate_base,
    rate_family,
    safe_call,
    timecode_to_frames,
    track_count,
    track_items,
)

if TYPE_CHECKING:
    from uncheval_davinci_mcp_server.resolve_client import ResolveClient

Track = tuple[str, int]  # such as ("video", 1)


class ReadbackError(RuntimeError):
    """Resolve received the change but its result could not be verified."""


@dataclass(frozen=True)
class Piece:
    """Anything that lies on a track, as it was when it was read. It may be gone by now."""

    id: str
    track: Track
    exact_start: float
    exact_end: float
    name: str
    is_transition: bool
    item: Any

    @classmethod
    def read(cls, item: Any, track: Track) -> Piece:
        if track[0] == "audio":
            start, end = float(item.GetStart(True)), float(item.GetEnd(True))
            if not math.isfinite(start) or not math.isfinite(end):
                raise ValueError("Could not read the audio clip's position.")
        else:
            start, end = int(round(item.GetStart())), int(round(item.GetEnd()))
        is_transition = safe_call(item, "GetType", "") == "transition"
        return cls(item.GetUniqueId(), track, start, end, safe_call(item, "GetName", ""), is_transition, item)

    @property
    def start(self) -> int:
        # Only round outwards for occupied frames, after moving by the exact distance.
        return math.floor(round(self.exact_start, 3))

    @property
    def end(self) -> int:
        return math.ceil(round(self.exact_end, 3))

    @property
    def length(self) -> int:
        return self.end - self.start


@dataclass
class Outcome:
    """What an edit came to. Without a problem it is exactly what was asked for."""

    problem: str = ""
    warnings: list[str] = field(default_factory=list)
    items: list[Any] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Material:
    """A clip of the media pool, as far as it matters for placing it."""

    item: Any
    name: str
    rate: Fraction | None  # exact frames per second, None if unknown
    ntsc: bool | None  # the family of the rate, see rate_family
    frames: int  # 1 for a still, 0 if Resolve does not tell
    has_picture: bool
    sounds: int  # audio tracks that it takes up
    sounds_known: bool
    marks: dict[str, dict[str, int]]  # In and Out points of its "video" and "audio", which count without a range
    seconds: Fraction | None = None  # of a sound file, since that is more exact than its frames

    @classmethod
    def read(cls, item: Any, open_fps: float | None = None) -> Material:
        """Without the rate of the timeline that is open, the length of a sound file stays unknown."""
        props = safe_call(item, "GetClipProperty", {})
        props = props if isinstance(props, dict) else {}
        fps = parse_fps(props.get("FPS") or None, default=0.0)
        rate, ntsc = rate_family(fps) if fps else (None, None)
        channels, has_picture = str(props.get("Audio Ch") or "").strip(), bool(props.get("Resolution"))
        shown_in, seconds = fps if has_picture else open_fps, None
        try:
            frames = int(float(props.get("Frames") or 0))
            if not frames and rate and shown_in:  # sound files only have a length
                length = str(props.get("Duration") or "")
                seconds = timecode_to_frames(length, rate_base(shown_in)[0], ";" in length) / rate_family(shown_in)[0]
                frames = int(seconds * rate)
        except ValueError:
            frames = 0
        try:
            sounds = len(json.loads(safe_call(item, "GetAudioMapping", "{}")).get("track_mapping") or {})
        except (ValueError, AttributeError):
            sounds = 0
        marks = safe_call(item, "GetMarkInOut", {})
        return cls(
            item=item,
            name=item.GetName(),
            rate=rate,
            ntsc=ntsc,
            frames=frames,
            has_picture=has_picture,
            # A picture that says nothing about its sound, such as a nested timeline, may have some.
            sounds=sounds or int(channels != "0" if channels else has_picture),
            sounds_known=bool(sounds) or channels == "0",
            marks={kind: points or {} for kind, points in marks.items()} if isinstance(marks, dict) else {},
            seconds=seconds,
        )

    def conflict(self, timeline_fps: float) -> str:
        """Why this clip must not go on a timeline at that rate. Empty if it may."""
        if not self.has_picture or self.frames <= 1 or self.rate is None or self.ntsc is None:
            return ""  # stills and sound files have no rate of their own
        if self.ntsc == bool(rate_family(timeline_fps)[1]) or (not self.ntsc and self.rate % 25 == 0):
            return ""
        rates = "23.976, 29.97 or 59.94" if self.ntsc else "24, 25, 30, 50 or 60"
        return (
            f"'{self.name}' runs at {round(float(self.rate), 3):g} fps, which does not go with a timeline at "
            f"{timeline_fps:g} fps: Resolve would place another part of the clip than the one asked for. "
            f"Use a timeline at {rates} fps for it."
        )

    def divided(self) -> str:
        """Why picture and sound must not be placed together without a range. Empty if they may."""
        used = {}
        for kind, points in self.marks.items():  # Resolve lists what the clip has, with or without points
            last = points.get("out")
            used[kind] = (points.get("in") or 0, self.frames if last is None else last + 1)
        picture, sound = used.get("video"), used.get("audio")
        if not (self.has_picture and self.sounds and picture and sound) or picture[0] == sound[0]:
            return ""
        return (
            f"'{self.name}' has other In and Out points for its picture (frames {picture[0]} to {picture[1]}) than for "
            f"its sound (frames {sound[0]} to {sound[1]}), so without a range Resolve would place the two apart. "
            "Use edit_add_clips with source_start_frame and source_end_frame, or once for the picture and once for the "
            "sound with media_type."
        )

    def tracks(self, index: int, media_type: str) -> list[Track]:
        """Where it goes: the picture on one track, and its sounds on as many as it has."""
        picture = [("video", index)] if self.has_picture and media_type != "audio" else []
        return picture + [("audio", index + n) for n in range(self.sounds) if media_type != "video"]

    def used_range(self, first: int | None, last: int | None) -> tuple[int, int] | None:
        """The frames to use, without the last number. None if only Resolve knows them."""
        if self.frames <= 1 or (any(self.marks.values()) and first is None and last is None):
            return None
        start, end = first or 0, self.frames if last is None else last
        if not 0 <= start < end <= self.frames:
            raise ValueError(
                f"Frames {start} to {end} are not in '{self.name}', which has the frames 0 to {self.frames} "
                "(source_end_frame itself is not used). Nothing was placed."
            )
        return start, end


@dataclass(frozen=True)
class Placing:
    """One clip that is to be placed."""

    material: Material
    info: dict[str, Any]  # what Resolve is told about it, apart from the position
    tracks: list[Track]
    length: int | None  # in counts of the timeline, None if only Resolve knows it
    tolerance: int  # for the rounding between two frame rates, and for sound that ends within a frame


class TimelineEditor:
    """Edits one timeline. Positions and lengths are in Resolve's count, which is fields if it is interlaced."""

    def __init__(self, client: ResolveClient, timeline: Any) -> None:
        self.client, self.timeline = client, timeline
        self.fps = client.get_timeline_fps(timeline)
        self.unit = 2 if is_interlaced(timeline.GetSettings() or {}) else 1  # counts per frame
        self.start = int(round(timeline.GetStartFrame()))

    # ------------------------------------------------------------------
    # Reading the tracks
    # ------------------------------------------------------------------
    def _track_counts(self) -> dict[str, int]:
        return {kind: track_count(self.timeline, kind) for kind in VALID_TRACK_TYPES}

    def _all_tracks(self) -> list[Track]:
        return [(kind, n) for kind, count in self._track_counts().items() for n in range(1, count + 1)]

    def read(self, tracks: Iterable[Track] | None = None) -> dict[str, Piece]:
        """What lies on these tracks, or on all of them. Tracks that do not exist are empty."""
        counts = self._track_counts()
        found: dict[str, Piece] = {}
        if tracks is None:
            tracks = [(kind, n) for kind, count in counts.items() for n in range(1, count + 1)]
        for track in dict.fromkeys(tracks):
            kind, index = track
            if not 1 <= index <= counts[kind]:
                continue  # Resolve can add tracks during a move or placement.
            for item in track_items(self.timeline, kind, index, counts[kind]):
                piece = Piece.read(item, track)
                if not piece.id or piece.id in found:
                    raise ValueError(f"Missing or duplicate clip ID on {self._names([track])}.")
                found[piece.id] = piece
        return found

    def _read_back(
        self, tracks: Iterable[Track] | None, as_asked: Callable[[dict[str, Piece]], bool]
    ) -> dict[str, Piece]:
        """The tracks after a change. If it is not as asked, Resolve gets a little more time to finish."""
        tracks = None if tracks is None else list(tracks)
        self.client.settle()
        retries = 2
        while True:
            try:
                now = self.read(tracks)
            except Exception as exc:
                if not retries:
                    raise ReadbackError(
                        "The edit may already have been applied. Check the timeline in Resolve before retrying. "
                        f"Could not verify the result: {exc}"
                    ) from exc
            else:
                if not retries or as_asked(now):
                    return now
            retries -= 1
            self.client.wait()

    def _group(self, item: Any, track: Track, with_linked: bool = True) -> list[Piece]:
        """The clip and, if wanted, everything that is linked to it."""
        group = [Piece.read(item, track)]
        for other in (item.GetLinkedItems() or []) if with_linked else []:
            kind, index = other.GetTrackTypeAndIndex()[:2]
            group.append(Piece.read(other, (str(kind), int(index))))
        return list({piece.id: piece for piece in group}.values())

    @staticmethod
    def _under(pieces: Iterable[Piece], stretches: Iterable[tuple[Track, int, int]]) -> list[Piece]:
        """The clips that reach into any of these stretches of time on a track."""
        stretches = list(stretches)

        def reaches_in(p: Piece) -> bool:
            return any(p.track == track and p.start < end and p.end > start for track, start, end in stretches)

        return [p for p in pieces if not p.is_transition and reaches_in(p)]

    # ------------------------------------------------------------------
    # Words for the answer
    # ------------------------------------------------------------------
    def _seconds(self, position: int) -> float:
        return frames_to_seconds(position - self.start, self.fps)

    def _amount(self, counts: int) -> str:
        return f"{counts} {'fields' if self.unit == 2 else 'frames'} ({frames_to_seconds(counts, self.fps)} s)"

    def describe(self, pieces: Iterable[Piece], most: int = 5) -> str:
        """Clips by name, track and seconds from the start of the timeline."""
        return self._listed(
            [
                f"'{p.name}' on {p.track[0]} {p.track[1]} ({self._seconds(p.start)}-{self._seconds(p.end)} s)"
                for p in pieces
            ],
            most,
        )

    @staticmethod
    def _listed(texts: list[str], most: int) -> str:
        return ", ".join(texts[:most] + ([f"{len(texts) - most} more"] if len(texts) > most else []))

    @staticmethod
    def _names(tracks: Iterable[Track]) -> str:
        return ", ".join(f"{kind} {index}" for kind, index in tracks)

    # ------------------------------------------------------------------
    # Checks before an edit
    # ------------------------------------------------------------------
    def _locked(self, tracks: Iterable[Track]) -> list[Track]:
        there = self._all_tracks()
        locked = []
        for track in dict.fromkeys(tracks):
            if track not in there:  # Resolve may add tracks during placement or a move.
                continue
            try:
                state = self.timeline.GetIsTrackLocked(*track)
            except Exception:
                state = None
            if not isinstance(state, bool):
                raise ValueError(f"Could not read the lock state of {self._names([track])}. Nothing was changed.")
            if state:
                locked.append(track)
        return locked

    def refuse_locked(self, tracks: Iterable[Track]) -> None:
        if locked := self._locked(tracks):
            raise ValueError(
                f"Locked: {self._names(locked)}. Nothing was changed. Ask the user before unlocking a track, "
                "it may be locked on purpose."
            )

    def refuse_missing(self, track: Track) -> None:
        count = self._track_counts()[track[0]]
        if not 1 <= track[1] <= count:
            raise ValueError(
                f"There is no {track[0]} track {track[1]}, the timeline has {count}. "
                "Nothing was changed. Add tracks with timeline_manage_track."
            )

    # ------------------------------------------------------------------
    # Placing
    # ------------------------------------------------------------------
    def place(
        self,
        materials: list[Material],
        at: int | None = None,
        track_index: int | None = None,
        first: int | None = None,
        last: int | None = None,
        media_type: str = "all",
    ) -> Outcome:
        """Place clips one behind the other, at a position or behind what is on their tracks."""
        whole = first is None and last is None and media_type == "all"
        for material in materials:
            if reason := material.conflict(self.fps) or (material.divided() if whole else ""):
                raise ValueError(f"{reason} Nothing was placed.")
        if any(not (m.has_picture or m.sounds) for m in materials):
            return self._place_unchecked(materials, at, track_index, first, last, media_type)

        index = 1 if track_index is None else track_index
        placings = [self._placing(m, index, first, last, media_type) for m in materials]
        tracks = list(dict.fromkeys(track for p in placings for track in p.tracks))
        for track in tracks:
            if track[1] == index:  # Resolve adds the audio tracks behind it
                self.refuse_missing(track)
        self.refuse_locked(tracks)
        there, before = self._all_tracks(), self.read(tracks)
        if at is None:
            at = self._behind(before)
        elif at < self.start:
            raise ValueError(
                f"Frame {at} is before the start of the timeline (frame {self.start}). Nothing was placed."
            )
        self._refuse_taken(placings, before, at)

        starts, items = self._append(placings, at)
        now = self._read_back(tracks, lambda pieces: not self._absent(placings, starts, before, pieces))
        new = [p for p in now.values() if p.id not in before]
        outcome, wrong = Outcome(items=items), self._absent(placings, starts, before, now)
        if any(track in there for track in wrong):
            outcome.problem = (
                f"Not placed as asked, from {self._seconds(at)} s on {self._names(tracks)}. "
                f"New on the timeline: {self.describe(new) or 'nothing'}."
            )
        elif wrong:
            outcome.warnings.append(
                f"Sound is missing on {self._names(wrong)}, which did not exist before. "
                "To get it, delete the new clips, make sure that the track is there, and place them again."
            )
        open_ended = [(p.tracks[0], start) for p, start in zip(placings, starts) if p.length is None]
        next_ones = {(p.track, p.start) for p in before.values()}
        if cut := [n for n in new if (n.track, n.start) in open_ended and (n.track, n.end) in next_ones]:
            outcome.warnings.append(
                f"Ends where the next clip begins, it may have been cut there: {self.describe(cut)}."
            )
        return outcome

    def _placing(self, material: Material, index: int, first: int | None, last: int | None, media_type: str) -> Placing:
        tracks = material.tracks(index, media_type)
        if not tracks:
            missing = "sound" if media_type == "audio" else "picture"
            raise ValueError(f"'{material.name}' has no {missing}. Nothing was placed.")
        used = material.used_range(first, last)
        if used and (first is not None or last is not None):
            first, last = used
        info = {"mediaPoolItem": material.item, "startFrame": first, "endFrame": last, "trackIndex": index}
        if media_type != "all":
            info["mediaType"] = 1 if media_type == "video" else 2
        length, tolerance = None, 0
        if used and material.rate:
            seconds = (used[1] - used[0]) / material.rate
            if material.has_picture:
                rate = rate_family(self.fps / self.unit)[0]
                length = max(1, int(seconds * rate)) * self.unit
                tolerance = 0 if rate == material.rate else self.unit
            else:  # it also ends between two fields
                if first is None and last is None:
                    seconds = material.seconds or seconds
                length, tolerance = max(1, int(seconds * rate_family(self.fps)[0])), self.unit
        return Placing(material, {k: v for k, v in info.items() if v is not None}, tracks, length, tolerance)

    def _behind(self, pieces: dict[str, Piece]) -> int:
        """The first whole frame behind these clips, or behind everything if there are none."""
        last_first = sorted(pieces.values(), key=lambda p: -p.end)
        end = next((p.end for p in last_first if not p.is_transition), None)
        return self._whole(max(self.start, int(round(self.timeline.GetEndFrame()))) if end is None else end)

    def _whole(self, position: int) -> int:
        return self.start + math.ceil((position - self.start) / self.unit) * self.unit

    def _refuse_taken(self, placings: list[Placing], before: dict[str, Piece], at: int) -> None:
        """All of the time has to be free, since Resolve silently leaves out what is not."""
        pieces = before.values()
        for n, placing in enumerate(placings):
            name, end = placing.material.name, at + (placing.length or self.unit)
            if taken := self._under(pieces, [(track, at, end) for track in placing.tracks]):
                room, advice = min(p.start for p in taken) - at, "another position or track"
                if room > 0:
                    advice = f"a shorter source range (there is room for {self._amount(room)}), {advice}"
                if placing.tracks[0][0] == "video" and all(p.track[0] == "audio" for p in taken):
                    advice += ", or media_type='video'"
                raise ValueError(
                    f"'{name}' needs {self._seconds(at)}-{self._seconds(end)} s on {self._names(placing.tracks)}, "
                    f"but there is {self.describe(taken)}. Placing does not overwrite, so nothing was placed. "
                    f"Use {advice}."
                )
            if placing.length is None:  # and so nobody knows where the next one would begin
                later = {track for p in placings[n:] for track in p.tracks}
                follows = any(p.track in later and p.end > at and not p.is_transition for p in pieces)
                if follows and n + 1 < len(placings):
                    raise ValueError(
                        f"Only Resolve knows how long '{name}' gets, and there are other clips behind this position. "
                        "Nothing was placed. Place the clips one at a time."
                    )
                return
            at = end

    def _append(self, placings: list[Placing], at: int) -> tuple[list[int], list[Any]]:
        """Place the clips. Returns the position that each one was sent to, and Resolve's new items."""
        append = self.client.get_media_pool().AppendToTimeline
        if all(p.length is not None and not p.tolerance for p in placings):
            starts = [at + sum(p.length or 0 for p in placings[:n]) for n in range(len(placings))]
            infos = [{**p.info, "recordFrame": start} for p, start in zip(placings, starts)]
            return starts, _alive(self.client.change(append, infos))

        starts, items = [], []
        for placing in placings:  # the next one begins where this one really ends
            starts.append(at)
            new = _alive(self.client.change(append, [{**placing.info, "recordFrame": at}]))
            if not new:
                break
            items += new
            at = self._whole(max(int(round(item.GetEnd())) for item in new))
        return starts, items

    @staticmethod
    def _absent(
        placings: list[Placing], starts: list[int], before: dict[str, Piece], now: dict[str, Piece]
    ) -> list[Track]:
        """The tracks on which a clip is not where it was sent to, or not as long as it should be."""
        out = [track for p in placings[len(starts) :] for track in p.tracks]
        for p, start in zip(placings, starts):
            for track in p.tracks if p.material.sounds_known else p.tracks[:1]:
                there = [n.length for n in now.values() if n.id not in before and (n.track, n.start) == (track, start)]
                if not any(p.length is None or abs(length - p.length) <= p.tolerance for length in there):
                    out.append(track)
        return list(dict.fromkeys(out))

    def _place_unchecked(
        self,
        materials: list[Material],
        at: int | None,
        track_index: int | None,
        first: int | None,
        last: int | None,
        media_type: str,
    ) -> Outcome:
        """Subtitle files and the like: nothing tells which tracks they need, so Resolve decides."""
        media = {"video": 1, "audio": 2}.get(media_type)
        given = {"startFrame": first, "endFrame": last, "mediaType": media, "trackIndex": track_index}
        infos = [{"mediaPoolItem": m.item, **{k: v for k, v in given.items() if v is not None}} for m in materials]
        if at is not None:
            infos[0]["recordFrame"] = at
        before = self.read()
        items = _alive(self.client.change(self.client.get_media_pool().AppendToTimeline, infos))
        now = self._read_back(None, lambda pieces: bool(pieces.keys() - before.keys()))
        nothing_new = not now.keys() - before.keys()
        return Outcome("Resolve placed nothing and gave no reason." if nothing_new else "", items=items)

    def missing(self, materials: list[Material]) -> list[str]:
        """The names of the clips that are not on the timeline as often as they were asked for."""
        if not materials:
            return []
        there: Counter[tuple[str, Any]] = Counter()
        for piece in self._read_back(None, lambda pieces: True).values():
            there[piece.track[0], safe_call(safe_call(piece.item, "GetMediaPoolItem"), "GetUniqueId")] += 1
        names = []
        for m in materials:
            if m.has_picture or m.sounds:  # nothing is known about subtitle files and the like
                key = "video" if m.has_picture else "audio", safe_call(m.item, "GetUniqueId")
                there[key] -= 1
                if there[key] < 0:
                    names.append(m.name)
        return names

    # ------------------------------------------------------------------
    # Moving
    # ------------------------------------------------------------------
    def move(
        self, item: Any, track: Track, to: int | None = None, track_index: int | None = None, with_linked: bool = True
    ) -> Outcome:
        """Move a clip, and what is linked to it by the same way."""
        group = self._group(item, track, with_linked)
        shift = 0 if to is None else to - group[0].exact_start
        side = 0 if track_index is None else track_index - track[1]
        goals = [
            replace(p, track=(p.track[0], p.track[1] + side),
                    exact_start=p.exact_start + shift, exact_end=p.exact_end + shift) for p in group
        ]
        alone = "" if len(group) == 1 else " Pass move_linked=False to move only the clip itself."
        for piece, goal in zip(group, goals):
            if goal.track[1] < 1:
                raise ValueError(
                    f"There is no track {goal.track[1]} for {self.describe([piece])}. Nothing was moved.{alone}"
                )
            if shift < 0 and goal.start < self.start:
                raise ValueError(
                    f"{self.describe([piece])} would begin before the start of the timeline (frame {self.start}). "
                    f"Nothing was moved.{alone}"
                )
        tracks = [p.track for p in (*group, *goals)]
        self.refuse_locked(tracks)
        before = self.read(tracks)
        self._refuse_overwrite(before, goals, [(g.track, g.start, g.end) for g in goals])

        position = {k: v for k, v in {"startFrame": to, "trackIndex": track_index}.items() if v is not None}
        done = bool(self.client.change(item.SetPosition, position, with_linked))
        now = self._read_back(tracks, lambda pieces: not self._astray(pieces, goals))
        return Outcome(self._difference(now, goals, done), self._side_effects(before, now, goals))

    def _refuse_overwrite(
        self, before: dict[str, Piece], goals: list[Piece], covered: list[tuple[Track, int, int]]
    ) -> None:
        own = {goal.id for goal in goals}
        if not own <= before.keys():
            raise ValueError("Could not locate all affected clips. Nothing was changed.")
        if taken := self._under((p for p in before.values() if p.id not in own), covered):
            raise ValueError(f"This would overwrite {self.describe(taken)}. Nothing was changed.")

    def _side_effects(
        self, before: dict[str, Piece], now: dict[str, Piece], goals: list[Piece]
    ) -> list[str]:
        """Report unexpected losses even outside the predicted destination."""
        warnings, own = [], {goal.id for goal in goals}
        others = (p for p in before.values() if not p.is_transition and p.id not in own)
        if lost := self._shortened(others, now):
            warnings.append(f"Overwritten, completely or in part: {self.describe(lost)}.")
        gone = [p for p in before.values() if p.is_transition and p.id not in now]
        if len(gone) > sum(p.is_transition and p.id not in before for p in now.values()):
            warnings.append(f"Transitions that are gone: {self.describe(gone)}.")
        return warnings

    @staticmethod
    def _shortened(pieces: Iterable[Piece], now: dict[str, Piece]) -> list[Piece]:
        """Those of them that are gone or have another length."""
        return [p for p in pieces if p.id not in now or now[p.id].length != p.length]

    @staticmethod
    def _astray(now: dict[str, Piece], goals: list[Piece]) -> list[Piece]:
        """The clips that are not where they should be."""
        place = lambda p: (p.track, p.start, p.end)  # noqa: E731
        return [goal for goal in goals if goal.id not in now or place(now[goal.id]) != place(goal)]

    def _difference(self, now: dict[str, Piece], goals: list[Piece], done: bool) -> str:
        """What is not as it was asked for, in words."""
        astray = self._astray(now, goals)
        if not astray:
            return ""
        found = self.describe(now[goal.id] for goal in astray if goal.id in now) or "no longer on these tracks"
        refused = "" if done else "Resolve refused it and gave no reason. "
        return f"{refused}Asked for: {self.describe(astray)}. Now: {found}."

    # ------------------------------------------------------------------
    # Trimming
    # ------------------------------------------------------------------
    def trim(self, item: Any, track: Track, head: int | None, tail: int | None, with_linked: bool = True) -> Outcome:
        """Trim the edges of a clip and of what is linked to it by the same amount. Negative amounts extend.

        Each linked clip keeps its distance to the others: if the sound begins before its picture, it still
        does so afterwards.
        """
        amounts = {"left": head or 0, "right": tail or 0}
        if not any(amounts.values()):
            raise ValueError("That comes to 0 frames, so there is nothing to trim.")
        group = self._group(item, track, with_linked)
        self.refuse_locked(p.track for p in group)
        rests = {side: [self._rest(p, side) for p in group] for side in amounts}
        goals = [replace(p, exact_start=p.exact_start + amounts["left"], exact_end=p.exact_end - amounts["right"]) for p in group]
        alone = "" if len(group) == 1 else " Pass update_linked=False to trim only the clip itself."
        covered = [(p.track, min(p.start, g.start), max(p.end, g.end)) for p, g in zip(group, goals)]
        for n, (piece, goal) in enumerate(zip(group, goals)):
            self._refuse_trim(piece, goal, {side: (amounts[side], rests[side][n]) for side in amounts}, alone)
            # Outward trims run first, so two linked clips must also fit before either is shortened.
            if any(t == goal.track and a < covered[n][2] and b > covered[n][1] for t, a, b in covered[:n]):
                raise ValueError(
                    f"Linked clips on {self._names([goal.track])} would overlap if all of them got longer. "
                    f"Nothing was trimmed.{alone}"
                )

        before = self.read(p.track for p in group)
        self._refuse_overwrite(before, goals, covered)
        offset = lambda side: float(safe_call(item, f"Get{side.title()}Offset", 0.0))  # noqa: E731
        offsets = {side: offset(side) for side in amounts}

        done = True
        for side, by in sorted(amounts.items(), key=lambda pair: pair[1]):  # longer first, a short clip needs the room
            if by and done:
                done = self._trim_edge(group, side, by, rests[side], with_linked)
        now = self._read_back([p.track for p in group], lambda pieces: not self._astray(pieces, goals))

        details: dict[str, Any] = {}
        for side, asked, edge in (("left", head, "start"), ("right", tail, "end")):
            if asked is not None:
                at_goal = (g.id in now and getattr(now[g.id], edge) == getattr(g, edge) for g in goals)
                details[f"{side}_trim_ok"] = all(at_goal)
                details[f"{side}_offset_before"] = offsets[side]
                details[f"{side}_offset_after"] = offset(side)
        warnings = self._side_effects(before, now, goals)
        return Outcome(self._difference(now, goals, done), warnings, details=details)

    def _rest(self, piece: Piece, side: str) -> float:
        """How much material is left outside of an edge. At another frame rate that has a fraction."""
        rest = getattr(piece.item, f"Get{side.title()}Offset")(True)
        if rest is None:
            raise ValueError(
                f"Scripts cannot trim {self.describe([piece])}, as with all generators and subtitles. "
                "Nothing was trimmed. It has to be done in Resolve itself."
            )
        return round(float(rest), 6)  # it comes with some noise, such as 352.0000000000053

    def _refuse_trim(self, piece: Piece, goal: Piece, sides: dict[str, tuple[int, float]], alone: str) -> None:
        """Whatever Resolve would not do, or only in part, with one clip."""
        step = self.unit if piece.track[0] == "video" else 1  # sound may be cut between the fields of a frame
        for side, (by, rest) in sides.items():
            if by % step:
                raise ValueError(
                    f"{by} fields are not a whole number of frames, and a picture can only be trimmed by whole frames. "
                    "Interlaced timelines count two fields per frame, so give an even number. Nothing was trimmed."
                )
            most = max(0, int(rest // step * step))
            if -by > most:
                edge = "before the start" if side == "left" else "behind the end"
                raise ValueError(
                    f"There are only {self._amount(most)} of material {edge} of {self.describe([piece])}, "
                    f"not {self._amount(-by)}. Nothing was trimmed.{alone}"
                )
        if goal.start < min(piece.start, self.start):
            raise ValueError(
                f"{self.describe([piece])} would begin before the start of the timeline. Nothing was trimmed.{alone}"
            )
        if goal.exact_end <= goal.exact_start:
            raise ValueError(f"Nothing would be left of {self.describe([piece])}. Nothing was trimmed.{alone}")

    def _trim_edge(self, group: list[Piece], side: str, by: int, rests: list[float], with_linked: bool) -> bool:
        """One call for all if they have the same rest of material, since that is what it gives them."""
        together = with_linked and all(rest == rests[0] for rest in rests)
        for piece, rest in zip(group[:1] if together else group, rests):
            # Rounded away from the present value, because Resolve cuts the difference down to whole frames.
            value = math.ceil(rest + by) if by > 0 else math.floor(rest + by)
            if not self.client.change(getattr(piece.item, f"Set{side.title()}Offset"), float(value), False, together):
                return False
        return True

    # ------------------------------------------------------------------
    # Deleting
    # ------------------------------------------------------------------
    def delete_silence(self, item: Any, track: Track, options: dict[str, Any]) -> Outcome:
        """The cuts are chosen by Resolve. Compare the target and surrounding tracks after the call."""
        group = self._group(item, track)
        self.refuse_locked(p.track for p in group)
        before = self.read()
        target = group[0]
        if target.id not in before:
            raise ValueError("Could not locate the audio clip. Nothing was changed.")
        others = [p for p in before.values() if p.id != target.id]
        locked = self._locked(p.track for p in others if p.end > target.start)
        done = self.client.change(item.RippleDeleteSilence, options)
        now = self._read_back(None, lambda pieces: bool(self._astray(pieces, [target])))
        outcome = Outcome()
        if not done:
            outcome.problem = "Resolve reported failure. Check the timeline before retrying."
        target_changed = bool(self._astray(now, [target]))
        if not target_changed:
            outcome.warnings.append("No change to the target clip was detected. There may be no silence to remove.")
        if changed := self._astray(now, others):
            outcome.warnings.append(f"Also moved, cut or removed: {self.describe(changed)}.")
        if added := [p for uid, p in now.items() if uid not in before]:
            outcome.warnings.append(f"New on the timeline: {self.describe(added)}.")
        if target_changed or added or changed:
            if locked:
                outcome.warnings.append(f"Check sync with locked tracks: {self._names(locked)}.")
            if left := [p for p in group[1:] if not self._astray(now, [p])]:
                outcome.warnings.append(f"Linked clips did not move or change length. Check sync: {self.describe(left)}.")
        return outcome

    def delete(self, found: list[tuple[Any, Track]], ripple: bool = False, close_gaps: bool = False) -> Outcome:
        """Delete clips, and tell what else is gone, what stayed behind and what did not move along."""
        named = {p.id: p for item, track in found for p in [Piece.read(item, track)]}
        self.refuse_locked(p.track for p in named.values())
        groups = [self._group(item, track) for item, track in found]
        linked = {p.id: p for group in groups for p in group if p.id not in named}
        tracks = None if ripple or close_gaps else [p.track for p in (*named.values(), *linked.values())]
        locked = self._locked(self._all_tracks()) if tracks is None else []
        before = now = self.read(tracks)
        cuts = [(p.start, p.end) for p in named.values()] if ripple else []
        stretches = [(track, *cut) for track in self._all_tracks() for cut in cuts]
        others = [p for p in self._under(before.values(), stretches) if p.id not in named]

        outcome = Outcome()
        if found:
            done = self.client.change(self.timeline.DeleteClips, [item for item, _ in found], ripple)
            now = self._read_back(tracks, lambda pieces: not named.keys() & pieces.keys())
            still = [p for uid, p in now.items() if uid in named]
            outcome.details["deleted"] = not still
            if still:
                refused = "" if done else "Resolve refused it and gave no reason. "
                outcome.problem = f"{refused}Not deleted: {self.describe(still)}."
        strays: list[str] = []
        if close_gaps:
            apart, markers = now, self._markers()
            closed = not outcome.problem and bool(self.client.change(self.timeline.DeleteGaps))
            outcome.details["closed"] = closed
            if not closed and not outcome.problem:
                outcome.problem = "Resolve did not close the gaps and gave no reason. There may be none."
            now = self._read_back(None, lambda pieces: True)
            strays = self._strays(markers, apart, now, locked)

        if not ripple and not outcome.problem and (left := [p for uid, p in linked.items() if uid in now]):
            outcome.warnings.append(f"Still there, although linked to a deleted clip: {self.describe(left)}.")
        # That the sound of a deleted picture is gone as well needs no words.
        sounds = [p for group in groups if group[0].track[0] == "video" for p in group if p.track[0] == "audio"]
        expected = {p.id for p in sounds if any(start <= p.start and p.end <= end for start, end in cuts)}
        if lost := self._shortened([p for p in others if p.id not in expected], now):
            outcome.warnings.append(f"The ripple delete also cut this time out of: {self.describe(lost)}.")
        if moved := [before[uid].start for uid in now.keys() & before.keys() if now[uid].start != before[uid].start]:
            behind = {p.track for p in before.values() if p.end > min(moved)}
            if stuck := [track for track in locked if track in behind]:
                outcome.warnings.append(
                    f"Out of sync with the other tracks from {self._seconds(min(moved))} s on, "
                    f"because locked tracks did not move: {self._names(stuck)}."
                )
        outcome.warnings += strays
        return outcome

    def _markers(self) -> dict[int, str]:
        """The markers of the timeline by their position, in the words of an answer."""
        found = {}
        for frame, about in sorted((self.timeline.GetMarkers() or {}).items()):
            name = about.get("name") or about.get("note")
            found[self.start + int(frame)] = f"{about.get('color')} '{name}'" if name else str(about.get("color"))
        return found

    def _strays(self, markers: dict[int, str], before: dict[str, Piece], now: dict[str, Piece], locked: list[Track]) -> list[str]:
        """Which markers are gone since the gaps were closed, and which do not mark the same as before."""
        pieces = sorted((p for p in before.values() if p.id in now and p.track not in locked), key=lambda p: p.start)
        if not pieces:
            return []
        left, homes, places = self._markers(), {}, {}
        for at, name in markers.items():
            piece = next((p for p in pieces if p.end > at), pieces[-1])  # the one behind it if this is a gap
            to = at + now[piece.id].start - piece.start
            if at >= piece.start or to == at:  # there is no such place for one whose gap is closed
                homes[at] = to
            if left.get(to) == name:
                places[at] = to
                del left[to]  # so that no other one that looks the same is taken to be there
        for at, name in markers.items():  # not all of them have to go as far as the clips
            alike = [n for n in left if left[n] == name]
            if at not in places and alike:
                places[at] = alike[0]
                del left[alike[0]]
        gone = [f"{name} ({self._seconds(at)} s)" for at, name in markers.items() if at not in places]
        moved = [
            f"{name} (from {self._seconds(at)} to {self._seconds(places[at])} s)"
            for at, name in markers.items()
            if at in places and places[at] != homes.get(at)
        ]
        texts = {
            "Markers that are gone since the gaps were closed (times before that)": gone,
            "Markers that now mark something else": moved,
        }
        return [f"{text}: {self._listed(names, 20)}." for text, names in texts.items() if names]

    def delete_track(self, track: Track) -> Outcome:
        """Delete a track, and tell which clips went with it."""
        self.refuse_missing(track)
        self.refuse_locked([track])
        if track[0] != "subtitle" and self._track_counts()[track[0]] == 1:
            raise ValueError(f"Resolve does not delete the last {track[0]} track. Nothing was changed.")
        lost = [p for p in self.read([track]).values() if not p.is_transition]
        if not self.client.change(self.timeline.DeleteTrack, *track):
            return Outcome("Resolve did not delete the track and gave no reason.")
        return Outcome(warnings=[f"Deleted with the track: {self.describe(lost)}."] if lost else [])


def _alive(items: Iterable[Any] | None) -> list[Any]:
    """Resolve's answer without the entries for clips that it did not place."""
    return [item for item in items or [] if safe_call(item, "GetStart") is not None]
