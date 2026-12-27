"""DaVinci Resolve Studio Scripting API wrapper with auto-reconnect and LLM-friendly helpers."""

from __future__ import annotations

import logging
import math
import os
import re
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any
from xml.sax.saxutils import escape as xml_escape

logger = logging.getLogger(__name__)

def get_default_resolve_paths() -> tuple[str, str]:
    """Return platform-appropriate default (RESOLVE_SCRIPT_API, RESOLVE_SCRIPT_LIB) paths."""
    if sys.platform == "darwin":
        return (
            "/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting",
            "/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Libraries/Fusion/fusionscript.so",
        )
    if sys.platform.startswith("linux"):
        return (
            "/opt/resolve/Developer/Scripting",
            "/opt/resolve/libs/Fusion/fusionscript.so",
        )
    return (
        r"C:\ProgramData\Blackmagic Design\DaVinci Resolve\Support\Developer\Scripting",
        r"C:\Program Files\Blackmagic Design\DaVinci Resolve\fusionscript.dll",
    )


DEFAULT_RESOLVE_SCRIPT_API, DEFAULT_RESOLVE_SCRIPT_LIB = get_default_resolve_paths()

VALID_PAGES = ("media", "photo", "cut", "edit", "fusion", "color", "fairlight", "deliver")
VALID_TRACK_TYPES = ("video", "audio", "subtitle")
VALID_SCAN_TYPES = ("progressive", "interlaced")

# Frame rates of interlaced video. Resolve counts their fields: 25 -> 50i, 29.97 -> 59.94i, 30 -> 60i.
INTERLACED_FRAME_RATES = (25.0, 29.97, 30.0)
FPS_TOLERANCE = 0.015

# Settings that make up the format of a timeline, in the order in which a project accepts them back.
TIMELINE_FORMAT_KEYS = (
    "timelineResolutionWidth",
    "timelineResolutionHeight",
    "timelineInterlaceProcessing",
    "timelineDropFrameTimecode",
    "timelineFrameRate",
)


class ResolveConnectionError(RuntimeError):
    """Raised when DaVinci Resolve cannot be reached."""


class ResolveNotFoundError(LookupError):
    """Raised when a requested Resolve object (bin, clip, timeline, item) is not found."""


@dataclass(frozen=True)
class ProjectState:
    """The open project before a timeline is created, to check and undo what the creation changes."""

    settings: dict[str, Any]
    timeline_ids: frozenset[str]
    current_id: str | None
    current_timeline: Any = field(compare=False)  # Resolve can return a new handle for the same ID.

    @property
    def size(self) -> tuple[int, int]:
        return (
            int(self.settings.get("timelineResolutionWidth") or 1920),
            int(self.settings.get("timelineResolutionHeight") or 1080),
        )


def track_count(timeline: Any, kind: str) -> int:
    count = timeline.GetTrackCount(kind)
    if type(count) is not int or count < 0:
        raise ValueError(f"Could not read the number of {kind} tracks.")
    return count


def track_items(timeline: Any, kind: str, index: int, count: int) -> list[Any]:
    """Resolve can return None for both an empty track and a failed read."""
    items = timeline.GetItemListInTrack(kind, index)
    if items is None:
        uid = timeline.GetUniqueId()
        items = timeline.GetItemListInTrack(kind, index)
        if (not isinstance(uid, str) or not uid.strip() or not 1 <= index <= count
                or track_count(timeline, kind) != count or timeline.GetUniqueId() != uid):
            raise ValueError(f"Could not read the clips on {kind} {index}.")
        if items is None:
            return []
    return items


class ResolveClient:
    """Manages connection and high-level lookups against a running DaVinci Resolve Studio instance."""

    #: Seconds between two changes. Resolve 21.1.2 crashed when a track was deleted 0.016 s after
    #: some clips. With 0.3 s in between it never did.
    PAUSE = 0.3

    def __init__(self) -> None:
        self.allow_write = os.environ.get("RESOLVE_MCP_ALLOW_WRITE") == "1"
        self._dvr_module: Any = None
        self._resolve: Any = None
        self._changed_at = -math.inf
        self.change_pending = False

    def require_write(self) -> None:
        if not self.allow_write:
            raise PermissionError("This server is read-only. Nothing was changed.")

    def change(self, call: Callable[..., Any], *args: Any) -> Any:
        """Make one change in Resolve, with a pause after the one before."""
        self.require_write()
        self.settle()
        # Resolve may apply the change even if the call never returns a reply.
        self.change_pending = True
        try:
            return call(*args)
        finally:
            self._changed_at = time.perf_counter()  # time.monotonic() can be 16 ms off on Windows

    def settle(self) -> None:
        """Wait until Resolve has had time to finish the last change."""
        left = self._changed_at + self.PAUSE - time.perf_counter()
        if left > 0:
            time.sleep(left)

    def wait(self) -> None:
        """Give Resolve a little more time."""
        time.sleep(self.PAUSE)

    def _load_module(self) -> Any:
        if self._dvr_module is not None:
            return self._dvr_module

        api_path = os.environ.get("RESOLVE_SCRIPT_API", DEFAULT_RESOLVE_SCRIPT_API)
        lib_path = os.environ.get("RESOLVE_SCRIPT_LIB", DEFAULT_RESOLVE_SCRIPT_LIB)
        modules_path = os.path.join(api_path, "Modules")

        os.environ["RESOLVE_SCRIPT_API"] = api_path
        os.environ["RESOLVE_SCRIPT_LIB"] = lib_path
        if os.path.isdir(modules_path) and modules_path not in sys.path:
            sys.path.insert(0, modules_path)

        try:
            import DaVinciResolveScript as dvr_script  # type: ignore[import-not-found]
        except Exception as exc:
            raise ResolveConnectionError(
                f"Failed to import DaVinciResolveScript (API={api_path}, LIB={lib_path}): {exc}"
            ) from exc

        self._dvr_module = dvr_script
        return dvr_script

    def get_resolve(self) -> Any:
        """Return an active Resolve instance, reconnecting automatically if needed."""
        if self._resolve is not None:
            try:
                version = self._resolve.GetVersionString()
                if version:
                    return self._resolve
            except Exception:
                logger.info("Existing Resolve handle became stale; reconnecting.")
                self._resolve = None

        dvr_script = self._load_module()
        resolve = dvr_script.scriptapp("Resolve")
        if resolve is None:
            raise ResolveConnectionError(
                "Could not connect to DaVinci Resolve. Ensure DaVinci Resolve Studio is running "
                "and 'Preferences > System > General > External scripting using' is set to 'Local'."
            )
        self._resolve = resolve
        return resolve

    def get_project_manager(self) -> Any:
        pm = self.get_resolve().GetProjectManager()
        if pm is None:
            raise ResolveConnectionError("Failed to get ProjectManager from DaVinci Resolve.")
        return pm

    def get_project(self) -> Any:
        project = self.get_project_manager().GetCurrentProject()
        if project is None:
            raise ResolveConnectionError(
                "No project is currently open in DaVinci Resolve. Open a project first."
            )
        return project

    def get_media_pool(self) -> Any:
        mp = self.get_project().GetMediaPool()
        if mp is None:
            raise ResolveConnectionError("Failed to get MediaPool from the current project.")
        return mp

    def get_timeline(self, required: bool = True) -> Any:
        timeline = self.get_project().GetCurrentTimeline()
        if timeline is None and required:
            raise ResolveNotFoundError(
                "No active timeline in the current project. Create or switch to a timeline first."
            )
        return timeline

    def get_timeline_fps(self, timeline: Any | None = None) -> float:
        project = self.get_project()
        raw_fps: Any = None
        if timeline is not None:
            try:
                settings = timeline.GetSettings() or {}
                raw_fps = settings.get("timelineFrameRate")
            except Exception:
                raw_fps = None
        if not raw_fps:
            try:
                proj_settings = project.GetSettings() or {}
                raw_fps = proj_settings.get("timelineFrameRate")
            except Exception:
                raw_fps = None
        return parse_fps(raw_fps, default=24.0)

    def seconds_to_offset(self, timeline: Any, seconds: float) -> int:
        """Distance from the timeline start in the unit that Resolve counts, always a whole frame.

        On an interlaced timeline that unit is the field, two for each frame. Resolve does not align
        what it is given: a clip sent to an odd field starts in the middle of a frame.
        """
        fields = 2 if is_interlaced(timeline.GetSettings() or {}) else 1
        return fields * seconds_to_frames(seconds, self.get_timeline_fps(timeline) / fields)

    # ------------------------------------------------------------------
    # Bin (Folder) helpers
    # ------------------------------------------------------------------
    def list_bins_flat(self) -> list[dict[str, Any]]:
        mp = self.get_media_pool()
        root = mp.GetRootFolder()
        current = mp.GetCurrentFolder()
        current_id = safe_call(current, "GetUniqueId", "")
        result: list[dict[str, Any]] = []

        def walk(folder: Any, path_parts: list[str]) -> None:
            name = folder.GetName()
            parts = [*path_parts, name]
            path_str = "/".join(parts)
            uid = safe_call(folder, "GetUniqueId", "")
            clips = folder.GetClipList() or []
            subfolders = folder.GetSubFolderList() or []
            result.append(
                {
                    "bin_id": uid,
                    "name": name,
                    "path": path_str,
                    "clip_count": len(clips),
                    "subfolder_count": len(subfolders),
                    "is_current": bool(uid and uid == current_id),
                }
            )
            for sub in subfolders:
                walk(sub, parts)

        walk(root, [])
        return result

    def find_folder(self, bin_path: str | None = None) -> tuple[Any, str]:
        """Resolve a bin path like 'Master/B-Roll' or 'B-Roll' to (Folder, canonical_path)."""
        mp = self.get_media_pool()
        root = mp.GetRootFolder()
        root_name = root.GetName()

        if bin_path is None:
            current = mp.GetCurrentFolder()
            return current, self.get_folder_path(current)

        cleaned = bin_path.replace("\\", "/").strip().strip("/")
        if cleaned == "" or cleaned.lower() == root_name.lower():
            return root, root_name

        parts = [p for p in cleaned.split("/") if p]
        if parts and parts[0].lower() == root_name.lower():
            parts = parts[1:]

        folder = root
        canonical = [root_name]
        for seg in parts:
            subfolders = folder.GetSubFolderList() or []
            matched = next((f for f in subfolders if f.GetName() == seg), None)
            if matched is None:
                matched = next(
                    (f for f in subfolders if f.GetName().lower() == seg.lower()), None
                )
            if matched is None:
                available = [f.GetName() for f in subfolders]
                raise ResolveNotFoundError(
                    f"Bin '{bin_path}' not found at segment '{seg}'. "
                    f"Available subfolders under '{'/'.join(canonical)}': {available}"
                )
            folder = matched
            canonical.append(folder.GetName())

        return folder, "/".join(canonical)

    def get_folder_path(self, folder: Any) -> str:
        parts: list[str] = []
        cur = folder
        seen: set[int] = set()
        while cur is not None:
            obj_id = id(cur)
            if obj_id in seen:
                break
            seen.add(obj_id)
            parts.append(cur.GetName())
            cur = safe_call(cur, "GetParentFolder", None)
        parts.reverse()
        return "/".join(parts)

    # ------------------------------------------------------------------
    # MediaPoolItem helpers
    # ------------------------------------------------------------------
    def iter_media_pool_clips(
        self, folder: Any, bin_path: str, recursive: bool = True
    ) -> list[tuple[Any, str]]:
        entries: list[tuple[Any, str]] = []
        for clip in folder.GetClipList() or []:
            entries.append((clip, bin_path))
        if recursive:
            for sub in folder.GetSubFolderList() or []:
                sub_path = f"{bin_path}/{sub.GetName()}"
                entries.extend(self.iter_media_pool_clips(sub, sub_path, recursive=True))
        return entries

    def find_media_pool_clip(
        self, clip_ref: str, bin_path: str | None = None
    ) -> tuple[Any, str]:
        """Find a MediaPoolItem by clip_id (UniqueId) or clip name."""
        mp = self.get_media_pool()
        if bin_path is not None:
            start_folder, start_path = self.find_folder(bin_path)
            candidates = self.iter_media_pool_clips(start_folder, start_path, recursive=True)
        else:
            root = mp.GetRootFolder()
            candidates = self.iter_media_pool_clips(root, root.GetName(), recursive=True)

        # 1. Exact UniqueId match
        for clip, path in candidates:
            if safe_call(clip, "GetUniqueId", "") == clip_ref:
                return clip, path

        # 2. Exact name match
        exact_matches = [
            (clip, path) for clip, path in candidates if clip.GetName() == clip_ref
        ]
        if len(exact_matches) == 1:
            return exact_matches[0]
        if len(exact_matches) > 1:
            choices = [
                f"{c.GetName()} (clip_id={safe_call(c, 'GetUniqueId', '')}, bin={p})"
                for c, p in exact_matches[:5]
            ]
            raise ResolveNotFoundError(
                f"Multiple clips match name '{clip_ref}'. Specify clip_id instead: {choices}"
            )

        # 3. Case-insensitive name match
        ci_matches = [
            (clip, path)
            for clip, path in candidates
            if clip.GetName().lower() == clip_ref.lower()
        ]
        if len(ci_matches) == 1:
            return ci_matches[0]

        raise ResolveNotFoundError(
            f"Media pool clip '{clip_ref}' not found. Call 'mediapool_list_clips' to check valid clip_id/name values."
        )

    # ------------------------------------------------------------------
    # Timeline & TimelineItem helpers
    # ------------------------------------------------------------------
    def iter_timelines(self) -> Iterator[Any]:
        project = self.get_project()
        for idx in range(1, (project.GetTimelineCount() or 0) + 1):
            tl = project.GetTimelineByIndex(idx)
            if tl is not None:
                yield tl

    def list_timelines(self) -> list[dict[str, Any]]:
        project = self.get_project()
        current = project.GetCurrentTimeline()
        current_id = safe_call(current, "GetUniqueId", "") if current else ""
        count = project.GetTimelineCount() or 0
        items: list[dict[str, Any]] = []
        for idx in range(1, count + 1):
            tl = project.GetTimelineByIndex(idx)
            if tl is None:
                continue
            uid = safe_call(tl, "GetUniqueId", "")
            items.append(
                {
                    "index": idx,
                    "timeline_id": uid,
                    "name": tl.GetName(),
                    "is_current": bool(uid and uid == current_id),
                }
            )
        return items

    def find_timeline_by_name(self, name: str) -> Any:
        project = self.get_project()
        count = project.GetTimelineCount() or 0
        ci_match = None
        names: list[str] = []
        for idx in range(1, count + 1):
            tl = project.GetTimelineByIndex(idx)
            if tl is None:
                continue
            tl_name = tl.GetName()
            names.append(tl_name)
            if tl_name == name:
                return tl
            if tl_name.lower() == name.lower() and ci_match is None:
                ci_match = tl
        if ci_match is not None:
            return ci_match
        raise ResolveNotFoundError(f"Timeline '{name}' not found. Available timelines: {names}")

    def find_timeline_item(self, timeline: Any, item_id: str) -> tuple[Any, str, int]:
        """Find a TimelineItem by UniqueId across all tracks."""
        for track_type in VALID_TRACK_TYPES:
            count = track_count(timeline, track_type)
            for track_index in range(1, count + 1):
                for item in track_items(timeline, track_type, track_index, count):
                    if safe_call(item, "GetUniqueId", "") == item_id:
                        return item, track_type, track_index
        raise ResolveNotFoundError(
            f"Timeline item '{item_id}' not found on the current timeline. "
            "Call 'timeline_get_overview' to get current item_id values."
        )

    def create_custom_timeline(
        self,
        name: str,
        fps: float | None = None,
        width: int | None = None,
        height: int | None = None,
        start_timecode: str | None = None,
        drop_frame: bool = False,
        scan_type: str | None = None,
    ) -> tuple[Any, list[str]]:
        """Create a timeline with custom FPS, resolution and/or scan type, and check what Resolve made.

        Returns the timeline and notes about anything else that is different in the project now.
        Raises RuntimeError, after removing the timeline again, if it is not what was asked for.
        """
        existing_names = {t["name"] for t in self.list_timelines()}
        if name in existing_names:
            raise ValueError(
                f"Timeline '{name}' already exists. Choose a unique name or switch to it."
            )
        if scan_type is not None and scan_type not in VALID_SCAN_TYPES:
            raise ValueError(f"Invalid scan_type '{scan_type}'. Valid: {list(VALID_SCAN_TYPES)}")
        interlaced = scan_type == "interlaced"

        before = self.project_state()
        target_fps = (
            float(fps)
            if fps is not None
            else parse_fps(before.settings.get("timelineFrameRate"), default=24.0)
        )
        if target_fps <= 0:
            raise ValueError(f"fps must be positive, got {target_fps}.")
        if interlaced:
            target_fps = interlaced_frame_rate(target_fps)

        proj_w, proj_h = before.size
        target_w = int(width) if width is not None else proj_w
        target_h = int(height) if height is not None else proj_h
        if target_w <= 0 or target_h <= 0:
            raise ValueError(f"Resolution must be positive, got {target_w}x{target_h}.")
        if interlaced and (width is None or height is None) and proj_h > 1080:
            raise ValueError(
                f"The project is {proj_w}x{proj_h}, which is not an interlaced format. "
                "Pass width and height, e.g. width=1920, height=1080."
            )

        if drop_frame and not supports_drop_frame(target_fps):
            raise ValueError(
                f"Drop-frame timecode needs 29.97 or 59.94 fps, but this timeline would run at {target_fps:g} fps."
            )
        if start_timecode and ";" in start_timecode and not drop_frame:
            raise ValueError(
                f"start_timecode '{start_timecode}' is drop-frame (';') but drop_frame is False. "
                "Pass drop_frame=True, or write the timecode with ':'."
            )
        if interlaced and start_timecode and not re.search(r"[:;]0+\s*$", start_timecode):
            raise ValueError(
                "Start an interlaced timeline on a full second (frame 00). Resolve numbers fields there, "
                "so any other frame number would be ambiguous."
            )

        requested: dict[str, Any] = {"start_timecode": start_timecode}
        if scan_type is None:
            tl = self._import_fcpxml(before, name, target_fps, target_w, target_h, start_timecode, drop_frame)
            requested.update(fps=fps, width=width, height=height, drop_frame=drop_frame or None)
        else:
            tl = self._import_fcp7_xml(
                before, name, target_fps, target_w, target_h, start_timecode, drop_frame, interlaced
            )
            # Resolve reports the field rate of an interlaced timeline, 59.94 for 59.94i.
            reported_fps = target_fps * 2 if interlaced else target_fps
            requested.update(
                fps=reported_fps, width=target_w, height=target_h, drop_frame=drop_frame, scan_type=scan_type
            )
        self.check_new_timeline(tl, before, **requested)
        return tl, self.side_effects(before, tl)

    def _import_fcpxml(
        self,
        before: ProjectState,
        name: str,
        target_fps: float,
        target_w: int,
        target_h: int,
        start_timecode: str | None,
        drop_frame: bool,
    ) -> Any:
        """Create a timeline via FCPXML 1.9 import. The scan type is left to Resolve."""
        project = self.get_project()
        mp = self.get_media_pool()
        proj_settings = before.settings
        proj_w, proj_h = before.size

        # Guard keys that Resolve's FCPXML importer may overwrite on project settings
        protected_keys = (
            "timelineResolutionWidth",
            "timelineResolutionHeight",
            "timelineOutputResolutionWidth",
            "timelineOutputResolutionHeight",
            "timelineOutputResMatchTimelineRes",
            "videoMonitorFormat",
        )
        saved_proj_settings = {
            k: proj_settings[k] for k in protected_keys if k in proj_settings and proj_settings[k] is not None
        }

        frame_duration = fps_to_fcpxml_frame_duration(target_fps)
        tc_format = "DF" if drop_frame else "NDF"
        safe_name = xml_escape(name)

        # Use current project resolution in FCPXML so ImportTimelineFromFile does not alter
        # project resolution settings; custom timeline resolution is applied per-timeline below.
        fcpxml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            "<!DOCTYPE fcpxml>\n"
            '<fcpxml version="1.9">\n'
            "  <resources>\n"
            f'    <format id="r1" name="FFVideoFormatRateUndefined" '
            f'frameDuration="{frame_duration}" width="{proj_w}" height="{proj_h}"/>\n'
            "  </resources>\n"
            "  <library>\n"
            '    <event name="Import">\n'
            f'      <project name="{safe_name}">\n'
            f'        <sequence format="r1" duration="0s" tcStart="0s" tcFormat="{tc_format}">\n'
            "          <spine/>\n"
            "        </sequence>\n"
            "      </project>\n"
            "    </event>\n"
            "  </library>\n"
            "</fcpxml>\n"
        )

        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", suffix=".fcpxml", encoding="utf-8", delete=False
            ) as tmp:
                tmp.write(fcpxml)
                tmp_path = tmp.name

            tl = self.change(
                mp.ImportTimelineFromFile,
                tmp_path,
                {"timelineName": name, "importSourceClips": False},
            )
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

            # Restore any protected project setting modified as a side effect of import
            after_settings = project.GetSettings() or {}
            restore_payload = {
                k: v for k, v in saved_proj_settings.items() if after_settings.get(k) != v
            }
            if restore_payload:
                logger.info("Restoring project settings after FCPXML import: %s", list(restore_payload.keys()))
                self.change(project.SetSettings, restore_payload)

        if tl is None:
            raise RuntimeError(
                f"Failed to create custom timeline '{name}' ({target_w}x{target_h} @ {target_fps} fps)."
            )

        # Apply custom resolution on the timeline itself without touching project settings
        tl_custom_updates: dict[str, Any] = {}
        if target_w != proj_w or target_h != proj_h:
            tl_custom_updates["useCustomSettings"] = "1"
            tl_custom_updates["timelineResolutionWidth"] = str(target_w)
            tl_custom_updates["timelineResolutionHeight"] = str(target_h)
        if drop_frame:
            tl_custom_updates["useCustomSettings"] = "1"
            tl_custom_updates["timelineDropFrameTimecode"] = "1"
        if tl_custom_updates:
            self.change(tl.SetSettings, tl_custom_updates)

        if start_timecode:
            self.change(tl.SetStartTimecode, start_timecode)

        return tl

    def _import_fcp7_xml(
        self,
        before: ProjectState,
        name: str,
        target_fps: float,
        target_w: int,
        target_h: int,
        start_timecode: str | None,
        drop_frame: bool,
        interlaced: bool,
    ) -> Any:
        """Create an empty timeline via Final Cut Pro 7 XML import, which can state the scan type.

        Measured with Resolve 21.1.2: an import gives its resolution to the project, so the file
        has the resolution of the project and the timeline gets its own afterwards. While no
        timeline follows the project settings, the project even takes over the frame rate, and its
        playback frame rate cannot be set back. An empty timeline stands in during the import.
        """
        document = build_fcp7_xml(name, target_fps, *before.size, interlaced, drop_frame, start_timecode)
        own_settings = {
            "timelineResolutionWidth": str(target_w),
            "timelineResolutionHeight": str(target_h),
            "timelineInterlaceProcessing": "1" if interlaced else "0",
            "timelineDropFrameTimecode": "1" if drop_frame else "0",
        }
        mp = self.get_media_pool()
        stand_in: Any = None
        tl: Any = None
        import_returned = discarded = False
        try:
            if not any(follows_project(t) for t in self.iter_timelines()):
                stand_in = self.change(mp.CreateEmptyTimeline, f"mcp_temp_{uuid.uuid4().hex[:8]}")
                if stand_in is None:
                    raise RuntimeError(
                        "Resolve could not create the temporary timeline that protects the project settings."
                    )

            known = self.timeline_ids()
            with tempfile.TemporaryDirectory(prefix="uncheval-davinci-mcp-server-", ignore_cleanup_errors=True) as folder:
                path = os.path.join(folder, "timeline.xml")
                with open(path, "w", encoding="utf-8") as file:
                    file.write(document)
                imported = self.change(
                    mp.ImportTimelineFromFile,
                    path,
                    {"timelineName": name, "importSourceClips": False, "sourceClipsFolders": [mp.GetRootFolder()]},
                )
            import_returned = True
            if imported is None or safe_call(imported, "GetUniqueId", "") in known:
                raise RuntimeError(f"Resolve could not create timeline '{name}'.")
            tl = imported

            for key, value in own_settings.items():
                if str((tl.GetSettings() or {}).get(key)) != value:
                    if follows_project(tl):
                        self.change(tl.SetSettings, {"useCustomSettings": "1"})
                    self.change(tl.SetSettings, {key: value})

            # The import makes a mono track. New timelines usually start with a stereo one.
            if tl.GetTrackSubType("audio", 1) == "mono" and self.change(tl.AddTrack, "audio", "stereo"):
                self.change(tl.DeleteTrack, "audio", 1)
            return tl
        except Exception:
            self.discard_timeline(tl, before)
            discarded = True
            raise
        finally:
            if stand_in is not None:
                self.change(mp.DeleteTimelines, [stand_in])
            self.restore_project_settings(before)
            # An import with a lost reply may still be in flight.
            if discarded and import_returned:
                self._check_rollback(before)

    # ------------------------------------------------------------------
    # Checking and undoing a new timeline
    # ------------------------------------------------------------------
    def timeline_ids(self) -> frozenset[str]:
        project = self.get_project()
        count = project.GetTimelineCount()
        if type(count) is not int or count < 0:
            raise RuntimeError("Could not read the timeline count.")
        ids = frozenset(project.GetTimelineByIndex(i).GetUniqueId() for i in range(1, count + 1))
        if len(ids) != count or not all(isinstance(uid, str) and uid.strip() for uid in ids):
            raise RuntimeError("Could not verify the timeline IDs.")
        return ids

    def project_state(self) -> ProjectState:
        project = self.get_project()
        settings = project.GetSettings()
        ids = self.timeline_ids()
        current = project.GetCurrentTimeline()
        current_id = current.GetUniqueId() if current is not None else None
        if not settings or (current is not None and current_id not in ids):
            raise RuntimeError("Could not verify the project state.")
        return ProjectState(dict(settings), ids, current_id, current)

    def _check_rollback(self, before: ProjectState) -> None:
        """A failed creation is safe to retry only after verifying the cleanup."""
        self.settle()
        if self.project_state() == before:
            self.change_pending = False

    def discard_timeline(self, timeline: Any, before: ProjectState) -> None:
        """Remove a timeline that was just created, if there is one, and go back to the one before."""
        if timeline is not None and (uid := timeline.GetUniqueId()) and uid not in before.timeline_ids:
            self.change(self.get_media_pool().DeleteTimelines, [timeline])
        if before.current_timeline is not None:
            self.change(self.get_project().SetCurrentTimeline, before.current_timeline)

    def check_new_timeline(self, timeline: Any, before: ProjectState, **requested: Any) -> None:
        """Read a new timeline back. If it differs from the request, remove it and raise RuntimeError."""
        differences = timeline_differences(timeline, **requested)
        if not differences:
            return

        name = timeline.GetName()
        undone = self.undo_timeline(timeline, before)
        raise RuntimeError(f"Resolve did not create '{name}' as requested: {'; '.join(differences)}. {undone}")

    def undo_timeline(self, timeline: Any, before: ProjectState) -> str:
        """Remove a new timeline and put the project back. Returns what became of it, in words."""
        uid = safe_call(timeline, "GetUniqueId", "")
        self.discard_timeline(timeline, before)
        self.restore_project_settings(before)
        self.settle()
        notes = ["The timeline was removed again."] if uid and uid not in self.timeline_ids() else []
        result = " ".join(notes + self.side_effects(before))
        self._check_rollback(before)
        return result

    def restore_project_settings(self, before: ProjectState) -> None:
        """Put back every project setting that is different now, as far as Resolve accepts it."""
        project = self.get_project()

        def changed() -> list[str]:
            now = project.GetSettings() or {}
            keys = [k for k, v in before.settings.items() if v is not None and now.get(k) != v]
            order = TIMELINE_FORMAT_KEYS
            return sorted(keys, key=lambda k: order.index(k) if k in order else len(order))

        # Scan type and drop-frame only fit certain frame rates, so a value that was refused
        # may be accepted once the frame rate is back.
        for _ in range(2):
            for key in changed():
                if key in changed():  # the output resolution comes back together with the resolution
                    value = before.settings[key]
                    self.change(project.SetSettings, {key: f"{value:g}" if isinstance(value, float) else value})

    def side_effects(self, before: ProjectState, created: Any = None) -> list[str]:
        """Describe what is different in the project now, apart from the timeline that was created."""
        notes = [
            f"Timeline '{tl.GetName()}' was left in the project. Delete it in Resolve."
            for tl in self.iter_timelines()
            if safe_call(tl, "GetUniqueId", "") not in {*before.timeline_ids, safe_call(created, "GetUniqueId", "")}
        ]
        now = self.get_project().GetSettings() or {}
        changed = [f"{k}: {v} -> {now.get(k)}" for k, v in before.settings.items() if now.get(k) != v]
        if changed:
            notes.append(f"Project settings are different now: {', '.join(changed)}.")
        return notes


# ----------------------------------------------------------------------
# Pure utility & serialization functions
# ----------------------------------------------------------------------
_STANDARD_FCPXML_DURATIONS: tuple[tuple[float, str], ...] = (
    (23.976, "1001/24000s"),
    (23.98, "1001/24000s"),
    (24.0, "100/2400s"),
    (25.0, "100/2500s"),
    (29.97, "1001/30000s"),
    (30.0, "100/3000s"),
    (48.0, "100/4800s"),
    (50.0, "100/5000s"),
    (59.94, "1001/60000s"),
    (60.0, "100/6000s"),
    (119.88, "1001/120000s"),
    (120.0, "100/12000s"),
)


def fps_to_fcpxml_frame_duration(fps: float) -> str:
    """Convert numeric FPS to an exact FCPXML rational frameDuration string."""
    for target, duration in _STANDARD_FCPXML_DURATIONS:
        if abs(fps - target) < 0.015:
            return duration
    if abs(fps - round(fps)) < 1e-4:
        return f"100/{int(round(fps)) * 100}s"
    return f"1000/{int(round(fps * 1000))}s"


def interlaced_frame_rate(fps: float) -> float:
    """Frame rate of an interlaced format named by its frames or by its fields (29.97 or 59.94 for 59.94i)."""
    for rate in INTERLACED_FRAME_RATES:
        if abs(fps - rate) < FPS_TOLERANCE or abs(fps - rate * 2) < FPS_TOLERANCE:
            return rate
    raise ValueError(
        f"There is no interlaced format at {fps:g} fps. Pass fps=29.97 for 59.94i, 25 for 50i or 30 for 60i."
    )


def build_fcp7_xml(
    name: str,
    fps: float,
    width: int,
    height: int,
    interlaced: bool,
    drop_frame: bool,
    start_timecode: str | None = None,
) -> str:
    """Describe an empty timeline as Final Cut Pro 7 XML. Resolve takes the scan type over from there.

    fps counts frames, so 59.94i is 29.97. The field order is upper first, as in HD video.
    """
    nominal, ntsc = rate_base(fps)
    if abs(fps - (nominal * 1000 / 1001 if ntsc else nominal)) >= FPS_TOLERANCE:
        raise ValueError(f"{fps:g} fps is not a standard frame rate. Omit scan_type to try it anyway.")
    start = timecode_to_frames(start_timecode, nominal, drop_frame) if start_timecode else 0
    rate = f"<rate><timebase>{nominal}</timebase><ntsc>{'TRUE' if ntsc else 'FALSE'}</ntsc></rate>"
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE xmeml>
<xmeml version="5">
  <sequence id="sequence-1">
    <name>{xml_escape(name)}</name>
    <duration>0</duration>
    {rate}
    <timecode>{rate}<string>{frames_to_timecode(start, nominal, drop_frame)}</string><frame>{start}</frame><displayformat>{'DF' if drop_frame else 'NDF'}</displayformat></timecode>
    <media>
      <video>
        <format><samplecharacteristics>{rate}<width>{width}</width><height>{height}</height><anamorphic>FALSE</anamorphic><pixelaspectratio>square</pixelaspectratio><fielddominance>{'upper' if interlaced else 'none'}</fielddominance></samplecharacteristics></format>
        <track></track>
      </video>
      <audio><numOutputChannels>2</numOutputChannels><format><samplecharacteristics><depth>16</depth><samplerate>48000</samplerate></samplecharacteristics></format><track></track></audio>
    </media>
  </sequence>
</xmeml>
"""


def follows_project(timeline: Any) -> bool:
    """True while a timeline has no settings of its own and shows those of the project."""
    return str((timeline.GetSettings() or {}).get("useCustomSettings")) != "1"


def is_interlaced(settings: dict[str, Any]) -> bool:
    """Scan type from Resolve's settings. The flag alone is not enough: it can stay on at 24 fps."""
    nominal, _ = rate_base(parse_fps(settings.get("timelineFrameRate")))
    return str(settings.get("timelineInterlaceProcessing")) == "1" and nominal in (50, 60)


def is_drop_frame(settings: dict[str, Any]) -> bool:
    return str(settings.get("timelineDropFrameTimecode")) == "1" and supports_drop_frame(
        parse_fps(settings.get("timelineFrameRate"))
    )


def timeline_differences(
    timeline: Any,
    fps: float | None = None,
    width: int | None = None,
    height: int | None = None,
    scan_type: str | None = None,
    drop_frame: bool | None = None,
    start_timecode: str | None = None,
) -> list[str]:
    """List where a timeline differs from the request. None means that nothing was requested.

    fps is the rate as Resolve reports it, which is the field rate for an interlaced timeline.
    """
    settings = timeline.GetSettings() or {}
    found: list[str] = []

    actual_fps = parse_fps(settings.get("timelineFrameRate"), default=0.0)
    if fps is not None and abs(actual_fps - fps) >= FPS_TOLERANCE:
        found.append(f"frame rate is {actual_fps:g} instead of {fps:g}")
    for label, size, key in (
        ("width", width, "timelineResolutionWidth"),
        ("height", height, "timelineResolutionHeight"),
    ):
        if size is not None and str(settings.get(key)) != str(int(size)):
            found.append(f"{label} is {settings.get(key)} instead of {size}")
    actual_scan = "interlaced" if is_interlaced(settings) else "progressive"
    if scan_type is not None and actual_scan != scan_type:
        found.append(f"scan type is {actual_scan} instead of {scan_type}")
    if drop_frame is not None and is_drop_frame(settings) != drop_frame:
        actual, wanted = ("non-drop-frame", "drop-frame") if drop_frame else ("drop-frame", "non-drop-frame")
        found.append(f"timecode is {actual} instead of {wanted}")
    if start_timecode:
        actual_start = safe_call(timeline, "GetStartTimecode", "")
        same_numbers = [int(n) for n in re.findall(r"\d+", start_timecode)] == [
            int(n) for n in re.findall(r"\d+", actual_start)
        ]
        # ';' asks for drop-frame. ':' is the usual way to type either kind.
        if not same_numbers or (";" in start_timecode and ";" not in actual_start):
            found.append(f"start timecode is {actual_start or 'unknown'} instead of {start_timecode}")
    return found


def safe_call(obj: Any, method: str, default: Any = None) -> Any:
    if obj is None:
        return default
    fn = getattr(obj, method, None)
    if fn is None:
        return default
    try:
        val = fn()
        return default if val is None else val
    except Exception:
        return default


def parse_fps(raw_fps: Any, default: float = 24.0) -> float:
    if raw_fps is None:
        return default
    if isinstance(raw_fps, (int, float)):
        return float(raw_fps) if raw_fps > 0 else default
    text = str(raw_fps).strip().split()[0]
    try:
        val = float(text)
        return val if val > 0 else default
    except ValueError:
        return default


def frames_to_seconds(frames: float, fps: float) -> float:
    if fps <= 0:
        return 0.0
    return round(float(frames) / fps, 3)


def seconds_to_frames(seconds: float, fps: float) -> int:
    return int(round(float(seconds) * fps))


def rate_base(fps: float) -> tuple[int, bool]:
    """Frames per timecode second, and whether it is an NTSC rate: 29.97 -> (30, True), 25 -> (25, False)."""
    nominal = max(1, int(round(fps)))
    return nominal, abs(fps - nominal * 1000 / 1001) < abs(fps - nominal)


def rate_family(fps: float) -> tuple[Fraction, bool | None]:
    """The exact rate behind a rounded one, and the family that it belongs to.

    True stands for 23.976, 29.97, 59.94 and so on, False for whole numbers, and None for all others,
    such as the average rate that Resolve shows for footage from a phone.
    """
    if abs(fps - round(fps)) < 0.006:
        return Fraction(round(fps)), False
    ntsc = Fraction(round(fps * 1.001) * 1000, 1001)
    if abs(fps - ntsc) < 0.012:
        return ntsc, True
    return Fraction(fps).limit_denominator(1001), None


def supports_drop_frame(fps: float) -> bool:
    """Drop-frame timecode only exists for 29.97 fps and its multiples."""
    nominal, ntsc = rate_base(fps)
    return ntsc and nominal % 30 == 0


def _dropped_per_minute(nominal: int, drop_frame: bool) -> int:
    """Numbers that drop-frame timecode skips each minute, except every tenth (29.97: 2, 59.94: 4)."""
    return nominal // 15 if drop_frame and nominal % 30 == 0 else 0


def timecode_to_frames(timecode: str, nominal: int, drop_frame: bool) -> int:
    """Convert HH:MM:SS:FF to a frame count. Raises ValueError if that timecode does not exist."""
    match = re.fullmatch(r"(\d{1,2})[:;](\d{1,2})[:;](\d{1,2})[:;](\d{1,3})", timecode.strip())
    if not match:
        raise ValueError(f"'{timecode}' is not a timecode. Use HH:MM:SS:FF, e.g. '01:00:00:00'.")
    hours, minutes, seconds, frames = (int(part) for part in match.groups())
    dropped = _dropped_per_minute(nominal, drop_frame)
    is_dropped = seconds == 0 and frames < dropped and minutes % 10 != 0
    if minutes > 59 or seconds > 59 or frames >= nominal or is_dropped:
        kind = "drop-frame" if drop_frame else "non-drop-frame"
        raise ValueError(f"Timecode '{timecode}' does not exist at {nominal} frames per second, {kind}.")
    total_minutes = hours * 60 + minutes
    skipped = dropped * (total_minutes - total_minutes // 10)
    return (total_minutes * 60 + seconds) * nominal + frames - skipped


def frames_to_timecode(frames: int, nominal: int, drop_frame: bool) -> str:
    """Convert a frame count to HH:MM:SS:FF, or HH:MM:SS;FF for drop-frame."""
    dropped = _dropped_per_minute(nominal, drop_frame)
    if dropped:
        # Of every ten minutes the first is complete and the other nine are short of `dropped` frames.
        short_minute = nominal * 60 - dropped
        tens, rest = divmod(frames, nominal * 60 + 9 * short_minute)
        frames += dropped * (9 * tens + max(0, (rest - dropped) // short_minute))
    total_seconds, frame = divmod(frames, nominal)
    total_minutes, second = divmod(total_seconds, 60)
    hour, minute = divmod(total_minutes, 60)
    return f"{hour:02d}:{minute:02d}:{second:02d}{';' if drop_frame else ':'}{frame:02d}"


def offset_frames_to_timecode(
    start_timecode: str, offset_frames: int, fps: float
) -> str:
    """Convert a 0-based frame offset from timeline start into HH:MM:SS:FF timecode.

    A ';' in the start timecode means drop-frame. For an interlaced timeline pass Resolve's own
    unit, the field: 59.94i comes as fps=59.94 and is numbered from 00 to 59, two per frame.
    """
    nominal, _ = rate_base(fps)
    drop_frame = ";" in start_timecode
    start = timecode_to_frames(start_timecode, nominal, drop_frame)
    return frames_to_timecode(max(0, start + int(offset_frames)), nominal, drop_frame)


def serialize_media_pool_item(item: Any, bin_path: str) -> dict[str, Any]:
    props = safe_call(item, "GetClipProperty", {}) or {}
    if not isinstance(props, dict):
        props = {}
    return {
        "clip_id": safe_call(item, "GetUniqueId", ""),
        "name": item.GetName(),
        "bin_path": bin_path,
        "type": props.get("Type", ""),
        "duration": props.get("Duration", ""),
        "frames": props.get("Frames", ""),
        "fps": props.get("FPS", ""),
        "resolution": props.get("Resolution", ""),
        "clip_color": safe_call(item, "GetClipColor", ""),
        "flags": safe_call(item, "GetFlagList", []),
        "file_path": props.get("File Path", ""),
    }


def serialize_timeline_item(
    item: Any,
    track_type: str,
    track_index: int,
    tl_start_frame: int,
    fps: float,
) -> dict[str, Any]:
    start_frame = int(round(item.GetStart()))
    end_frame = int(round(item.GetEnd()))
    duration_frames = int(round(item.GetDuration()))
    offset_frames = start_frame - tl_start_frame
    linked = safe_call(item, "GetLinkedItems", []) or []
    linked_ids = [safe_call(li, "GetUniqueId", "") for li in linked]
    linked_ids = [lid for lid in linked_ids if lid and lid != safe_call(item, "GetUniqueId", "")]
    mp_item = safe_call(item, "GetMediaPoolItem", None)

    return {
        "item_id": safe_call(item, "GetUniqueId", ""),
        "name": item.GetName(),
        "item_type": safe_call(item, "GetType", track_type),
        "track_type": track_type,
        "track_index": track_index,
        "start_frame": start_frame,
        "end_frame": end_frame,
        "duration_frames": duration_frames,
        "offset_sec": frames_to_seconds(offset_frames, fps),
        "duration_sec": frames_to_seconds(duration_frames, fps),
        "source_start_frame": safe_call(item, "GetSourceStartFrame", None),
        "source_end_frame": safe_call(item, "GetSourceEndFrame", None),
        "left_offset_frames": safe_call(item, "GetLeftOffset", None),
        "right_offset_frames": safe_call(item, "GetRightOffset", None),
        "enabled": safe_call(item, "GetClipEnabled", True),
        "clip_color": safe_call(item, "GetClipColor", ""),
        "source_clip_id": safe_call(mp_item, "GetUniqueId", None) if mp_item else None,
        "linked_item_ids": linked_ids,
    }
