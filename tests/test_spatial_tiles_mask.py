"""CPU regression for the H3 model-side mask in spatial tiled sampling."""
from math import prod
import sys
from types import ModuleType, SimpleNamespace as NS
import unittest
from unittest import mock

import torch
import torch.nn.functional as F

from director import spatial_tiled_sampling as tiles


def pack_latents(streams):
    shapes = [stream.shape for stream in streams]
    packed = torch.cat([stream.reshape(stream.shape[0], 1, -1) for stream in streams], dim=-1)
    return packed, shapes


def unpack_latents(packed, shapes):
    streams = packed.split([prod(shape[1:]) for shape in shapes], dim=-1)
    return [stream.reshape(shape) for stream, shape in zip(streams, shapes)]


class MaskedH3:
    """Model the video and audio multiplications used by MiniMaxH3Model."""

    def __init__(self, video, audio, video_mask, audio_mask):
        self.latent_image, self.shapes = pack_latents([video, audio])
        self.noise = self.latent_image.clone()
        self.shape_cond = NS(cond=self.shapes)
        self.mask_cond = NS(cond=video_mask)
        self.audio_cond = NS(cond=audio_mask)
        self.model_conds = {
            "latent_shapes": self.shape_cond,
            "audio_denoise_mask": self.audio_cond,
        }
        if video_mask is not None:
            self.model_conds["denoise_mask"] = self.mask_cond
        # Condition entries can share wrappers, as positive and guide groups here do.
        entry = {"model_conds": self.model_conds}
        self.inner_model = NS(inner_model=NS(latent_shapes=self.shapes),
                              conds={"positive": [entry], "guide": [entry]})
        self.calls = []

    def __call__(self, x, sigma, denoise_mask):
        shapes = self.inner_model.inner_model.latent_shapes
        assert shapes is self.shape_cond.cond
        video, audio = unpack_latents(x, shapes)
        video_mask = self.mask_cond.cond
        audio_mask = self.audio_cond.cond
        self.calls.append((video.shape, video_mask, audio_mask, denoise_mask))
        if video_mask is not None:
            video = video * video_mask
        return pack_latents([video, audio * audio_mask])[0]


class SpatialTileMaskTests(unittest.TestCase):
    def setUp(self):
        comfy = ModuleType("comfy")
        comfy.utils = ModuleType("comfy.utils")
        comfy.utils.pack_latents = pack_latents
        comfy.utils.unpack_latents = unpack_latents
        modules = mock.patch.dict(sys.modules, {"comfy": comfy, "comfy.utils": comfy.utils})
        modules.start()
        self.addCleanup(modules.stop)

    def run_model(self, model, packed_mask=None, n_tiles=2):
        latent, noise = model.latent_image, model.noise
        video_mask, audio_mask = model.mask_cond.cond, model.audio_cond.cond
        output = tiles._tiled_model_call(
            model, latent, torch.ones(1), denoise_mask=packed_mask,
            n_tiles=n_tiles, overlap_pixels=16,
        )
        self.assertIs(model.inner_model.inner_model.latent_shapes, model.shapes)
        self.assertIs(model.shape_cond.cond, model.shapes)
        self.assertIs(model.mask_cond.cond, video_mask)
        self.assertIs(model.audio_cond.cond, audio_mask)
        self.assertIs(model.latent_image, latent)
        self.assertIs(model.noise, noise)
        return unpack_latents(output, model.shapes)

    def test_horizontal_and_vertical_odd_tiles_match_full_frame_video_mask(self):
        for height, width in ((47, 86), (86, 47)):
            with self.subTest(height=height, width=width):
                video = torch.ones((1, 2, 3, height, width))
                mask = torch.linspace(0, 1, height * width).reshape(1, 1, 1, height, width).repeat(1, 1, 3, 1, 1)
                audio = torch.ones((1, 2, 5, 3))
                audio_mask = torch.full_like(audio, 0.25)
                model = MaskedH3(video, audio, mask, audio_mask)
                packed_mask, _ = pack_latents([mask.expand_as(video), audio_mask])

                got_video, got_audio = self.run_model(model, packed_mask)

                self.assertTrue(torch.allclose(got_video, video * mask))
                self.assertTrue(torch.equal(got_audio, audio * audio_mask))
                self.assertEqual(len(model.calls), 2)
                for call, (start, end) in zip(model.calls, ((0, 45), (42, 86))):
                    video_shape, tile_mask, model_audio_mask, tile_packed = call
                    expected = mask[..., start:end] if width > height else mask[..., start:end, :]
                    pad_h, pad_w = ((-n) % 2 for n in expected.shape[-2:])
                    expected = F.pad(expected, (0, pad_w, 0, pad_h, 0, 0), mode="replicate")
                    self.assertEqual(tile_mask.shape[-2:], video_shape[-2:])
                    self.assertTrue(torch.equal(tile_mask, expected))
                    self.assertIs(model_audio_mask, audio_mask)
                    packed_video, packed_audio = unpack_latents(tile_packed, [video_shape, audio_mask.shape])
                    self.assertTrue(torch.equal(packed_video, tile_mask.expand_as(packed_video)))
                    self.assertTrue(torch.equal(packed_audio, audio_mask))

    def test_no_model_mask_and_tiling_disabled_still_work(self):
        video = torch.ones((1, 2, 3, 48, 86))
        audio = torch.ones((1, 2, 5, 3))
        for mask, n_tiles in ((None, 2), (torch.zeros_like(video[:, :1]), 1)):
            with self.subTest(n_tiles=n_tiles):
                model = MaskedH3(video, audio, mask, torch.ones_like(audio))
                got_video, got_audio = self.run_model(model, n_tiles=n_tiles)
                self.assertTrue(torch.equal(got_video, video if mask is None else video * mask))
                self.assertTrue(torch.equal(got_audio, audio))
                self.assertEqual(len(model.calls), n_tiles)

    def test_failed_layout_restores_parts_before_full_frame_forward(self):
        video = torch.ones((1, 2, 3, 47, 86))
        audio = torch.ones((1, 2, 5, 3))
        mask = torch.full_like(video[:, :1], 0.5)
        model = MaskedH3(video, audio, mask, torch.ones_like(audio))
        old_payload = {"layout": object()}
        model.model_conds["minimax_payload"] = NS(cond=old_payload)
        with mock.patch.object(tiles, "_rebuild_layout", side_effect=ValueError("bad layout")):
            with self.assertLogs(tiles.log, level="WARNING"):
                got_video, _ = self.run_model(model)
        self.assertIs(model.model_conds["minimax_payload"].cond, old_payload)
        self.assertEqual(len(model.calls), 1)
        self.assertIs(model.calls[0][1], mask)
        self.assertTrue(torch.equal(got_video, video * mask))


if __name__ == "__main__":
    unittest.main()
