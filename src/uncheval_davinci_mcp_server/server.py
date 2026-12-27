"""UnCheval-DaVinci-MCP-Server: DaVinci Resolve Studio over MCP (stdio), for UnCheval, Antigravity and LM Studio."""

from __future__ import annotations

import functools
import logging
import os
import sys
import threading
from collections.abc import Callable
from typing import Any, Literal

from mcp.server.mcpserver import MCPServer

from uncheval_davinci_mcp_server import __version__
from uncheval_davinci_mcp_server.resolve_client import (
    VALID_PAGES,
    VALID_TRACK_TYPES,
    ResolveClient,
    ResolveConnectionError,
    ResolveNotFoundError,
    frames_to_seconds,
    is_drop_frame,
    is_interlaced,
    offset_frames_to_timecode,
    safe_call,
    seconds_to_frames,
    serialize_media_pool_item,
    serialize_timeline_item,
    track_count,
    track_items,
)
from uncheval_davinci_mcp_server.timeline_editor import Material, Outcome, ReadbackError, TimelineEditor

# Never write logs to stdout because MCP stdio transport uses stdout exclusively for JSON-RPC.
logging.basicConfig(
    level=os.environ.get("RESOLVE_MCP_LOG_LEVEL", "WARNING").upper(),
    stream=sys.stderr,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

SERVER_INSTRUCTIONS = (
    "You are controlling a live DaVinci Resolve Studio instance via MCP. "
    "Workflow: (1) Start with 'resolve_get_status' to inspect project/timeline state. "
    "(2) When creating a new timeline with 'timeline_create', pass the fps of the material (see 'mediapool_list_clips') unless project_timeline_fps is the same. "
    "Clips at 23.976, 29.97 or 59.94 fps are refused on timelines at 24, 25, 30, 50 or 60 fps, and the other way round, except for clips at 25 or 50 fps, which go everywhere. "
    "For interlaced broadcast material such as 1080 59.94i, also pass scan_type='interlaced', width and height. "
    "(3) Use 'mediapool_list_bins' / 'mediapool_list_clips' to find clip_id or clip names. "
    "(4) Use 'timeline_get_overview' before editing timeline items to get valid item_id values, FPS, and positions. "
    "Prefer 'position_sec' (seconds from timeline start, 0-based) for timeline positioning unless exact frame numbers are needed. "
    "If 'uncertain' is true, stop editing and ask the user to check Resolve before retrying. "
    "If ok is False, 'error' says why. If there are 'warnings', tell the user: they name other clips that were changed, or something that is missing."
)

client = ResolveClient()
_one_at_a_time = threading.Lock()
Tool = Callable[..., dict[str, Any]]
_tools: list[tuple[Tool, bool]] = []


def tool(function: Tool, *, readable: bool = False) -> Tool:
    """Serialize tools and require write access unless explicitly available in read-only mode."""

    @functools.wraps(function)
    def alone(*args: Any, **kwargs: Any) -> dict[str, Any]:
        with _one_at_a_time:
            client.change_pending = False  # Scope this flag to one serialized tool call.
            if not readable:
                try:
                    client.require_write()
                except PermissionError as exc:
                    return _error_response(exc)
            client.settle()
            return function(*args, **kwargs)

    _tools.append((alone, readable))
    return alone


read_tool = functools.partial(tool, readable=True)


def create_server() -> MCPServer:
    server = MCPServer(
        "UnCheval-DaVinci-MCP-Server",
        title="UnCheval-DaVinci-MCP-Server",
        version=__version__,
        instructions=SERVER_INSTRUCTIONS if client.allow_write else (
            "Read-only Resolve session. Use edit_markers only with action='list' and edit_playhead without arguments."
        ),
        log_level="WARNING",
    )
    for function, readable in _tools:
        if readable or client.allow_write:
            server.tool()(function)
    return server


def _error_response(exc: Exception, hint: str | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "ok": False,
        "error": str(exc),
        "error_type": type(exc).__name__,
    }
    if client.change_pending or isinstance(exc, ReadbackError):
        payload["uncertain"] = True
    if hint:
        payload["hint"] = hint
    return payload


def _with_outcome(result: dict[str, Any], outcome: Outcome) -> dict[str, Any]:
    """Add what did not go as asked, and what else has changed."""
    if outcome.problem:
        result.update(ok=False, error=outcome.problem)
    if outcome.warnings:
        result["warnings"] = outcome.warnings
    return result


# ======================================================================
# 1. Status & Navigation
# ======================================================================


@read_tool
def resolve_get_status() -> dict[str, Any]:
    """Get DaVinci Resolve status: version, current page, project, timelines, FPS, and playhead."""
    try:
        resolve = client.get_resolve()
        project = client.get_project()
        proj_settings = project.GetSettings() or {}
        timeline = client.get_timeline(required=False)
        timelines = client.list_timelines()

        timeline_info: dict[str, Any] | None = None
        if timeline is not None:
            fps = client.get_timeline_fps(timeline)
            tl_settings = timeline.GetSettings() or {}
            start_frame = int(round(timeline.GetStartFrame()))
            end_frame = int(round(timeline.GetEndFrame()))
            tl_w = tl_settings.get("timelineResolutionWidth") or proj_settings.get("timelineResolutionWidth")
            tl_h = tl_settings.get("timelineResolutionHeight") or proj_settings.get("timelineResolutionHeight")
            timeline_info = {
                "timeline_id": safe_call(timeline, "GetUniqueId", ""),
                "name": timeline.GetName(),
                "fps": fps,
                "resolution": f"{tl_w}x{tl_h}" if tl_w and tl_h else "",
                "start_timecode": safe_call(timeline, "GetStartTimecode", ""),
                "current_timecode": safe_call(timeline, "GetCurrentTimecode", ""),
                "start_frame": start_frame,
                "end_frame": end_frame,
                "duration_sec": frames_to_seconds(max(0, end_frame - start_frame), fps),
                "tracks": {
                    "video": timeline.GetTrackCount("video") or 0,
                    "audio": timeline.GetTrackCount("audio") or 0,
                    "subtitle": timeline.GetTrackCount("subtitle") or 0,
                },
            }

        proj_w = proj_settings.get("timelineResolutionWidth")
        proj_h = proj_settings.get("timelineResolutionHeight")
        return {
            "ok": True,
            "product": safe_call(resolve, "GetProductName", ""),
            "version": safe_call(resolve, "GetVersionString", ""),
            "is_studio": safe_call(resolve, "IsStudio", None),
            "current_page": safe_call(resolve, "GetCurrentPage", ""),
            "project_name": project.GetName(),
            "project_timeline_fps": proj_settings.get("timelineFrameRate"),
            "project_playback_fps": proj_settings.get("timelinePlaybackFrameRate"),
            "project_resolution": f"{proj_w}x{proj_h}" if proj_w and proj_h else "",
            "current_bin": client.get_folder_path(client.get_media_pool().GetCurrentFolder()),
            "timeline_count": len(timelines),
            "timelines": timelines,
            "current_timeline": timeline_info,
        }
    except Exception as exc:
        return _error_response(exc)


@tool
def resolve_open_page(
    page: Literal["media", "photo", "cut", "edit", "fusion", "color", "fairlight", "deliver"],
) -> dict[str, Any]:
    """Switch the active DaVinci Resolve workspace page."""
    try:
        if page not in VALID_PAGES:
            return _error_response(ValueError(f"Invalid page '{page}'. Valid: {list(VALID_PAGES)}"))
        resolve = client.get_resolve()
        ok = bool(client.change(resolve.OpenPage, page))
        return {"ok": ok, "current_page": safe_call(resolve, "GetCurrentPage", page)}
    except Exception as exc:
        return _error_response(exc)


@tool
def resolve_save_project() -> dict[str, Any]:
    """Save the currently open DaVinci Resolve project."""
    try:
        pm = client.get_project_manager()
        project = client.get_project()
        ok = bool(client.change(pm.SaveProject))
        return {"ok": ok, "project_name": project.GetName()}
    except Exception as exc:
        return _error_response(exc)


# ======================================================================
# 2. Clip Management (Media Pool)
# ======================================================================


@read_tool
def mediapool_list_bins() -> dict[str, Any]:
    """List all bins (folders) in the Media Pool with paths and clip counts."""
    try:
        bins = client.list_bins_flat()
        return {"ok": True, "bin_count": len(bins), "bins": bins}
    except Exception as exc:
        return _error_response(exc)


@read_tool
def mediapool_list_clips(
    bin_path: str | None = None,
    recursive: bool = False,
    search: str | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    """List clips in the Media Pool.

    Args:
        bin_path: Bin path like 'Master' or 'Master/B-Roll'. Omit to use the current bin.
        recursive: Include clips from subfolders if True.
        search: Optional case-insensitive substring filter on clip name or file path.
        limit: Maximum number of clips to return (default 100).
    """
    try:
        folder, canonical_path = client.find_folder(bin_path)
        entries = client.iter_media_pool_clips(folder, canonical_path, recursive=recursive)

        needle = search.lower().strip() if search else None
        clips: list[dict[str, Any]] = []
        total_matched = 0
        max_items = max(1, min(limit, 500))

        for item, path in entries:
            data = serialize_media_pool_item(item, path)
            if needle:
                haystack = f"{data['name']} {data['file_path']}".lower()
                if needle not in haystack:
                    continue
            total_matched += 1
            if len(clips) < max_items:
                clips.append(data)

        return {
            "ok": True,
            "bin_path": canonical_path,
            "recursive": recursive,
            "total_matched": total_matched,
            "returned": len(clips),
            "truncated": total_matched > len(clips),
            "clips": clips,
        }
    except Exception as exc:
        return _error_response(exc)


@tool
def mediapool_create_bin(
    name: str,
    parent_bin_path: str | None = None,
    set_as_current: bool = False,
) -> dict[str, Any]:
    """Create a bin (subfolder) in the Media Pool. Returns existing bin if one with the same name exists.

    Args:
        name: New bin name.
        parent_bin_path: Parent bin path (default: current bin; use 'Master' for root).
        set_as_current: Switch Media Pool selection to this bin if True.
    """
    try:
        clean_name = name.strip()
        if not clean_name:
            return _error_response(ValueError("Bin name must not be empty."))

        mp = client.get_media_pool()
        parent, parent_path = client.find_folder(parent_bin_path)

        existing = next(
            (f for f in (parent.GetSubFolderList() or []) if f.GetName() == clean_name),
            None,
        )
        created = False
        if existing is not None:
            folder = existing
        else:
            folder = client.change(mp.AddSubFolder, parent, clean_name)
            if folder is None:
                return _error_response(RuntimeError(f"Failed to create bin '{clean_name}' under '{parent_path}'."))
            created = True

        if set_as_current:
            client.change(mp.SetCurrentFolder, folder)

        return {
            "ok": True,
            "created": created,
            "bin_id": safe_call(folder, "GetUniqueId", ""),
            "name": folder.GetName(),
            "path": f"{parent_path}/{folder.GetName()}",
            "set_as_current": set_as_current,
        }
    except Exception as exc:
        return _error_response(exc)


@tool
def mediapool_import_media(
    file_paths: list[str],
    bin_path: str | None = None,
) -> dict[str, Any]:
    """Import local media files or folders into the Media Pool.

    Args:
        file_paths: List of absolute file or folder paths on disk.
        bin_path: Target bin path (default: current bin).
    """
    try:
        if not file_paths:
            return _error_response(ValueError("file_paths must contain at least one path."))

        missing = [p for p in file_paths if not os.path.exists(p)]
        if missing:
            return _error_response(
                FileNotFoundError(f"Paths do not exist on disk: {missing}"),
                hint="Pass valid absolute file or folder paths.",
            )

        mp = client.get_media_pool()
        prev_folder = mp.GetCurrentFolder()
        target_folder, target_path = client.find_folder(bin_path)
        if bin_path is not None:
            client.change(mp.SetCurrentFolder, target_folder)

        try:
            dir_paths = [p for p in file_paths if os.path.isdir(p)]
            regular_files = [p for p in file_paths if os.path.isfile(p)]
            imported_items: list[Any] = []

            if regular_files:
                clip_infos = [{"FilePath": p} for p in regular_files]
                res = client.change(mp.ImportMedia, clip_infos) or []
                imported_items.extend(res)

            if dir_paths:
                storage = client.get_resolve().GetMediaStorage()
                res = client.change(storage.AddItemListToMediaPool, [{"media": p} for p in dir_paths]) or []
                imported_items.extend(res)
        finally:
            if bin_path is not None and prev_folder is not None:
                client.change(mp.SetCurrentFolder, prev_folder)

        return {
            "ok": True,
            "bin_path": target_path,
            "imported_count": len(imported_items),
            "clips": [serialize_media_pool_item(c, target_path) for c in imported_items],
        }
    except Exception as exc:
        return _error_response(exc)


@tool
def mediapool_move_clips(
    clips: list[str],
    target_bin_path: str,
) -> dict[str, Any]:
    """Move Media Pool clips into another bin.

    Args:
        clips: List of clip_id or clip name values.
        target_bin_path: Destination bin path (e.g. 'Master/Selects').
    """
    try:
        if not clips:
            return _error_response(ValueError("clips list must not be empty."))

        mp = client.get_media_pool()
        target_folder, canonical_target = client.find_folder(target_bin_path)
        resolved_items = [client.find_media_pool_clip(ref)[0] for ref in clips]
        ok = bool(client.change(mp.MoveClips, resolved_items, target_folder))
        return {
            "ok": ok,
            "moved_count": len(resolved_items) if ok else 0,
            "target_bin_path": canonical_target,
            "clip_names": [c.GetName() for c in resolved_items],
        }
    except Exception as exc:
        return _error_response(exc)


@tool
def mediapool_update_clip(
    clip: str,
    new_name: str | None = None,
    clip_color: str | None = None,
    clear_clip_color: bool = False,
    add_flag: str | None = None,
    clear_flag: str | None = None,
    mark_in_frame: int | None = None,
    mark_out_frame: int | None = None,
    clear_mark_in_out: bool = False,
    metadata: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Update Media Pool clip attributes (name, color, flags, in/out marks, metadata).

    Args:
        clip: clip_id or clip name.
        new_name: Optional new display name.
        clip_color: Clip color name (e.g. 'Orange', 'Blue', 'Green', 'Teal', 'Pink').
        clear_clip_color: Clear clip color if True.
        add_flag: Flag color name (e.g. 'Blue', 'Green', 'Red', 'Yellow').
        clear_flag: Flag color to clear, or 'All'.
        mark_in_frame: Source In point frame (requires mark_out_frame).
        mark_out_frame: Source Out point frame (requires mark_in_frame).
        clear_mark_in_out: Clear In/Out marks if True.
        metadata: Key-value dict of metadata fields to set (e.g. {'Comments': 'Good take'}).
    """
    try:
        if (mark_in_frame is None) != (mark_out_frame is None) and not clear_mark_in_out:
            return _error_response(
                ValueError("Both mark_in_frame and mark_out_frame must be provided together. Nothing was changed.")
            )
        item, bin_path = client.find_media_pool_clip(clip)
        applied: dict[str, Any] = {}

        if new_name is not None:
            applied["set_name"] = bool(client.change(item.SetName, new_name))
        if clear_clip_color:
            applied["clear_clip_color"] = bool(client.change(item.ClearClipColor))
        elif clip_color is not None:
            applied["set_clip_color"] = bool(client.change(item.SetClipColor, clip_color))
        if clear_flag is not None:
            applied["clear_flag"] = bool(client.change(item.ClearFlags, clear_flag))
        if add_flag is not None:
            applied["add_flag"] = bool(client.change(item.AddFlag, add_flag))
        if clear_mark_in_out:
            applied["clear_mark_in_out"] = bool(client.change(item.ClearMarkInOut, "all"))
        elif mark_in_frame is not None:
            applied["set_mark_in_out"] = bool(client.change(item.SetMarkInOut, mark_in_frame, mark_out_frame, "all"))
        if metadata:
            applied["set_metadata"] = bool(client.change(item.SetMetadata, metadata))

        return {
            "ok": True,
            "applied": applied,
            "clip": serialize_media_pool_item(item, bin_path),
        }
    except Exception as exc:
        return _error_response(exc)


@tool
def mediapool_delete_clips(
    clips: list[str],
    confirm: bool = False,
) -> dict[str, Any]:
    """Delete clips from the Media Pool (destructive). Requires confirm=True.

    Timelines are listed in the Media Pool like clips: deleting one there deletes the whole edit.
    Where a deleted clip is used on a timeline, it is offline afterwards.

    Args:
        clips: List of clip_id or clip name values to delete.
        confirm: Must be True to execute deletion.
    """
    try:
        if not clips:
            return _error_response(ValueError("clips list must not be empty."))

        resolved = [client.find_media_pool_clip(ref) for ref in clips]
        names = [c.GetName() for c, _ in resolved]
        timelines = [c.GetName() for c, _ in resolved if safe_call(c, "GetTimeline") is not None]
        if not confirm:
            result: dict[str, Any] = {
                "ok": False,
                "error": "Deletion aborted because confirm is False.",
                "hint": "Re-call with confirm=True if you really want to delete these Media Pool clips.",
                "target_clips": names,
            }
            if timelines:
                result["warnings"] = [f"These are timelines, and the whole edit would be lost: {', '.join(timelines)}."]
            return result

        mp = client.get_media_pool()
        ok = bool(client.change(mp.DeleteClips, [c for c, _ in resolved]))
        result = {"ok": ok, "deleted_count": len(names) if ok else 0, "deleted_clips": names}
        if ok and timelines:
            result["warnings"] = [f"These were timelines, the edit is gone: {', '.join(timelines)}."]
        return result
    except Exception as exc:
        return _error_response(exc)


# ======================================================================
# 3. Timeline Management
# ======================================================================


@tool
def timeline_create(
    name: str,
    clips: list[str] | None = None,
    start_timecode: str | None = None,
    fps: float | None = None,
    width: int | None = None,
    height: int | None = None,
    drop_frame: bool = False,
    scan_type: Literal["progressive", "interlaced"] | None = None,
) -> dict[str, Any]:
    """Create a new timeline (optionally with custom FPS/resolution/scan type or initial clips) and set it as active.

    For 1080 59.94i broadcast material use fps=29.97, width=1920, height=1080, scan_type='interlaced', drop_frame=True.
    The new timeline is read back. If it differs from the request it is removed again and ok is False.
    Clips whose frame rate does not go with that of the timeline are refused, and no timeline is created then. The same
    goes for clips that begin at another In point for the picture than for the sound.

    Args:
        name: Unique timeline name.
        clips: Optional list of Media Pool clip_id or clip names to populate the timeline, one after the other.
        start_timecode: Optional start timecode (e.g. '01:00:00:00' or '00:00:00:00'). ';' before the frames needs drop_frame=True. Interlaced: a full second (frame 00).
        fps: Optional custom timeline frame rate (e.g. 23.976, 24, 29.97, 30, 59.94, 60). For 59.94i pass 29.97 or 59.94; the result then reports the field rate 59.94.
        width: Optional custom timeline width in pixels (e.g. 1920, 3840).
        height: Optional custom timeline height in pixels (e.g. 1080, 2160).
        drop_frame: Use drop-frame timecode when creating a custom 29.97/59.94 timeline (59.94i included).
        scan_type: 'interlaced' for 50i, 59.94i or 60i (upper field first), or 'progressive'. Omit to leave it to Resolve.
    """
    try:
        clean_name = name.strip()
        if not clean_name:
            return _error_response(ValueError("Timeline name must not be empty."))

        mp = client.get_media_pool()
        project = client.get_project()
        use_custom = any(v is not None for v in (fps, width, height, scan_type)) or drop_frame
        warnings: list[str] = []

        materials = [Material.read(client.find_media_pool_clip(ref)[0]) for ref in clips or []]
        for material in materials:
            if reason := material.conflict(fps or client.get_timeline_fps()) or material.divided():
                return _error_response(ValueError(f"{reason} No timeline was created."))

        before = client.project_state()
        if use_custom:
            tl, warnings = client.create_custom_timeline(
                name=clean_name,
                fps=fps,
                width=width,
                height=height,
                start_timecode=start_timecode,
                drop_frame=drop_frame,
                scan_type=scan_type,
            )
            client.change(project.SetCurrentTimeline, tl)
            if materials:
                try:
                    client.settle()  # now that it is open, sound files have their length in its rate
                    materials = [Material.read(m.item, client.get_timeline_fps(tl)) for m in materials]
                    outcome = TimelineEditor(client, tl).place(materials)
                    if outcome.problem:
                        raise RuntimeError(outcome.problem)
                except ReadbackError:
                    raise  # Do not issue further changes when the result is unknown.
                except Exception as exc:
                    raise RuntimeError(f"{exc} {client.undo_timeline(tl, before)}") from exc
                warnings += outcome.warnings
        else:
            if materials:
                infos = [{"mediaPoolItem": m.item} for m in materials]
                tl = client.change(mp.CreateTimelineFromClips, clean_name, infos)
                if tl is not None and start_timecode:
                    client.change(tl.SetStartTimecode, start_timecode)
            elif start_timecode:
                tl = client.change(mp.CreateEmptyTimeline, clean_name, start_timecode)
            else:
                tl = client.change(mp.CreateEmptyTimeline, clean_name)
            if tl is not None:
                client.check_new_timeline(tl, before, start_timecode=start_timecode)
                if missing := TimelineEditor(client, tl).missing(materials):
                    warnings.append(f"Missing on the new timeline: {', '.join(missing)}.")

        if tl is None:
            return _error_response(
                RuntimeError(f"Failed to create timeline '{clean_name}'."),
                hint="Timeline name may already exist or contain invalid characters.",
            )

        client.change(project.SetCurrentTimeline, tl)
        actual_fps = client.get_timeline_fps(tl)
        tl_settings = tl.GetSettings() or {}
        tl_w = tl_settings.get("timelineResolutionWidth")
        tl_h = tl_settings.get("timelineResolutionHeight")
        result = {
            "ok": True,
            "timeline_id": safe_call(tl, "GetUniqueId", ""),
            "name": tl.GetName(),
            "fps": actual_fps,
            "resolution": f"{tl_w}x{tl_h}" if tl_w and tl_h else "",
            "custom_settings": use_custom,
            "start_timecode": safe_call(tl, "GetStartTimecode", ""),
            "start_frame": int(round(tl.GetStartFrame())),
        }
        if scan_type is not None:
            result["scan_type"] = "interlaced" if is_interlaced(tl_settings) else "progressive"
            result["drop_frame"] = is_drop_frame(tl_settings)
        if warnings:
            result["warnings"] = warnings
        return result
    except Exception as exc:
        return _error_response(exc)


@tool
def timeline_switch(name: str) -> dict[str, Any]:
    """Switch the active timeline by name."""
    try:
        project = client.get_project()
        tl = client.find_timeline_by_name(name)
        ok = bool(client.change(project.SetCurrentTimeline, tl))
        return {
            "ok": ok,
            "timeline_id": safe_call(tl, "GetUniqueId", ""),
            "name": tl.GetName(),
        }
    except Exception as exc:
        return _error_response(exc)


@read_tool
def timeline_get_overview(
    include_audio: bool = True,
    include_subtitles: bool = False,
    include_markers: bool = True,
) -> dict[str, Any]:
    """Inspect the active timeline: tracks, all placed clips (with item_id, frames, seconds), and markers."""
    try:
        tl = client.get_timeline(required=True)
        fps = client.get_timeline_fps(tl)
        start_frame = int(round(tl.GetStartFrame()))
        end_frame = int(round(tl.GetEndFrame()))

        track_types: list[str] = ["video"]
        if include_audio:
            track_types.append("audio")
        if include_subtitles:
            track_types.append("subtitle")

        tracks: list[dict[str, Any]] = []
        total_items = 0
        for ttype in track_types:
            tcount = track_count(tl, ttype)
            for tidx in range(1, tcount + 1):
                raw_items = track_items(tl, ttype, tidx, tcount)
                serialized = [
                    serialize_timeline_item(it, ttype, tidx, start_frame, fps)
                    for it in raw_items
                ]
                total_items += len(serialized)
                track_entry: dict[str, Any] = {
                    "track_type": ttype,
                    "track_index": tidx,
                    "name": tl.GetTrackName(ttype, tidx) or "",
                    "enabled": bool(tl.GetIsTrackEnabled(ttype, tidx)),
                    "locked": tl.GetIsTrackLocked(ttype, tidx),
                    "item_count": len(serialized),
                    "items": serialized,
                }
                if ttype == "audio":
                    track_entry["sub_type"] = tl.GetTrackSubType(ttype, tidx) or ""
                tracks.append(track_entry)

        markers: list[dict[str, Any]] = []
        if include_markers:
            raw_markers = tl.GetMarkers() or {}
            for frame_id, info in sorted(raw_markers.items(), key=lambda kv: int(kv[0])):
                fid = int(frame_id)
                markers.append(
                    {
                        "frame": fid,
                        "offset_sec": frames_to_seconds(fid, fps),
                        "color": info.get("color", ""),
                        "name": info.get("name", ""),
                        "note": info.get("note", ""),
                        "duration": info.get("duration", 1),
                    }
                )

        return {
            "ok": True,
            "timeline_id": safe_call(tl, "GetUniqueId", ""),
            "name": tl.GetName(),
            "fps": fps,
            "start_timecode": safe_call(tl, "GetStartTimecode", ""),
            "current_timecode": safe_call(tl, "GetCurrentTimecode", ""),
            "start_frame": start_frame,
            "end_frame": end_frame,
            "duration_sec": frames_to_seconds(max(0, end_frame - start_frame), fps),
            "total_items": total_items,
            "tracks": tracks,
            "markers": markers if include_markers else None,
        }
    except Exception as exc:
        return _error_response(exc)


@tool
def timeline_manage_track(
    action: Literal["add", "delete", "rename", "enable", "disable", "lock", "unlock"],
    track_type: Literal["video", "audio", "subtitle"],
    track_index: int | None = None,
    name: str | None = None,
    audio_sub_type: str | None = None,
) -> dict[str, Any]:
    """Add, delete, rename, enable/disable, or lock/unlock a track on the active timeline.

    Deleting a track deletes the clips on it, which are named in 'warnings'. A locked track, and the last
    video or audio track, cannot be deleted.

    Args:
        action: Operation to perform.
        track_type: 'video', 'audio', or 'subtitle'.
        track_index: 1-based track index (required for all actions except 'add').
        name: New track name (required for 'rename', optional for 'add').
        audio_sub_type: Optional audio format when adding an audio track (e.g. 'mono', 'stereo', '5.1').
    """
    try:
        if track_type not in VALID_TRACK_TYPES:
            return _error_response(ValueError(f"Invalid track_type '{track_type}'."))
        tl = client.get_timeline(required=True)

        if action == "add":
            if track_type == "audio" and audio_sub_type:
                ok = bool(client.change(tl.AddTrack, track_type, audio_sub_type))
            else:
                ok = bool(client.change(tl.AddTrack, track_type))
            new_count = tl.GetTrackCount(track_type) or 0
            if ok and name and new_count > 0:
                client.change(tl.SetTrackName, track_type, new_count, name)
            return {
                "ok": ok,
                "action": action,
                "track_type": track_type,
                "track_index": new_count,
                "track_count": new_count,
            }

        if track_index is None or track_index < 1:
            return _error_response(ValueError(f"track_index (>= 1) is required for action '{action}'."))

        editor, outcome = TimelineEditor(client, tl), Outcome()
        editor.refuse_missing((track_type, track_index))
        if action == "delete":
            outcome = editor.delete_track((track_type, track_index))
            ok = not outcome.problem
        elif action == "rename":
            if not name:
                return _error_response(ValueError("name is required for action 'rename'."))
            ok = bool(client.change(tl.SetTrackName, track_type, track_index, name))
        elif action in ("enable", "disable"):
            ok = bool(client.change(tl.SetTrackEnable, track_type, track_index, action == "enable"))
        elif action in ("lock", "unlock"):
            ok = bool(client.change(tl.SetTrackLock, track_type, track_index, action == "lock"))
        else:
            return _error_response(ValueError(f"Unsupported action '{action}'."))

        result = {
            "ok": ok,
            "action": action,
            "track_type": track_type,
            "track_index": track_index,
            "track_count": tl.GetTrackCount(track_type) or 0,
        }
        return _with_outcome(result, outcome)
    except Exception as exc:
        return _error_response(exc)


# ======================================================================
# 4. Timeline Editing Operations
# ======================================================================


@tool
def edit_add_clips(
    clips: list[str],
    track_index: int | None = None,
    position_sec: float | None = None,
    record_frame: int | None = None,
    source_start_frame: int | None = None,
    source_end_frame: int | None = None,
    media_type: Literal["all", "video", "audio"] = "all",
) -> dict[str, Any]:
    """Add Media Pool clips to the active timeline, one after the other, at a position or behind the last clip of the track.

    The picture goes to video track_index, each sound of the clip to an audio track from track_index on. Nothing is
    overwritten: without enough free room on all of these tracks, nothing is placed, and the error says how much there is.
    Also refused: locked or missing tracks, and clips whose frame rate does not go with that of the timeline.

    Args:
        clips: List of Media Pool clip_id or clip names.
        track_index: 1-based destination track index (default 1).
        position_sec: Position in seconds from the start of the timeline. Lands on whole frames.
        record_frame: Absolute timeline frame position (overrides position_sec if set). Interlaced timelines count fields, two per frame: use an even number.
        source_start_frame: First source frame, counted from 0. Always whole frames, also for interlaced clips. Without a range, a clip goes from its In to its Out point.
        source_end_frame: Source frame to stop at, which is not used itself: 0 to 100 gives 100 frames.
        media_type: 'all' (default), 'video' (video only), or 'audio' (audio only).
    """
    try:
        if not clips:
            return _error_response(ValueError("clips list must not be empty."))

        tl = client.get_timeline(required=True)
        fps = client.get_timeline_fps(tl)
        tl_start_frame = int(round(tl.GetStartFrame()))

        resolved_record_frame: int | None = None
        if record_frame is not None:
            resolved_record_frame = int(record_frame)
        elif position_sec is not None:
            resolved_record_frame = tl_start_frame + client.seconds_to_offset(tl, position_sec)

        outcome = TimelineEditor(client, tl).place(
            [Material.read(client.find_media_pool_clip(ref)[0], fps) for ref in clips],
            at=resolved_record_frame,
            track_index=track_index,
            first=source_start_frame,
            last=source_end_frame,
            media_type=media_type,
        )
        serialized: list[dict[str, Any]] = []
        for it in outcome.items:
            ttype_idx = safe_call(it, "GetTrackTypeAndIndex", ["video", track_index or 1])
            ttype = str(ttype_idx[0]) if len(ttype_idx) >= 1 else "video"
            tidx = int(ttype_idx[1]) if len(ttype_idx) >= 2 else (track_index or 1)
            serialized.append(serialize_timeline_item(it, ttype, tidx, tl_start_frame, fps))

        return _with_outcome({"ok": True, "added_count": len(serialized), "items": serialized}, outcome)
    except Exception as exc:
        return _error_response(exc)


@tool
def edit_move_clip(
    item_id: str,
    position_sec: float | None = None,
    start_frame: int | None = None,
    track_index: int | None = None,
    move_linked: bool = True,
) -> dict[str, Any]:
    """Move a timeline clip to a new timeline position and/or track.

    Linked clips move by the same time and number of tracks. Refused if any destination overlaps another
    clip, a track is locked or a linked clip would begin before the timeline.

    Args:
        item_id: Timeline item unique ID (from 'timeline_get_overview').
        position_sec: New start position in seconds from timeline start (0 = start). Lands on whole frames.
        start_frame: New absolute start frame (overrides position_sec if set). Interlaced timelines count fields, two per frame: use an even number.
        track_index: Optional new 1-based track index (omit to keep current track).
        move_linked: Move linked audio/video clips together (default True).
    """
    try:
        tl = client.get_timeline(required=True)
        fps = client.get_timeline_fps(tl)
        tl_start_frame = int(round(tl.GetStartFrame()))
        item, track_type, cur_track_index = client.find_timeline_item(tl, item_id)

        new_start: int | None = None
        if start_frame is not None:
            new_start = int(start_frame)
        elif position_sec is not None:
            new_start = tl_start_frame + client.seconds_to_offset(tl, position_sec)

        if new_start is None and track_index is None:
            return _error_response(
                ValueError("Specify at least one of position_sec, start_frame, or track_index.")
            )

        outcome = TimelineEditor(client, tl).move(
            item, (track_type, cur_track_index), new_start, track_index, move_linked
        )
        new_ttype_idx = safe_call(item, "GetTrackTypeAndIndex", [track_type, track_index or cur_track_index])
        new_tidx = int(new_ttype_idx[1]) if len(new_ttype_idx) >= 2 else (track_index or cur_track_index)

        result = {
            "ok": True,
            "item": serialize_timeline_item(item, track_type, new_tidx, tl_start_frame, fps),
        }
        return _with_outcome(result, outcome)
    except Exception as exc:
        return _error_response(exc)


@tool
def edit_trim_clip(
    item_id: str,
    trim_start_sec: float | None = None,
    trim_end_sec: float | None = None,
    trim_start_frames: int | None = None,
    trim_end_frames: int | None = None,
    update_linked: bool = True,
) -> dict[str, Any]:
    """Trim a timeline clip's left (start) and/or right (end) edge.

    Positive values shorten (trim inward); negative values extend outward only into free space.
    Linked clips are trimmed by the same amount, so sound that begins before its picture still does so afterwards.
    Refused, with nothing trimmed: more than there is material for, clips on locked tracks, generators and subtitles.

    Args:
        item_id: Timeline item unique ID (from 'timeline_get_overview').
        trim_start_sec: Seconds to trim from the start (>0 shortens, <0 extends). Comes to whole frames.
        trim_end_sec: Seconds to trim from the end (>0 shortens, <0 extends). Comes to whole frames.
        trim_start_frames: Frames to trim from the start (overrides trim_start_sec). Interlaced timelines count fields, two per frame: use an even number.
        trim_end_frames: Frames to trim from the end (overrides trim_end_sec). Interlaced: fields, as for trim_start_frames.
        update_linked: Also trim linked audio/video clips (default True).
    """
    try:
        tl = client.get_timeline(required=True)
        fps = client.get_timeline_fps(tl)
        tl_start_frame = int(round(tl.GetStartFrame()))
        item, track_type, track_index = client.find_timeline_item(tl, item_id)

        delta_start = (
            int(trim_start_frames)
            if trim_start_frames is not None
            else (client.seconds_to_offset(tl, trim_start_sec) if trim_start_sec is not None else None)
        )
        delta_end = (
            int(trim_end_frames)
            if trim_end_frames is not None
            else (client.seconds_to_offset(tl, trim_end_sec) if trim_end_sec is not None else None)
        )

        if delta_start is None and delta_end is None:
            return _error_response(
                ValueError("Specify at least one trim parameter (trim_start_* or trim_end_*).")
            )

        outcome = TimelineEditor(client, tl).trim(
            item, (track_type, track_index), delta_start, delta_end, update_linked
        )
        result = {
            "ok": True,
            "trim": outcome.details,
            "item": serialize_timeline_item(item, track_type, track_index, tl_start_frame, fps),
        }
        return _with_outcome(result, outcome)
    except Exception as exc:
        return _error_response(exc)


@tool
def edit_delete_clips(
    item_ids: list[str] | None = None,
    ripple: bool = False,
    delete_all_gaps: bool = False,
) -> dict[str, Any]:
    """Delete specified timeline clips (optionally ripple-delete) and/or delete all gaps on the timeline.

    Only the clips in item_ids are deleted: linked sound stays unless its item_id is in the list too. 'warnings' name
    clips that stayed behind or were cut, and locked tracks that did not move along. Clips on a locked track are refused.

    Args:
        item_ids: List of timeline item_id values to delete. Add linked_item_ids to delete picture and sound together.
        ripple: Cut the time of the deleted clips out of ALL tracks, also out of titles, subtitles and music there.
        delete_all_gaps: Close all gaps, also before the first clip. Markers in a gap land on an earlier clip or vanish: see 'warnings'.
    """
    try:
        tl = client.get_timeline(required=True)
        if not item_ids and not delete_all_gaps:
            return _error_response(
                ValueError("Provide item_ids to delete or set delete_all_gaps=True.")
            )

        found = [client.find_timeline_item(tl, iid) for iid in dict.fromkeys(item_ids or [])]
        names = [item.GetName() for item, _, _ in found]
        outcome = TimelineEditor(client, tl).delete(
            [(item, (track_type, track_index)) for item, track_type, track_index in found], ripple, delete_all_gaps
        )

        result: dict[str, Any] = {"ok": True}
        if found:
            result["deleted_ok"] = outcome.details["deleted"]
            result["deleted_count"] = len(names) if outcome.details["deleted"] else 0
            result["deleted_names"] = names
            result["ripple"] = ripple
        if delete_all_gaps:
            result["delete_gaps_ok"] = outcome.details["closed"]
        return _with_outcome(result, outcome)
    except Exception as exc:
        return _error_response(exc)


@tool
def edit_clip_properties(
    item_id: str,
    zoom_x: float | None = None,
    zoom_y: float | None = None,
    pan: float | None = None,
    tilt: float | None = None,
    rotation: float | None = None,
    opacity: float | None = None,
    audio_volume_db: float | None = None,
    audio_pan: float | None = None,
    speed_percent: float | None = None,
    ripple_on_speed: bool = False,
    fade_in_frames: int | None = None,
    fade_out_frames: int | None = None,
    enabled: bool | None = None,
    clip_color: str | None = None,
) -> dict[str, Any]:
    """Modify properties of a timeline clip (transform, opacity, audio volume, fades, enable, color).

    Args:
        item_id: Timeline item unique ID.
        zoom_x: Horizontal scale (1.0 = 100%).
        zoom_y: Vertical scale (1.0 = 100%).
        pan: Horizontal position in pixels.
        tilt: Vertical position in pixels.
        rotation: Rotation angle in degrees (-360 to 360).
        opacity: Opacity percentage (0.0 to 100.0).
        audio_volume_db: Audio clip volume in dB (-100.0 to 30.0).
        audio_pan: Audio stereo pan (-100.0 to 100.0).
        speed_percent: Disabled. Omit this argument or the entire request is refused.
        ripple_on_speed: Disabled. Leave false.
        fade_in_frames: Video/audio fade-in duration in frames.
        fade_out_frames: Video/audio fade-out duration in frames.
        enabled: Enable (True) or disable/mute (False) the clip. Not possible on a locked track.
        clip_color: Clip color name (e.g. 'Orange', 'Blue', 'Green', 'Teal').
    """
    try:
        if speed_percent is not None or ripple_on_speed:
            raise ValueError("Speed changes are temporarily disabled. No properties were changed.")
        tl = client.get_timeline(required=True)
        fps = client.get_timeline_fps(tl)
        tl_start_frame = int(round(tl.GetStartFrame()))
        item, track_type, track_index = client.find_timeline_item(tl, item_id)
        if enabled is not None:
            TimelineEditor(client, tl).refuse_locked([(track_type, track_index)])

        applied: dict[str, Any] = {}
        props: dict[str, Any] = {}
        if zoom_x is not None:
            props["ZoomX"] = float(zoom_x)
        if zoom_y is not None:
            props["ZoomY"] = float(zoom_y)
        if pan is not None:
            props["Pan"] = float(pan)
        if tilt is not None:
            props["Tilt"] = float(tilt)
        if rotation is not None:
            props["RotationAngle"] = float(rotation)
        if opacity is not None:
            props["Opacity"] = float(opacity)
        if audio_volume_db is not None:
            props["AudioVolume"] = float(audio_volume_db)
        if audio_pan is not None:
            props["AudioPan"] = float(audio_pan)

        if props:
            applied["set_properties"] = bool(client.change(item.SetProperties, props))

        if fade_in_frames is not None or fade_out_frames is not None:
            current_fades = safe_call(item, "GetFades", {}) or {}
            new_fades = {
                "FadeIn": int(fade_in_frames)
                if fade_in_frames is not None
                else int(current_fades.get("FadeIn", 0)),
                "FadeOut": int(fade_out_frames)
                if fade_out_frames is not None
                else int(current_fades.get("FadeOut", 0)),
            }
            applied["set_fades"] = bool(client.change(item.SetFades, new_fades))

        if enabled is not None:
            applied["set_enabled"] = bool(client.change(item.SetClipEnabled, bool(enabled)))

        if clip_color is not None:
            applied["set_clip_color"] = bool(client.change(item.SetClipColor, clip_color))

        if not applied:
            return _error_response(ValueError("No properties specified to update."))

        result = {
            "ok": True,
            "applied": applied,
            "item": serialize_timeline_item(item, track_type, track_index, tl_start_frame, fps),
        }
        refused = ", ".join(name for name, done in applied.items() if not done)
        return _with_outcome(result, Outcome(f"Resolve refused and gave no reason: {refused}." if refused else ""))
    except Exception as exc:
        return _error_response(exc)


@tool
def edit_add_transition(
    item_id: str,
    transition_type: str = "Cross Dissolve",
    category: Literal["simple", "fusion", "ofx", "audio"] = "simple",
    position: Literal["start", "end"] = "end",
    alignment: Literal["left", "center", "right"] = "center",
    duration_frames: int | None = None,
) -> dict[str, Any]:
    """Add a transition to the start or end edge of a timeline clip.

    Args:
        item_id: Timeline item unique ID.
        transition_type: Transition name (e.g. 'Cross Dissolve', 'Dip to Color Dissolve', 'Cross Fade 0 dB').
        category: 'simple' (video default), 'audio', 'fusion', or 'ofx'.
        position: 'start' or 'end' edge of the clip.
        alignment: 'left', 'center', or 'right'.
        duration_frames: Optional duration in frames.
    """
    try:
        tl = client.get_timeline(required=True)
        item, track_type, track_index = client.find_timeline_item(tl, item_id)
        TimelineEditor(client, tl).refuse_locked([(track_type, track_index)])
        opts: dict[str, Any] = {
            "type": transition_type,
            "category": category,
            "position": position,
            "alignment": alignment,
        }
        if duration_frames is not None:
            opts["duration"] = int(duration_frames)

        tr = client.change(item.AddTransition, opts)
        result = {
            "ok": True,
            "transition_id": safe_call(tr, "GetUniqueId", None) if tr else None,
            "transition_type": transition_type,
            "position": position,
        }
        refused = (
            "Resolve did not add the transition and gave no reason. It needs unused material beyond the cut, "
            "and transition_type has to go with category."
        )
        return _with_outcome(result, Outcome(refused if tr is None else ""))
    except Exception as exc:
        return _error_response(exc)


@read_tool
def edit_markers(
    action: Literal["add", "delete", "list"],
    target: Literal["timeline", "clip", "mediapool"] = "timeline",
    target_id: str | None = None,
    offset_sec: float | None = None,
    frame: int | None = None,
    color: str = "Blue",
    name: str = "",
    note: str = "",
    duration_frames: int = 1,
) -> dict[str, Any]:
    """Add, delete, or list markers on the active timeline, a timeline clip, or a Media Pool clip.

    Args:
        action: 'add', 'delete', or 'list'.
        target: 'timeline' (default), 'clip' (timeline item_id), or 'mediapool' (clip_id or clip name).
        target_id: Required when target is 'clip' or 'mediapool'.
        offset_sec: Marker offset in seconds from target start (converted using timeline FPS).
        frame: Explicit 0-based frame offset (overrides offset_sec).
        color: Marker color (e.g. 'Blue', 'Cyan', 'Green', 'Yellow', 'Red', 'Pink', 'Purple'). For delete without frame, can be 'All'.
        name: Marker title (for 'add').
        note: Marker note text (for 'add').
        duration_frames: Marker duration in frames (default 1).
    """
    try:
        if action != "list":
            client.require_write()
        tl = client.get_timeline(required=(target != "mediapool"))
        fps = client.get_timeline_fps(tl) if tl is not None else 24.0

        if target == "timeline":
            obj = tl
        elif target == "clip":
            if not target_id:
                return _error_response(ValueError("target_id (item_id) is required when target='clip'."))
            obj, _, _ = client.find_timeline_item(tl, target_id)
        elif target == "mediapool":
            if not target_id:
                return _error_response(ValueError("target_id (clip_id or name) is required when target='mediapool'."))
            obj, _ = client.find_media_pool_clip(target_id)
        else:
            return _error_response(ValueError(f"Invalid target '{target}'."))

        if action == "list":
            raw = obj.GetMarkers() or {}
            markers = [
                {
                    "frame": int(fid),
                    "offset_sec": frames_to_seconds(int(fid), fps),
                    "color": info.get("color", ""),
                    "name": info.get("name", ""),
                    "note": info.get("note", ""),
                    "duration": info.get("duration", 1),
                }
                for fid, info in sorted(raw.items(), key=lambda kv: int(kv[0]))
            ]
            return {"ok": True, "target": target, "marker_count": len(markers), "markers": markers}

        resolved_frame: int | None = None
        if frame is not None:
            resolved_frame = int(frame)
        elif offset_sec is not None:
            resolved_frame = seconds_to_frames(offset_sec, fps)

        if action == "add":
            if resolved_frame is None:
                resolved_frame = 0
            ok = bool(client.change(obj.AddMarker, resolved_frame, color, name, note, max(1, int(duration_frames))))
            return {
                "ok": ok,
                "action": "add",
                "target": target,
                "frame": resolved_frame,
                "offset_sec": frames_to_seconds(resolved_frame, fps),
                "color": color,
                "name": name,
            }

        if action == "delete":
            if resolved_frame is not None:
                ok = bool(client.change(obj.DeleteMarkerAtFrame, resolved_frame))
                return {"ok": ok, "action": "delete", "target": target, "frame": resolved_frame}
            ok = bool(client.change(obj.DeleteMarkersByColor, color))
            return {"ok": ok, "action": "delete", "target": target, "color": color}

        return _error_response(ValueError(f"Invalid action '{action}'."))
    except Exception as exc:
        return _error_response(exc)


@read_tool
def edit_playhead(
    timecode: str | None = None,
    offset_sec: float | None = None,
) -> dict[str, Any]:
    """Get or move the timeline playhead position.

    Args:
        timecode: Target timecode string like '01:00:10:00', or '01:00:10;00' for drop-frame. Interlaced timelines number fields like Resolve does: at 59.94i the last two digits run from 00 to 59, two per frame.
        offset_sec: Target position in seconds from timeline start (used if timecode is omitted). Allows for drop-frame timecode and lands on whole frames.
    """
    try:
        if timecode is not None or offset_sec is not None:
            client.require_write()
        tl = client.get_timeline(required=True)
        fps = client.get_timeline_fps(tl)
        start_tc = safe_call(tl, "GetStartTimecode", "01:00:00:00")

        if timecode is None and offset_sec is None:
            return {
                "ok": True,
                "current_timecode": safe_call(tl, "GetCurrentTimecode", ""),
                "start_timecode": start_tc,
                "fps": fps,
            }

        if timecode is not None:
            target_tc = timecode
        else:
            target_tc = offset_frames_to_timecode(start_tc, client.seconds_to_offset(tl, offset_sec or 0.0), fps)
        ok = bool(client.change(tl.SetCurrentTimecode, target_tc))
        return {
            "ok": ok,
            "requested_timecode": target_tc,
            "current_timecode": safe_call(tl, "GetCurrentTimecode", ""),
        }
    except Exception as exc:
        return _error_response(exc)


@tool
def edit_ripple_delete_silence(
    item_id: str,
    threshold_db: float = -25.0,
    min_silence_frames: int | None = None,
    pre_head_frames: int = 0,
    post_tail_frames: int = 0,
    cross_fade_audio: bool = False,
) -> dict[str, Any]:
    """Automatically ripple-delete silent sections from an audio clip on the active timeline.

    Args:
        item_id: Audio timeline item unique ID.
        threshold_db: Silence threshold in dB (-100.0 to 10.0, default -25.0).
        min_silence_frames: Minimum silence length in frames to cut (default: 1 second at timeline FPS).
        pre_head_frames: Padding frames to keep before speech.
        post_tail_frames: Padding frames to keep after speech.
        cross_fade_audio: Add short cross-fades at cut points.
    """
    try:
        tl = client.get_timeline(required=True)
        fps = client.get_timeline_fps(tl)
        item, track_type, track_index = client.find_timeline_item(tl, item_id)
        if track_type != "audio":
            return _error_response(
                ValueError(f"Item '{item_id}' is on a '{track_type}' track; specify an audio item_id."),
                hint="Use an audio item's item_id from 'timeline_get_overview' (or linked_item_ids of a video clip).",
            )

        options: dict[str, Any] = {
            "threshold": float(threshold_db),
            "preHead": int(pre_head_frames),
            "postTail": int(post_tail_frames),
            "minimumToStrip": int(min_silence_frames) if min_silence_frames is not None else int(round(fps)),
            "crossFadeAudio": bool(cross_fade_audio),
        }
        outcome = TimelineEditor(client, tl).delete_silence(item, (track_type, track_index), options)
        return _with_outcome({"ok": True, "item_id": item_id, "options": options}, outcome)
    except Exception as exc:
        return _error_response(exc)


mcp = create_server()


def main() -> None:
    """Start the server over stdio."""
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
