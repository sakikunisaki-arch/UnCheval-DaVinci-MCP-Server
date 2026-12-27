"""End-to-end stdio MCP verification against a live DaVinci Resolve Studio instance.

Creates and deletes timelines and a marker. Use only with a disposable test project.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

PROJECT_ROOT = Path(__file__).resolve().parent.parent
VENV_PYTHON = PROJECT_ROOT / ".venv" / "Scripts" / "python.exe"


def parse_tool_json(result) -> dict:
    texts = [c.text for c in result.content if getattr(c, "type", None) == "text"]
    raw = "\n".join(texts).strip()
    return json.loads(raw)


async def run_verification() -> None:
    if os.environ.get("RESOLVE_MCP_ALLOW_WRITE") != "1":
        raise SystemExit("Open a test project and set RESOLVE_MCP_ALLOW_WRITE=1 for this live write test.")
    server_params = StdioServerParameters(
        command=str(VENV_PYTHON),
        args=["-m", "uncheval_davinci_mcp_server"],
        env={
            **os.environ,
            "RESOLVE_SCRIPT_API": r"C:\ProgramData\Blackmagic Design\DaVinci Resolve\Support\Developer\Scripting",
            "RESOLVE_SCRIPT_LIB": r"C:\Program Files\Blackmagic Design\DaVinci Resolve\fusionscript.dll",
        },
    )

    async with stdio_client(server_params) as (read, write):
        async with ClientSession(read, write) as session:
            init_res = await session.initialize()
            print(f"[OK] MCP initialized: server={init_res.server_info.name} v{init_res.server_info.version}")

            tools_res = await session.list_tools()
            tool_names = [t.name for t in tools_res.tools]
            print(f"[OK] Discovered {len(tool_names)} tools: {', '.join(tool_names)}")

            # 1. Status check
            status = parse_tool_json(await session.call_tool("resolve_get_status", {}))
            assert status.get("ok") is True, f"resolve_get_status failed: {status}"
            print(
                f"[OK] resolve_get_status: {status['product']} {status['version']} | "
                f"project={status['project_name']} (proj_fps={status.get('project_timeline_fps')}, "
                f"playback_fps={status.get('project_playback_fps')}, res={status.get('project_resolution')}) | "
                f"page={status['current_page']} | "
                f"timeline={status['current_timeline']['name'] if status['current_timeline'] else None}"
            )

            # 2. List bins & clips
            bins = parse_tool_json(await session.call_tool("mediapool_list_bins", {}))
            assert bins.get("ok") is True, f"mediapool_list_bins failed: {bins}"
            print(f"[OK] mediapool_list_bins: {bins['bin_count']} bin(s)")

            clips = parse_tool_json(
                await session.call_tool("mediapool_list_clips", {"recursive": True})
            )
            assert clips.get("ok") is True, f"mediapool_list_clips failed: {clips}"
            print(f"[OK] mediapool_list_clips: {clips['total_matched']} clip(s)")

            # 3. Custom-FPS timeline creation checks (59.94 HD & 29.97 UHD)
            orig_tl_name = status["current_timeline"]["name"] if status.get("current_timeline") else None
            created_names: list[str] = []
            try:
                c5994 = parse_tool_json(
                    await session.call_tool(
                        "timeline_create",
                        {
                            "name": "_mcp_verify_5994",
                            "fps": 59.94,
                            "width": 1920,
                            "height": 1080,
                            "start_timecode": "01:00:00:00",
                        },
                    )
                )
                assert c5994.get("ok") is True, f"timeline_create (59.94) failed: {c5994}"
                assert abs(float(c5994["fps"]) - 59.94) < 0.05, f"Unexpected FPS: {c5994}"
                assert c5994["resolution"] == "1920x1080", f"Unexpected resolution: {c5994}"
                created_names.append("_mcp_verify_5994")
                print(
                    f"[OK] timeline_create (59.94 HD): {c5994['name']} "
                    f"fps={c5994['fps']} res={c5994['resolution']} start_tc={c5994['start_timecode']}"
                )

                # 4. Timeline overview, markers, and playhead checks on the temporary timeline
                overview = parse_tool_json(await session.call_tool("timeline_get_overview", {}))
                assert overview.get("ok") is True, f"timeline_get_overview failed: {overview}"
                print(
                    f"[OK] timeline_get_overview: {overview['name']} "
                    f"({overview['fps']} fps, {len(overview['tracks'])} tracks, {overview['total_items']} items)"
                )

                add_m = parse_tool_json(
                    await session.call_tool(
                        "edit_markers",
                        {
                            "action": "add",
                            "target": "timeline",
                            "frame": 0,
                            "color": "Cyan",
                            "name": "_mcp_verify_marker",
                            "note": "Temporary verification marker",
                        },
                    )
                )
                assert add_m.get("ok") is True, f"edit_markers add failed: {add_m}"
                print("[OK] edit_markers (add): marker added at frame 0")

                del_m = parse_tool_json(
                    await session.call_tool(
                        "edit_markers",
                        {"action": "delete", "target": "timeline", "frame": 0},
                    )
                )
                assert del_m.get("ok") is True, f"edit_markers delete failed: {del_m}"
                print("[OK] edit_markers (delete): temporary marker cleaned up")

                ph = parse_tool_json(await session.call_tool("edit_playhead", {}))
                assert ph.get("ok") is True, f"edit_playhead failed: {ph}"
                print(f"[OK] edit_playhead: current_tc={ph['current_timecode']}")

                c2997 = parse_tool_json(
                    await session.call_tool(
                        "timeline_create",
                        {
                            "name": "_mcp_verify_2997",
                            "fps": 29.97,
                            "width": 3840,
                            "height": 2160,
                            "drop_frame": True,
                        },
                    )
                )
                assert c2997.get("ok") is True, f"timeline_create (29.97) failed: {c2997}"
                assert abs(float(c2997["fps"]) - 29.97) < 0.05, f"Unexpected FPS: {c2997}"
                assert c2997["resolution"] == "3840x2160", f"Unexpected resolution: {c2997}"
                created_names.append("_mcp_verify_2997")
                print(
                    f"[OK] timeline_create (29.97 UHD DF): {c2997['name']} "
                    f"fps={c2997['fps']} res={c2997['resolution']} start_tc={c2997['start_timecode']}"
                )
                # Verify project settings were NOT altered by custom-FPS/custom-res timeline creation
                status_after = parse_tool_json(await session.call_tool("resolve_get_status", {}))
                assert status_after.get("project_resolution") == status.get("project_resolution"), (
                    f"Project resolution changed: {status.get('project_resolution')} -> {status_after.get('project_resolution')}"
                )
                assert status_after.get("project_timeline_fps") == status.get("project_timeline_fps"), (
                    f"Project FPS changed: {status.get('project_timeline_fps')} -> {status_after.get('project_timeline_fps')}"
                )
                assert status_after.get("project_playback_fps") == status.get("project_playback_fps"), (
                    f"Project playback FPS changed: {status.get('project_playback_fps')} -> {status_after.get('project_playback_fps')}"
                )
                print(
                    f"[OK] Project settings preserved: res={status_after.get('project_resolution')}, "
                    f"proj_fps={status_after.get('project_timeline_fps')}, "
                    f"playback_fps={status_after.get('project_playback_fps')}"
                )
            finally:
                if orig_tl_name:
                    await session.call_tool("timeline_switch", {"name": orig_tl_name})

                sys.path.insert(
                    0,
                    r"C:\ProgramData\Blackmagic Design\DaVinci Resolve\Support\Developer\Scripting\Modules",
                )
                os.environ["RESOLVE_SCRIPT_API"] = (
                    r"C:\ProgramData\Blackmagic Design\DaVinci Resolve\Support\Developer\Scripting"
                )
                os.environ["RESOLVE_SCRIPT_LIB"] = (
                    r"C:\Program Files\Blackmagic Design\DaVinci Resolve\fusionscript.dll"
                )
                import DaVinciResolveScript as dvr

                res = dvr.scriptapp("Resolve")
                proj = res.GetProjectManager().GetCurrentProject()
                mp = proj.GetMediaPool()
                to_del = []
                for idx in range(1, (proj.GetTimelineCount() or 0) + 1):
                    tl = proj.GetTimelineByIndex(idx)
                    if tl and tl.GetName() in created_names:
                        to_del.append(tl)
                if to_del:
                    mp.DeleteTimelines(to_del)
                    print(f"[OK] Cleaned up temporary timelines: {created_names}")

            print("\nALL MCP VERIFICATION CHECKS PASSED!")


if __name__ == "__main__":
    asyncio.run(run_verification())
