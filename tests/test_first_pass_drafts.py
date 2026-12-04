"""Exercise whole-timeline drafts through the CPU executor and real FFmpeg."""

import hashlib
import importlib
import json
from pathlib import Path
import subprocess
import unittest
from unittest import mock

import test_rolling as rolling


fixture = rolling.f
torch = fixture.torch
PROJECT = "draft studio"
NODE_ID = "56"
DRAFT_A = "a" * 32
DRAFT_B = "b" * 32
DRAFT_C = "c" * 32
REFINE_RUN = "d" * 32
SEEDS_A = (0, 101, 102, 103, 104)
SEEDS_B = (200, 201, 202, 203, (1 << 64) - 1)
SEEDS_C = (300, 301, 302, 303, 304)
COLORS_A = (0.11, 0.17, 0.14, 0.21, 0.19)
COLORS_B = (0.62, 0.69, 0.65, 0.74, 0.71)
COLORS_C = (0.37, 0.43, 0.40, 0.49, 0.46)
COLORS_LEGACY = (0.85, 0.92, 0.87, 0.96, 0.90)


class FirstPassDraftTests(unittest.TestCase):
    def setUp(self):
        self.runner = rolling.RollingTests()
        self.runner.setUp()
        self.addCleanup(self.runner.doCleanups)
        self.output = self.runner.case.output
        self.project_key = fixture.cache.resolve_segment_cache_key(PROJECT, NODE_ID)

    def plan(self, seeds, *, draft_id=None, action="capture", title=None, upstream_model=None):
        mode = "first_pass" if action == "capture" else "refine_only"
        plan = self.runner.build(seeds, mode)
        plan.export_mode = "all"
        plan.raw["output"].update(exportMode="all", audioMode="generate")
        if draft_id is not None:
            command = {"action": action, "id": draft_id}
            if title is not None:
                command["title"] = title
            if action == "refine":
                command["runId"] = REFINE_RUN
            plan.raw["firstPassDraft"] = command
        if upstream_model is not None:
            plan._draft_node_id = NODE_ID
            plan._draft_prompt = {
                NODE_ID: {"class_type": "CineStackH3Director", "inputs": {"model": ["1", 0]}},
                "1": {"class_type": "UNETLoader", "inputs": {"unet_name": upstream_model}},
            }
        return plan

    def execute(self, plan, *, colors=None, project=PROJECT, node_id=NODE_ID, cfg=1.0,
                sampled=None, refined=None):
        expected_colors = dict(zip((segment.first_pass_seed for segment in plan.segments), colors or ()))

        def condition(**_options):
            latent = torch.zeros(1, 2, 1, 2, 2)
            return [], [], {"samples": latent}, "draft fixture"

        def sample(**options):
            seed = options["seed"]
            if sampled is not None:
                sampled.append(seed)
            if seed not in expected_colors:
                raise AssertionError(f"Unexpected first sample with seed {seed}")
            latent = options["latent"]
            value = expected_colors[seed]
            return {**latent, "samples": torch.full_like(latent["samples"], value),
                    "audio_fixture_value": value / 4}

        def refine(_plan, segment, **options):
            samples = options["samples"]
            latent = samples["samples"]
            video = latent[0] if isinstance(latent, tuple) else latent
            if refined is None:
                raise AssertionError(f"Unexpected refinement of shot {segment.timeline_index + 1}")
            refined.append((segment.timeline_index + 1, options["seed"], video.flatten()[0].item()))
            video = video * 0.8
            return {**samples, "samples": (video, *latent[1:]) if isinstance(latent, tuple) else video}, "draft refined"

        def decode(samples, *_args, decode_audio=True):
            latent = samples["samples"]
            video = latent[0] if isinstance(latent, tuple) else latent
            value = video.flatten()[0].item()
            audio = None
            if decode_audio:
                audio = {"sample_rate": 48_000, "waveform": torch.full((1, 2, 10_000), samples["audio_fixture_value"])}
            return torch.full((5, 32, 32, 3), value), audio

        with mock.patch.multiple(
            fixture.core, cleanup_segment_vram=lambda **_options: None,
            run_cineStack_conditioning=condition, sample_single_stage=sample,
            apply_segment_refine=refine, _decode_av_latent=decode,
            concat_continuous_chunks=mock.Mock(side_effect=AssertionError("full IMAGE concat")),
        ):
            return fixture.core.execute_director_plan_core(
                plan, node_id=node_id, cache_name=project, model=object(), vae=object(),
                audio_vae=None, clip=object(), seed=999, cfg=cfg, clear_vram_between_segments=False,
            )

    def drafts(self):
        return importlib.import_module(fixture.PKG + ".director.first_pass_drafts")

    def preview_path(self, result):
        self.assertTrue(result["complete"])
        self.assertEqual(result["scope"], "timeline")
        self.assertEqual(result["type"], "output")
        path = self.output / result["subfolder"] / result["filename"]
        self.assertTrue(path.is_file(), path)
        return path

    def assert_shots(self, path, stage, colors, seeds):
        frames = self.runner.pixels(path)
        manifest = json.loads((path.parent / "manifest.json").read_text(encoding="utf-8"))["full_export"]
        self.assertEqual(len(frames), 25)
        self.assertEqual([row["segment"] for row in manifest["segments"]], list(range(1, 6)))
        self.assertEqual([row["first_pass_seed"] for row in manifest["segments"]], list(map(str, seeds)))
        for row, color in zip(manifest["segments"], colors):
            clip = row[stage]
            start, count = clip["start_frame"], clip["frames"]
            self.assertEqual(count, 5)
            self.assertAlmostEqual(frames[start:start + count].mean().item(), color, delta=0.035)

    def assert_audio(self, path, colors):
        pcm = subprocess.check_output([
            rolling.video._ffmpeg_bin(), "-v", "error", "-i", str(path), "-map", "0:a:0",
            "-ar", "48000", "-ac", "2", "-f", "f32le", "-",
        ])
        samples = torch.frombuffer(bytearray(pcm), dtype=torch.float32).reshape(-1, 2)
        self.assertLess(abs(len(samples) - 50_000), 2048)
        for index, color in enumerate(colors):
            start = index * 10_000 + 4000
            self.assertAlmostEqual(samples[start:start + 2000].mean().item(), color / 4, delta=0.025)

    def capture(self, draft_id, seeds, colors, title=None, upstream_model=None):
        plan = self.plan(seeds, draft_id=draft_id, title=title, upstream_model=upstream_model)
        sampled = []
        self.execute(plan, colors=colors, sampled=sampled)
        self.assertEqual(sampled, list(seeds))
        draft_cache = fixture.cache._cache_dir(f"_first_pass_draft_{draft_id}")
        self.assertTrue((draft_cache / "seg_0000.pre.av.pt").is_file(), "draft cache was never written")
        return self.drafts().get_draft(self.project_key, draft_id)

    def cache_witness(self, key):
        cache = fixture.cache._cache_dir(key)
        paths = sorted(path for path in cache.glob("*") if path.is_file())
        self.assertIn(cache / "rolling_videos.json", paths)
        for index in range(5):
            with self.subTest(key=key, index=index):
                self.assertIn(cache / f"seg_{index:04d}.pre.av.pt", paths)
                self.assertIn(cache / f"seg_{index:04d}.pre.boundary.pt", paths)
        return {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}

    def test_capture_three_previews_and_refine_only_b_without_touching_previous_results(self):
        legacy = self.plan(SEEDS_B)
        self.execute(legacy, colors=COLORS_LEGACY)
        before = self.cache_witness(self.project_key)
        files = {}
        caches = {}
        variants = (
            (DRAFT_A, "方案 A", SEEDS_A, COLORS_A),
            (DRAFT_B, "方案 B", SEEDS_B, COLORS_B),
            (DRAFT_C, "方案 C", SEEDS_C, COLORS_C),
        )
        for draft_id, title, seeds, colors in variants:
            with self.subTest(draft=title):
                entry = self.capture(draft_id, seeds, colors, title)
                self.assertEqual((entry["id"], entry["title"], entry["status"]), (draft_id, title, "ready"))
                timeline = entry["snapshot"]["timeline_data"]
                if isinstance(timeline, str):
                    timeline = json.loads(timeline)
                self.assertEqual([row["first_pass_seed"] for row in timeline["segments"]], list(map(str, seeds)))
                preview_path = self.preview_path(entry["preview"])
                files[draft_id] = (preview_path, hashlib.sha256(preview_path.read_bytes()).hexdigest())
                self.assert_shots(preview_path, "first", colors, seeds)
                cache_key = f"_first_pass_draft_{draft_id}"
                caches[cache_key] = self.cache_witness(cache_key)

        self.assertEqual(len({item[0] for item in files.values()}), 3)
        self.assertEqual({row["id"]: row["status"] for row in self.drafts().list_drafts(self.project_key)},
                         {DRAFT_A: "ready", DRAFT_B: "ready", DRAFT_C: "ready"})
        self.assertEqual(self.cache_witness(self.project_key), before)

        b = self.plan(SEEDS_B, draft_id=DRAFT_B, action="refine")
        sampled, refined = [], []
        self.execute(b, sampled=sampled, refined=refined)
        self.assertEqual(sampled, [])
        self.assertEqual([(shot, seed) for shot, seed, _ in refined], list(enumerate(SEEDS_B, 1)))
        for (_, _, value), color in zip(refined, COLORS_B):
            self.assertAlmostEqual(value, color, places=5)
        results = {item["stage"]: item for item in b._rolling_video_results}
        self.assertEqual(self.preview_path(results["first"]), files[DRAFT_B][0])
        final = self.preview_path(results["final"])
        self.assertNotIn(final, [item[0] for item in files.values()])
        self.assert_shots(final, "final", [color * 0.8 for color in COLORS_B], SEEDS_B)
        self.assert_audio(files[DRAFT_B][0], COLORS_B)
        self.assert_audio(final, COLORS_B)
        for preview, original_hash in files.values():
            self.assertEqual(hashlib.sha256(preview.read_bytes()).hexdigest(), original_hash)
        for cache_key, hashes in caches.items():
            self.assertEqual(self.cache_witness(cache_key), hashes)
        self.assertEqual(self.cache_witness(self.project_key), before)

    def test_missing_draft_latent_does_not_fall_back_to_legacy_cache(self):
        self.execute(self.plan(SEEDS_B), colors=COLORS_LEGACY)
        before = self.cache_witness(self.project_key)
        self.capture(DRAFT_B, SEEDS_B, COLORS_B)
        latent = fixture.cache._cache_dir(f"_first_pass_draft_{DRAFT_B}") / "seg_0002.pre.av.pt"
        latent.unlink()
        b = self.plan(SEEDS_B, draft_id=DRAFT_B, action="refine")
        with self.assertRaisesRegex(ValueError, "第 3 段|seg_0002"):
            self.execute(b)
        self.assertEqual(self.cache_witness(self.project_key), before)
        self.assertIsNone(b.segment_mp4_run_dir)

    def test_refine_rejects_draft_from_different_cache_project(self):
        self.capture(DRAFT_B, SEEDS_B, COLORS_B)
        for project, node_id in (("another studio", NODE_ID), (PROJECT, "57")):
            with self.subTest(project=project, node_id=node_id):
                b = self.plan(SEEDS_B, draft_id=DRAFT_B, action="refine")
                with self.assertRaisesRegex(ValueError, "草稿|候选"):
                    self.execute(b, project=project, node_id=node_id)
                self.assertIsNone(b.segment_mp4_run_dir)

    def test_ready_drafts_survive_restart_and_an_incomplete_one_is_interrupted(self):
        store = self.drafts()
        self.capture(DRAFT_B, SEEDS_B, COLORS_B)
        # Simulate a stopped process that could not mark its active run failed.
        with mock.patch.object(store.DraftRun, "fail"):
            incomplete = self.plan(SEEDS_C, draft_id=DRAFT_C)
            with self.assertRaisesRegex(AssertionError, "Unexpected first sample"):
                self.execute(incomplete)
        with mock.patch.object(store, "_INSTANCE_ID", "restarted"):
            by_id = {draft["id"]: draft for draft in store.list_drafts(self.project_key)}
            self.assertEqual(by_id[DRAFT_B]["status"], "ready")
            self.assertEqual(by_id[DRAFT_C]["status"], "interrupted")
            self.assertIsNone(by_id[DRAFT_C]["preview"])
            self.assertEqual(store.get_draft(self.project_key, DRAFT_B)["id"], DRAFT_B)
            with self.assertRaisesRegex(ValueError, "尚未完成"):
                store.get_draft(self.project_key, DRAFT_C)

    def test_refine_rejects_replaced_file_of_recognized_loader(self):
        model = self.output / "fixture.safetensors"
        model.write_bytes(b"first model")
        with mock.patch.object(fixture.cache.folder_paths, "get_full_path", return_value=str(model), create=True):
            self.capture(DRAFT_B, SEEDS_B, COLORS_B, upstream_model=model.name)
            model.write_bytes(b"different model data")
            b = self.plan(SEEDS_B, draft_id=DRAFT_B, action="refine", upstream_model=model.name)
            with self.assertRaisesRegex(ValueError, "上游|模型|首采依赖"):
                self.execute(b)
            self.assertIsNone(b.segment_mp4_run_dir)

    def test_refine_rejects_changed_upstream_graph_or_sampling_options(self):
        self.capture(DRAFT_B, SEEDS_B, COLORS_B, upstream_model="fixture-a.safetensors")
        cases = (
            ("fixture-b.safetensors", 1.0, "上游|模型"),
            ("fixture-a.safetensors", 2.0, "CFG|cfg"),
        )
        for model, cfg, reason in cases:
            with self.subTest(model=model, cfg=cfg):
                b = self.plan(SEEDS_B, draft_id=DRAFT_B, action="refine", upstream_model=model)
                with self.assertRaisesRegex(ValueError, reason):
                    self.execute(b, cfg=cfg)
                self.assertIsNone(b.segment_mp4_run_dir)


if __name__ == "__main__":
    unittest.main()
