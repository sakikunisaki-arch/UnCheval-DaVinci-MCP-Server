"""Access is chosen at startup, independently of the calling model."""

import asyncio
import os
import unittest
from unittest import mock

from uncheval_davinci_mcp_server import server
from uncheval_davinci_mcp_server.resolve_client import ResolveClient
from fake_resolve import ResolveTest


class Permissions(ResolveTest):
    def test_only_exactly_one_enables_writes(self):
        reads = {"resolve_get_status", "mediapool_list_bins", "mediapool_list_clips",
                 "timeline_get_overview", "edit_markers", "edit_playhead"}
        for value in (None, "", "0", "false", "true", " 1", "1"):
            with self.subTest(value=value), mock.patch.dict(os.environ):
                os.environ.pop("RESOLVE_MCP_ALLOW_WRITE", None)
                if value is not None:
                    os.environ["RESOLVE_MCP_ALLOW_WRITE"] = value
                client = ResolveClient()
                with mock.patch.object(server, "client", client):
                    tools = {t.name for t in asyncio.run(server.create_server().list_tools())}
                    if value == "1":
                        self.assertEqual(len(tools), 23)
                        self.assertTrue(reads < tools)
                        self.assertTrue(client.change(lambda: True))
                    else:
                        self.assertEqual(tools, reads)
                        os.environ["RESOLVE_MCP_ALLOW_WRITE"] = "1"
                        change = mock.Mock()
                        with self.assertRaises(PermissionError):
                            client.change(change)
                        change.assert_not_called()
                        self.assertEqual(server.mediapool_delete_clips(["x"], confirm=True)["error_type"], "PermissionError")

    def test_mixed_tools_can_still_read(self):
        timeline = self.timeline(29.97)
        timeline.mark(10)
        with mock.patch.object(server.client, "allow_write", False):
            self.assertEqual(server.edit_markers("list")["marker_count"], 1)
            self.assertTrue(server.edit_playhead()["ok"])
            for answer in (server.edit_markers("add"), server.edit_markers("delete", frame=10),
                           server.edit_playhead(offset_sec=0), server.edit_playhead(timecode="01:00:01:00")):
                self.assertEqual(answer["error_type"], "PermissionError")
            self.assertEqual(timeline.project.calls, [])
