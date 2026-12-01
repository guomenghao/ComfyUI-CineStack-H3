"""Five-shot selective rebuild using CPU fixtures and the real disk export path."""
import json
from pathlib import Path
import subprocess
import unittest
from unittest import mock

import test_rolling as rolling


fixtures = rolling.f
torch = fixtures.torch


class SelectedShotRegression(unittest.TestCase):
    def setUp(self):
        self.runner = rolling.RollingTests()
        self.runner.setUp()
        self.addCleanup(self.runner.doCleanups)

    def plan(self, seeds, mode, selected=None):
        plan = self.runner.build(seeds, mode)
        plan.export_mode = "all"
        plan.raw["output"].update(exportMode="all", audioMode="generate")
        plan.run_indices = None if selected is None else frozenset(selected)
        plan.width = plan.height = 96
        plan.continuity_enabled = True
        plan.continuity_overlap_frames = 22
        for segment in plan.segments:
            segment.start_frame = segment.index * 39
            segment.end_frame = (segment.index + 1) * 39
            segment.continuity_from_prev = segment.index > 0
        return plan

    def execute(self, plan, values, *, forbid_neighbour_reads=False):
        first, second, tails, ends, refined = [], [], [], [], []
        core = fixtures.core

        def condition(**kwargs):
            latent = torch.zeros(1, 2, kwargs["length"], 2, 2)
            return [], [], {"samples": latent}, "selective-rebuild"

        def sample(**kwargs):
            seed = kwargs["seed"]
            first.append(seed)
            latent = kwargs["latent"]
            value = values[seed]
            return {**latent, "samples": torch.full_like(latent["samples"], value), "audio_fixture_value": value}

        def refine(_plan, segment, **kwargs):
            second.append((segment.timeline_index + 1, kwargs["seed"]))
            refined.append(kwargs.get("right_frame"))
            samples = kwargs["samples"]
            latent = samples["samples"]
            if isinstance(latent, tuple):
                latent = tuple(item * 0.85 for item in latent)
            else:
                latent = latent * 0.85
            return {**samples, "samples": latent}, "refined"

        def decode(samples, *_args, decode_audio=True):
            latent = samples["samples"]
            if isinstance(latent, tuple):
                latent = latent[0]
            length = latent.shape[2] if latent.ndim == 5 else latent.shape[1]
            value = latent.flatten()[0].item()
            frames = torch.full((length, 96, 96, 3), value)
            audio = {"sample_rate": 48_000,
                     "waveform": torch.full((1, 2, length * 2000), samples["audio_fixture_value"])}
            return frames, audio if decode_audio else None

        def pin(positive, _latent, **kwargs):
            tails.append(kwargs["context_frames"])
            return positive, 22, 0

        def end(positive, _latent, frame, _vae, **_kwargs):
            ends.append(frame)
            return positive

        boundary = core.junctions.load_boundary
        with mock.patch.object(core, "apply_motion_context", pin), \
             mock.patch.object(core.junctions, "apply_end_lock", end), \
             mock.patch.object(core, "select_continuity_pin_latent", return_value=None), \
             mock.patch.object(core, "describe_pin_window", return_value="selective-rebuild"), \
             mock.patch.object(core, "concat_continuous_chunks", side_effect=AssertionError("full IMAGE concat")), \
             mock.patch.object(core.junctions, "load_boundary", wraps=boundary) as reader:
            if forbid_neighbour_reads:
                reader.side_effect = AssertionError("strict refinement must use the frozen boundary")
            self.runner.execute(plan, run_cineStack_conditioning=condition, sample_single_stage=sample,
                                apply_segment_refine=refine, _decode_av_latent=decode)
            neighbours = {(call.args[1].timeline_index + 1, call.args[3]) for call in reader.call_args_list}
        return first, second, tails, ends, refined, neighbours

    def timeline(self, plan, file_name):
        root = Path(plan.segment_mp4_run_dir)
        manifest = json.loads((root / "manifest.json").read_text())["full_export"]
        path = root / file_name
        frames = self.runner.pixels(path, size=96)
        pcm = subprocess.check_output([rolling.video._ffmpeg_bin(), "-v", "error", "-i", str(path),
                                       "-map", "0:a:0", "-ar", "48000", "-ac", "2", "-f", "f32le", "-"])
        return manifest, frames, torch.frombuffer(bytearray(pcm), dtype=torch.float32).reshape(-1, 2)

    def assert_complete_video(self, media, original, replacement, stage):
        manifest, frames, audio = media
        _, old_frames, old_audio = original
        self.assertEqual([row["segment"] for row in manifest["segments"]], [1, 2, 3, 4, 5])
        self.assertEqual([row["reused"] for row in manifest["segments"]], [True, True, False, True, True])
        self.assertEqual(manifest["frames"], len(frames))
        self.assertEqual(len(frames), len(old_frames))
        self.assertLess(abs(len(audio) - len(frames) * 2000), 2048)  # AAC container padding
        for index, row in enumerate(manifest["segments"]):
            clip = row[stage]
            start, size = clip["start_frame"], clip["frames"]
            # Ignore stream splice edges where AAC padding and frame colors can differ.
            image_slice = slice(start + 4, start + size - 4)
            audio_slice = slice((start + 4) * 2000, (start + size - 4) * 2000)
            if index == 2:
                self.assertAlmostEqual(frames[image_slice].mean().item(), replacement, delta=0.04)
                self.assertAlmostEqual(audio[audio_slice].mean().item(), 0.8, delta=0.05)
            else:
                self.assertLess((frames[image_slice] - old_frames[image_slice]).abs().max().item(), 0.04)
                self.assertAlmostEqual(audio[audio_slice].mean().item(), old_audio[audio_slice].mean().item(), delta=0.05,
                                       msg=f"audio from shot {index + 1}")

    def test_only_shot_three_is_rebuilt_then_refined_and_both_full_videos_export(self):
        seeds = (100, 200, 300, 400, 500)
        values = {100: 0.1, 200: 0.2, 300: 0.3, 400: 0.4, 500: 0.5, 909: 0.8}
        baseline_first = self.plan(seeds, "first_pass")
        self.execute(baseline_first, values)
        baseline_final = self.plan(seeds, "refine_only")
        self.execute(baseline_final, values)
        old_first = self.timeline(baseline_first, "timeline_first_pass.mp4")
        old_final = self.timeline(baseline_final, "timeline_final.mp4")
        cache = fixtures.cache._cache_dir("fixture")
        neighbour_cache = {path: path.read_bytes() for index in (0, 1, 3, 4)
                           for path in cache.glob(f"seg_{index:04d}.*")}
        self.assertTrue(neighbour_cache)

        replacement_seeds = (100, 200, 909, 400, 500)
        rebuild = self.plan(replacement_seeds, "first_pass", {2})
        first, second, tails, ends, _, neighbours = self.execute(rebuild, values)
        self.assertEqual((first, second), ([909], []))
        self.assertEqual(neighbours, {(2, "tail"), (4, "head")})
        self.assertEqual([len(tail) for tail in tails], [22])
        self.assertEqual([len(end) for end in ends], [1])
        self.assert_complete_video(self.timeline(rebuild, "timeline_first_pass.mp4"), old_first, 0.8, "first")

        refining = self.plan(replacement_seeds, "refine_only", {2})
        first, second, tails, right_ends, refined, neighbours = self.execute(
            refining, values, forbid_neighbour_reads=True)
        self.assertEqual((first, second), ([], [(3, 909)]))
        self.assertEqual((tails, right_ends, neighbours), ([], [], set()))
        self.assertTrue(torch.equal(refined[0], ends[0]))
        self.assert_complete_video(self.timeline(refining, "timeline_first_pass.mp4"), old_first, 0.8, "first")
        self.assert_complete_video(self.timeline(refining, "timeline_final.mp4"), old_final, 0.68, "final")
        for path, before in neighbour_cache.items():
            self.assertEqual(path.read_bytes(), before, path.name)
