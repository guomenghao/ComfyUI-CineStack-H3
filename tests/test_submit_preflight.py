"""Verify ordinary submission warnings without touching video or latent payloads."""

import ast
import asyncio
import importlib
import json
import logging
import re
import unittest
from unittest import mock

from aiohttp import web

import test_segment_seed_refine_only as fixture


junctions = importlib.import_module(fixture.PKG + ".director.junctions")
store = importlib.import_module(fixture.PKG + ".director.rolling_store")


class SubmitPreflightTests(unittest.TestCase):
    def setUp(self):
        self.case = fixture.SegmentSeedTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.root = fixture.cache._cache_dir("56")
        self.timeline = self.case.build((100, 200, 300, 400, 500)).raw
        self.timeline.update(executionMode="first_pass", runSelectEnabled=True, runSelection=[2])
        self.timeline["output"].update(exportMode="segments", continuityEnabled=True)

    def inspect(self, *, with_submit_report=True):
        path = fixture.ROOT / "director/http_routes.py"
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        handler = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef)
                       and node.name == "minimax_first_pass_cache_status")
        namespace = {"__package__": fixture.PKG + ".director", "web": web, "re": re,
                     "json": json, "log": logging.getLogger(__name__)}
        exec(compile(ast.Module(body=[handler], type_ignores=[]), str(path), "exec"), namespace)
        body = {"node_id": "56", "timeline_data": self.timeline, "seed": 999, "steps": 25,
                "sampler": "res_multistep", "scheduler": "simple",
                "refine": {"enabled": True, "mode": "refine", "has_sigmas_tensor": True}}
        request = mock.Mock(json=mock.AsyncMock(return_value=body))
        with mock.patch.object(fixture.torch, "load", side_effect=AssertionError("cannot load tensors for status")), \
             mock.patch.object(junctions, "_video_window", side_effect=AssertionError("cannot decode for status")), \
             mock.patch.object(store, "_has_audio", side_effect=AssertionError("cannot inspect media for status")):
            response = asyncio.run(namespace[handler.name](request))
        self.assertEqual(response.status, 200, response.text)
        result = json.loads(response.text)
        self.assertIn("can_confirm_refine", result)
        return result["submit_preflight"] if with_submit_report else result

    def test_first_pass_reports_both_missing_connected_neighbours_without_creating_cache(self):
        report = self.inspect()
        self.assertEqual(report["status"], "blocked")
        self.assertEqual([(row["code"], row["segment"], row["neighbor"], row["side"]) for row in report["issues"]],
                         [("neighbor_missing", 3, 2, "left"), ("neighbor_missing", 3, 4, "right")])
        self.assertIn("cached end of shot 2", report["issues"][0]["message_en"])
        self.assertIn("cached start of shot 4", report["issues"][1]["message_en"])
        self.assertFalse(self.root.parent.exists())

    def test_disconnected_neighbour_and_selected_neighbour_are_not_required(self):
        self.timeline["segments"][3]["continuityFromPrev"] = False
        self.timeline["runSelection"] = [1, 2]
        self.timeline["segments"][1]["continuityFromPrev"] = False
        self.assertEqual(self.inspect(), {"status": "ready", "issues": []})

    def test_rolling_all_requires_matching_stage_for_unselected_shots(self):
        self.timeline["output"].update(exportMode="all", rollingGeneration=True)
        self.timeline["executionMode"] = "refine_only"
        self.root.mkdir(parents=True)
        video = self.case.output / "preview.mp4"
        video.write_bytes(b"represented by file metadata only")
        clip = {"path": str(video), "stamp": store._stamp(video),
                "width": 32, "height": 32, "start_frame": 0, "frames": 5}
        index = self.root / "rolling_videos.json"
        rows = {str(i): {"first": clip, "audio_mode": "mute"} for i in (0, 1, 3, 4)}
        rows["0"]["final"] = {**clip, "path": str(self.case.output / "missing.mp4")}
        rows["1"]["final"] = clip
        before = json.dumps({"version": 1, "segments": rows})
        index.write_text(before, encoding="utf-8")

        report = self.inspect()
        self.assertEqual(report["status"], "blocked")
        self.assertEqual([(row["code"], row["segment"], row["stage"]) for row in report["issues"]], [
            ("rolling_stage_mismatch", 1, "final"), ("rolling_stage_missing", 4, "final"),
            ("rolling_stage_missing", 5, "final"),
        ])
        self.assertEqual(report["issues"][1]["message_en"], "Shot 4 has no saved final video.")
        self.assertEqual(index.read_text(encoding="utf-8"), before)

    def test_runtime_still_rejects_corrupt_identity_and_reports_when_sampling_has_finished(self):
        plan = self.case.build((100, 200))
        plan.raw["executionMode"] = "first_pass"
        plan.raw["output"]["rollingGeneration"] = True
        plan.run_indices = frozenset({1})
        self.root.mkdir(parents=True)
        video = self.case.output / "preview.mp4"
        video.write_bytes(b"stored result")
        clip = {"path": str(video), "stamp": store._stamp(video),
                "width": 32, "height": 32, "start_frame": 0, "frames": 5}
        entry = {"identity": None, "first": clip, "audio_mode": "mute"}
        index = self.root / "rolling_videos.json"

        def write_index():
            index.write_text(json.dumps({"version": 1, "segments": {"0": entry}}), encoding="utf-8")

        write_index()
        with self.assertRaisesRegex(ValueError, "未开始采样[\\s\\S]*第 1 段：已有结果身份记录损坏"):
            store.RollingStore(plan, "56")
        entry["identity"] = fixture.cache.first_pass_cache_fingerprint(plan.segments[0], plan)
        write_index()
        runtime = store.RollingStore(plan, "56")
        video.unlink()
        with self.assertRaisesRegex(ValueError, "本轮选中段已生成，整片合并已停止[\\s\\S]*第 1 段：视频缺失"):
            runtime.commit(None)

    def test_old_manifest_may_fill_missing_slots_but_does_not_override_existing_rows(self):
        self.timeline["executionMode"] = "refine_only"
        self.timeline["output"].update(exportMode="all", rollingGeneration=True, rollingBaseManifest="old")
        self.assertEqual(self.inspect()["status"], "unverified")
        self.assertFalse(self.root.exists())
        self.root.mkdir(parents=True)
        (self.root / "rolling_videos.json").write_text('{"version":1,"segments":{"0":{}}}', encoding="utf-8")
        report = self.inspect()
        self.assertEqual(report["status"], "blocked")
        self.assertEqual([issue["segment"] for issue in report["issues"]], [1])

    def test_external_group_dependencies_are_unverified(self):
        self.timeline["output"].update(exportMode="all", rollingGeneration=True)
        self.timeline["externalGroups"] = {"active": True, "count": 5}
        report = self.inspect()
        self.assertEqual(report["status"], "unverified")
        self.assertEqual([issue["code"] for issue in report["issues"]], ["external_unverified"])

    def test_candidate_remains_outside_ordinary_report(self):
        self.timeline["firstPassDraft"] = {"action": "capture", "id": "a" * 32}
        self.assertNotIn("submit_preflight", self.inspect(with_submit_report=False))


if __name__ == "__main__":
    unittest.main()
