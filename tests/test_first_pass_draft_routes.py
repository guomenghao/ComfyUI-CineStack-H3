"""Test candidate API lookup, scope and error responses."""
import importlib
import json
import sys
from types import SimpleNamespace
import unittest
from unittest import mock

import test_segment_seed_refine_only as fixture


class FirstPassDraftRouteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        host = SimpleNamespace(get_temp_directory=lambda: "/unused")
        with mock.patch.dict(sys.modules, {"folder_paths": host,
                                           "server": SimpleNamespace(PromptServer=None)}):
            self.routes = importlib.import_module(fixture.PKG + ".director.http_routes")
        self.drafts = importlib.import_module(fixture.PKG + ".director.first_pass_drafts")

    async def test_list_requires_project_scope_and_disables_browser_cache(self):
        candidate = {"id": "1" * 32, "title": "初稿 B", "status": "ready"}
        with mock.patch.object(self.drafts, "list_drafts", return_value=[candidate]) as load:
            invalid = await self.routes.cinestack_list_first_pass_drafts(
                SimpleNamespace(query={"node_id": "56", "cache_name": ""})
            )
            self.assertEqual(invalid.status, 400)
            load.assert_not_called()
            response = await self.routes.cinestack_list_first_pass_drafts(
                SimpleNamespace(query={"node_id": "56", "cache_name": " Film A "})
            )
            load.assert_called_once_with("Film_A_56")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(json.loads(response.text), {"drafts": [candidate]})

    async def test_detail_returns_snapshot_and_reports_unavailable_draft(self):
        draft_id = "2" * 32
        candidate = {"id": draft_id, "snapshot": {"timeline_data": "{}"}}
        request = SimpleNamespace(query={"node_id": "56", "cache_name": "Film"},
                                  match_info={"draft_id": draft_id})
        with mock.patch.object(self.drafts, "get_draft", return_value=candidate) as load:
            response = await self.routes.cinestack_get_first_pass_draft(request)
            load.assert_called_once_with("Film_56", draft_id)
        self.assertEqual(response.status, 200)
        self.assertEqual(json.loads(response.text), {"draft": candidate})
        with mock.patch.object(self.drafts, "get_draft", side_effect=ValueError("候选已失效")):
            response = await self.routes.cinestack_get_first_pass_draft(request)
        self.assertEqual(response.status, 404)
        self.assertEqual(json.loads(response.text), {"error": "候选已失效"})
