"""Check the boundary between Director media references and configured ComfyUI roots."""

from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

import test_segment_seed_refine_only as fixture
from PIL import Image

pack = fixture.pack_module
plan = fixture.plan_module
resolve_video_path = sys.modules[fixture.PKG + ".lib.video_io"].resolve_video_path


class ManagedMediaPathTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        fp = sys.modules["folder_paths"]
        for kind in ("input", "output", "temp"):
            directory = self.root / kind
            directory.mkdir()
            patch = mock.patch.object(fp, f"get_{kind}_directory", return_value=str(directory), create=True)
            patch.start()
            self.addCleanup(patch.stop)

    @staticmethod
    def touch(path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        return path

    def test_pack_prefers_requested_root_and_preserves_legacy_relative_subfolders(self):
        self.touch(self.root / "input" / "assets" / "shot.mp4")
        output = self.touch(self.root / "output" / "assets" / "shot.mp4")
        self.assertEqual(pack.resolve_media_path("shot.mp4", subfolder="assets", type_name="output"), output.resolve())
        self.assertEqual(pack.resolve_media_path("assets/shot.mp4", type_name="output"), output.resolve())
        self.assertEqual(pack.resolve_media_path("assets\\shot.mp4", type_name="output"), output.resolve())

    def test_pack_access_is_limited_to_supported_files_and_media_roots(self):
        outside = self.touch(self.root / "elsewhere" / "shot.mp4")
        self.touch(self.root / "input" / "shot.mp4")
        self.touch(self.root / "input" / "notes.txt")
        self.assertIsNone(pack.resolve_media_path(str(outside)))
        self.assertIsNone(pack.resolve_media_path("notes.txt"))
        archive = self.touch(self.root / "input" / "packs" / "directors.zip")
        self.assertIsNone(pack.resolve_media_path("packs/directors.zip"))
        self.assertEqual(pack._resolve_uploaded_zip("directors.zip", "packs"), archive.resolve())

    def test_video_keeps_existing_input_relative_and_absolute_references(self):
        inside = self.touch(self.root / "input" / "assets" / "shot.mp4")
        outside = self.touch(self.root / "elsewhere" / "shot.mp4")
        self.assertEqual(resolve_video_path({"fileName": "shot.mp4", "subfolder": "assets"}), str(inside.resolve()))
        self.assertEqual(resolve_video_path({"videoFile": str(inside)}), str(inside.resolve()))
        with self.assertRaises(ValueError):
            resolve_video_path({"videoFile": str(outside)})

    def test_image_and_audio_paths_stop_at_the_input_boundary(self):
        outside = self.root / "outside.png"
        Image.new("RGB", (2, 2)).save(outside)
        with mock.patch.object(plan.Image, "open", wraps=plan.Image.open) as open_image:
            self.assertIsNone(plan.load_reference_tensor({"imageFile": str(outside)}))
            open_image.assert_not_called()
        inside = self.touch(self.root / "input" / "audio" / "line.wav")
        self.assertEqual(plan._reference_audio_file({"audioFile": "line.wav", "subfolder": "audio"}),
                         ("line.wav", str(inside.resolve())))
        self.assertEqual(plan._reference_audio_file({"audioFile": str(outside)})[1], "")

    def test_symlink_can_target_a_managed_asset_but_not_leave_its_root(self):
        inside = self.touch(self.root / "input" / "assets" / "in.mp4")
        outside = self.touch(self.root / "elsewhere" / "out.mp4")
        good = self.root / "input" / "linked_in.mp4"
        bad = self.root / "input" / "linked_out.mp4"
        try:
            good.symlink_to(inside)
            bad.symlink_to(outside)
        except (NotImplementedError, OSError):
            self.skipTest("host cannot create file symlinks")
        self.assertEqual(pack.resolve_media_path(good.name), inside.resolve())
        self.assertIsNone(pack.resolve_media_path(bad.name))
        with self.assertRaises(ValueError):
            resolve_video_path({"fileName": bad.name})
