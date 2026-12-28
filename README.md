# UnCheval-DaVinci-MCP-Server

English | [日本語](README.ja.md)

A local MCP (Model Context Protocol) server for **editing** and **clip management** in DaVinci Resolve Studio (21 or later).
It is the sibling MCP server of the UnCheval desktop app. The standalone server has been tested with **Antigravity**, **LM Studio** (local LLMs), the **Claude Code app**, the **Codex app**, and **Strata**.

This is an independent project. It is not made, endorsed or supported by Blackmagic Design. DaVinci Resolve is a trademark of Blackmagic Design.

## Features (made with local LLMs in mind)
* **Runs offline (stdio)**: it is started directly with the Python in `.venv`, without delays and without network access.
* **6 read tools, 23 tools with writes enabled**: the number of tools, their arguments and the size of their answers are kept small, so that local LLMs can call them correctly.
* **Seconds (`position_sec`) and frames**: placing, moving, trimming and markers work with seconds from the start of the timeline.
* **Reconnects by itself, structured errors**: it reconnects after DaVinci Resolve was restarted, and errors come as JSON with a reason.
* **Safeguards**: deleting clips from the media pool needs `confirm=True`. Edits that cannot be done are refused beforehand, and results are read back and reported (see [How edits work](#how-edits-work)).

## Requirements
1. **DaVinci Resolve Studio** is running. It was checked with 21.1.2 on Windows 11. With 21.1.2 on macOS 27.2.1, removing silence, editing clips with changed speed, and cutting by speaker were checked from the UnCheval chat. The location for Linux is built in too, but has not been tried yet.
2. In DaVinci Resolve, **Preferences > System > General > External scripting using** is set to **Local**.
3. [uv](https://docs.astral.sh/uv/). Python 3.12 is used (3.11 also works); uv gets it if you do not have it.

## Setup
Run this in this folder. It creates `.venv` with everything the server needs.

```powershell
uv sync --python 3.12
```

For UnCheval, put this folder next to the folder of UnCheval and keep its name, `UnCheval-DaVinci-MCP-Server`. The app finds it by itself.

## Access and privacy

The standalone server starts **read-only**. It offers `resolve_get_status`, `mediapool_list_bins`, `mediapool_list_clips`, `timeline_get_overview`, `edit_markers` (only `action="list"`) and `edit_playhead` (without arguments). A model cannot enable writes through a tool call.

To allow editing, add `"RESOLVE_MCP_ALLOW_WRITE": "1"` to this server's existing `env` object in your MCP client configuration and restart the server. Only the exact string `1` enables writes. Remove it or set it to `"0"` and restart to restore read-only access. Updated UnCheval sets it to `"1"` for its chat server by default. You can override it in `mcp_env`.

Grant write access only to trusted clients. A model can supply `confirm=True` itself. The server does not ask for human approval. Even in read-only mode, replies may include project names, clip names, metadata and full local media paths. A client using an external LLM may send those replies to its provider. Check the client's model and data sharing settings before connecting.

**Duplicate the timeline before editing and work on the copy.** With macOS 27.2.1 and the real Resolve 21.1.2, we checked that removing silence keeps other tracks in sync and that edits preserve existing speed changes. This does not cover every kind of timeline, so check the result in Resolve after an edit.

The UnCheval chat does not support placing or moving still images. Do it in Resolve. We have yet to check whether UnCheval shows false speed warnings when still images are trimmed or deleted. When you ask the UnCheval chat for cuts by speaker, the model guesses who is speaking from what is said, so it may choose another person's words.

## Tools with writes enabled (23)

### Status and navigation
| Tool | What it does |
| :--- | :--- |
| `resolve_get_status` | Version, current page, project (with playback fps and resolution), list of timelines, fps and playhead |
| `resolve_open_page` | Switches the page (`media`, `photo`, `cut`, `edit`, `fusion`, `color`, `fairlight`, `deliver`) |
| `resolve_save_project` | Saves the current project |

### Clip management (media pool)
| Tool | What it does |
| :--- | :--- |
| `mediapool_list_bins` | Bins (folders) with the number of clips |
| `mediapool_list_clips` | Clips of a bin, or of the bins below it as well (with search and a limit) |
| `mediapool_create_bin` | Creates a bin (returns the existing one if there is one with that name) |
| `mediapool_import_media` | Imports local files or folders into the media pool |
| `mediapool_move_clips` | Moves clips to a bin |
| `mediapool_update_clip` | Name, clip color, flags, In and Out points, metadata |
| `mediapool_delete_clips` | Deletes clips (needs `confirm=True`). Deleting a timeline there deletes the whole edit, which `warnings` point out |

### Timelines
| Tool | What it does |
| :--- | :--- |
| `timeline_create` | Creates a timeline (optional `fps` / `width` / `height` / `scan_type` / `drop_frame` / `start_timecode` / first clips). It is read back, and if it differs from the request, it is removed again and an error is returned. Clips whose fps does not fit, and clips whose picture and sound have different In points, are refused before anything is created |
| `timeline_switch` | Switches the active timeline by name |
| `timeline_get_overview` | Tracks, placed clips (`item_id`, seconds, frames and so on) and markers |
| `timeline_manage_track` | Adds, deletes, renames, enables, disables, locks and unlocks tracks. Names the clips that went with a deleted track |

### Editing
| Tool | What it does |
| :--- | :--- |
| `edit_add_clips` | Adds clips from the media pool to the timeline (position, track and source In and Out are optional). Never overwrites |
| `edit_move_clip` | Moves a clip (seconds or frames, to another track, with its linked clips). Refuses occupied destinations |
| `edit_trim_clip` | Trims the start and end of a clip (seconds or frames, with its linked clips) |
| `edit_delete_clips` | Deletes only the clips that are named (with ripple if wanted), or closes all gaps |
| `edit_clip_properties` | Transform (zoom, pan, tilt, rotation), opacity, volume, fades, enabled, color |
| `edit_add_transition` | Adds a transition (Cross Dissolve and so on) |
| `edit_markers` | Adds, deletes and lists markers of the timeline, of clips and of the media pool |
| `edit_playhead` | Reads or moves the playhead (timecode or seconds, with drop-frame and interlaced timelines) |
| `edit_ripple_delete_silence` | Cuts the silent parts out of an audio clip |

## How edits work
Resolve sometimes reports success although something else happened. So the server checks before an edit and refuses what cannot be done. After an edit it reads the timeline back and reports differences.

* **Refused**: returns `ok: false` with the reason in `error`. Nothing has changed.
* **Empty tracks** can return `None`. The server reads the list again and checks the track count and timeline ID. If both reads return `None`, it treats the track as empty only if it still exists and both checks agree. A persistent list failure with otherwise valid metadata can look identical.
* **Unconfirmed edits** return `ok: false` and `uncertain: true` if an exception occurs after sending a change, including a lost connection. A failed timeline creation with a verified rollback is exempt. The server retries failed readbacks up to twice and never resends the edit. Stop editing and check Resolve before sending another request.
* **Came out differently**: returns `ok: false` with the position that was asked for and the actual one. What has changed stays as it is.
* **`warnings`**: the request was carried out, but something else changed too (clips that were overwritten or cut, sound that was left behind, and so on).
* **Placing**: never overwrites. The picture goes to the track `track_index`, and the sounds go to one track each from that number on. If there is not enough room on any one of them, nothing is placed, and the answer says how much room there is. Without a position, clips go behind the last clip on the tracks they use.
* **In and Out points**: without a range, a clip is placed from its In to its Out point (all of it, if there are none). Clips whose picture and sound have different In points are refused, because Resolve would place the two apart. Give a range, or place picture and sound separately with `media_type`.
* **Moving, and trims that extend**: if another clip would be overwritten, even on a linked track or during an intermediate trim step, the request is refused. Touching edges are allowed.
* **Speed changes** are temporarily disabled. Supplying a number for `speed_percent` or setting `ripple_on_speed=true` rejects the entire request, including other properties.
* **Silence removal** checks the target and linked tracks for locks. It compares clip positions and lengths after the edit. Check sync in Resolve, especially on locked tracks. The server cannot verify the exact silent intervals.
* **Trimming**: linked clips change by the same length. If the sound begins before its picture, that offset stays the same. If there is not enough material, the trim is refused instead of being done in part. Generators such as "Solid Color" and subtitles cannot be trimmed by scripts. Text+ can only be extended by as much as it was shortened.
* **Deleting**: only the clips in `item_ids` are deleted. To delete linked sound too, add its `item_id`. With `ripple`, the time of the deleted clips is cut out of every track, so titles and music are cut as well.
* **Closing gaps**: markers move together with the clips. Markers inside a gap move forward by the length that is closed, so they end up on another clip. A marker already on that frame is replaced, and markers that would be before the start of the timeline are lost. `warnings` say which ones.
* **Locked tracks**: if a clip is on a locked track, the edit is refused. With ripple deletes and closing gaps, only the locked tracks stay where they are, and `warnings` say from where on they are out of sync.
* **Frame rates**: clips at 23.976 / 29.97 / 59.94 fps cannot go on timelines at 24 / 25 / 30 / 50 / 60 fps, and the other way round, because Resolve would place another part of the clip than the one asked for. The exception is clips at 25 and 50 fps, which can go on any timeline. There is no limit for stills and audio files.
* **Order and pauses**: calls are carried out one at a time, even if they arrive together, with 0.3 seconds after each change. Without the pause, Resolve has crashed.

## Interlaced and drop-frame timelines
To create a 1080 59.94i (29.97 DF) timeline, pass this to `timeline_create`.

```json
{"name": "OA_v1", "fps": 29.97, "width": 1920, "height": 1080, "scan_type": "interlaced", "drop_frame": true, "start_timecode": "01:00:00;00"}
```

* **`scan_type`**: `interlaced` (50i / 59.94i / 60i, upper field first) or `progressive`. If it is omitted, the scan type is left to Resolve.
* **`fps`**: with `interlaced`, 59.94i can be given as 29.97 or as 59.94. Resolve counts interlaced timelines in fields, so the `fps` in the answer is 59.94.
* **The end of the timecode is a field number**: in the API of Resolve, the last two digits at 59.94i run from 00 to 59, two per frame (4 seconds and 20 frames is `00:00:04;40`). The `timecode` of `edit_playhead` uses these numbers too. With `offset_sec` nothing has to be converted, and the playhead always goes to the start of a frame.
* **Positions in seconds**: the `position_sec` of `edit_add_clips` and `edit_move_clip` goes to the start of the nearest frame. `record_frame` and `start_frame` are used as they are, counted in fields, so give even numbers.
* **Lengths of trims**: seconds given to `edit_trim_clip` become the nearest number of frames. `trim_start_frames` and `trim_end_frames` count fields, so give even numbers. Trimming a picture by an odd number is refused.
* **Drop-frame**: `drop_frame` works only at 29.97 / 59.94 fps. If `start_timecode` is written with `;`, set `drop_frame` to `true` as well. For interlaced timelines, `start_timecode` has to end in 00.
* **Reading back**: after the timeline was created, those of fps, resolution, scan type, drop-frame and start timecode that you gave are read back. If one differs, the timeline is deleted and `ok: false` is returned. The project settings are put back, and any that stayed different are named in `warnings` (in `error` after a failure).

---

## Tests
These run without Resolve and never connect to it.

```powershell
.venv\Scripts\python.exe -m unittest discover -s tests
```

`tests/verify_mcp.py` is different: it creates timelines and markers in the **project that is open** in the running Resolve, and deletes them after checking. Always open a project made for testing first. Run it with `RESOLVE_MCP_ALLOW_WRITE=1` in its environment.

---

## Setting up Antigravity
Add the contents of `configs/antigravity_mcp.json` to `~/.gemini/config/mcp_config.json`. Change `C:\\path\\to` to the place of this folder.

## Setting up LM Studio
1. Open LM Studio (a version that supports MCP) and open **`Edit mcp.json`** in the **Program** (or Integrations / MCP) tab on the right.
2. Add the contents of `configs/lmstudio_mcp.json` to `mcpServers`, change `C:\\path\\to` to the place of this folder, and save.
3. Load a local model that supports **tool use** (such as Qwen3, Llama 3.3, Gemma or Mistral), turn on the tools in the chat, and tell it what to do.

### Suggested system prompt for local LLMs (LM Studio)
```text
You are a video editing assistant that controls DaVinci Resolve Studio through MCP tools.
Before you edit, always call resolve_get_status and timeline_get_overview or mediapool_list_clips to get the current clip_id, item_id and fps.
Before you delete anything or do anything else that is hard to undo, make clear what it affects and be careful.
If ok is false in a result, always tell the user the reason in error. If there are warnings, always tell the user what they say.
```

## License
MIT License. See [LICENSE](LICENSE).

The parts it needs (the MCP Python SDK and others, listed in `uv.lock`) are not included. They are downloaded from their official distributors during the setup, and their own licenses apply. `DaVinciResolveScript` is part of DaVinci Resolve and is loaded from your installation.
