"""Exercise the registered upload handlers with aiohttp's multipart parser."""
import asyncio
import importlib
import json
import shutil
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from aiohttp import FormData, StreamReader, web
from aiohttp.test_utils import make_mocked_request

import test_segment_seed_refine_only as fixture

MEDIA = "/cinestack/h3/upload_chunk"
REFERENCE_AUDIO = "/cinestack/h3/prepare_reference_audio_chunk"


class ChunkUploadRouteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.input_dir = root / "input"
        self.input_dir.mkdir()
        self.media_chunks = root / "media"
        self.audio_chunks = root / "audio"
        host = SimpleNamespace(get_temp_directory=lambda: str(root),
                               get_input_directory=lambda: str(self.input_dir))
        server = SimpleNamespace(instance=SimpleNamespace(routes=web.RouteTableDef()))
        with mock.patch.dict(sys.modules, {"folder_paths": host, "server": SimpleNamespace(PromptServer=server)}):
            routes = importlib.import_module(fixture.PKG + ".director.http_routes")
        patcher = mock.patch.multiple(
            routes, folder_paths=host, PromptServer=server, CHUNK_ROOT=str(self.media_chunks),
            REF_AUDIO_CHUNK_ROOT=str(self.audio_chunks), _ROUTES_REGISTERED=False,
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.assertTrue(routes.register_routes())
        self.handlers = {route.path: route.handler for route in server.instance.routes if route.method == "POST"}

    async def post(self, route, session, name, index, total, chunk):
        form = FormData()
        form.add_field("upload_id", session)
        form.add_field("filename", name)
        form.add_field("chunk_index", str(index))
        form.add_field("total_chunks", str(total))
        form.add_field("chunk", chunk, filename="chunk.part", content_type="application/octet-stream")
        payload = form()
        content = bytearray()

        async def write(block):
            content.extend(block)

        await payload.write(SimpleNamespace(write=write))
        loop = asyncio.get_running_loop()
        reader = StreamReader(mock.Mock(_reading_paused=False), limit=2**16, loop=loop)
        reader.feed_data(bytes(content))
        reader.feed_eof()
        request = make_mocked_request("POST", route, headers=payload.headers, payload=reader, loop=loop)
        try:
            return await self.handlers[route](request)
        finally:
            request._finish()  # A real server closes multipart FileFields here.

    async def test_media_parts_publish_in_order_and_keep_existing_name(self):
        existing = self.input_dir / "镜头.mp4"
        existing.write_bytes(b"old media")
        response = await self.post(MEDIA, "media001", existing.name, 0, 2, b"first")
        self.assertEqual(response.status, 200)
        self.assertEqual(json.loads(response.text), {"status": "ok", "chunk_index": 0})
        self.assertEqual(list(self.input_dir.iterdir()), [existing])
        response = await self.post(MEDIA, "media001", existing.name, 1, 2, b"last")
        self.assertEqual(response.status, 200)
        self.assertEqual(json.loads(response.text), {"name": "镜头_1.mp4", "subfolder": "", "type": "input"})
        self.assertEqual(existing.read_bytes(), b"old media")
        self.assertEqual((self.input_dir / "镜头_1.mp4").read_bytes(), b"firstlast")
        self.assertFalse((self.media_chunks / "media001").exists())

    async def test_missing_media_part_leaves_no_published_file_and_can_retry(self):
        response = await self.post(MEDIA, "media002", "directors.zip", 1, 2, b"last")
        self.assertEqual((response.status, response.text), (400, "Missing chunk 0."))
        self.assertEqual(list(self.input_dir.iterdir()), [])
        self.assertFalse((self.media_chunks / "media002").exists())
        response = await self.post(MEDIA, "media002", "directors.zip", 0, 2, b"first")
        self.assertEqual(response.status, 200)
        response = await self.post(MEDIA, "media002", "directors.zip", 1, 2, b"last")
        self.assertEqual(response.status, 200)
        self.assertEqual((self.input_dir / "directors.zip").read_bytes(), b"firstlast")

    async def test_media_copy_failure_leaves_input_and_staging_clean(self):
        response = await self.post(MEDIA, "media003", "clip.mp4", 0, 2, b"first")
        self.assertEqual(response.status, 200)
        copy = shutil.copyfileobj

        def fail_on_final_part(source, output, *args, **kwargs):
            name = getattr(source, "name", "")
            if isinstance(name, str) and Path(name).name == "000001.part":
                output.write(b"incomplete")
                raise OSError("injected storage failure")
            return copy(source, output, *args, **kwargs)

        with mock.patch.object(shutil, "copyfileobj", side_effect=fail_on_final_part):
            with self.assertRaisesRegex(OSError, "injected storage failure"):
                await self.post(MEDIA, "media003", "clip.mp4", 1, 2, b"last")
        self.assertEqual(list(self.input_dir.iterdir()), [])
        self.assertFalse((self.media_chunks / "media003").exists())

    async def test_media_suffix_does_not_overwrite_after_999_collisions(self):
        existing = self.input_dir / "clip.mp4"
        existing.write_bytes(b"original")
        for index in range(1, 1000):
            (self.input_dir / f"clip_{index}.mp4").touch()
        response = await self.post(MEDIA, "media004", "clip.mp4", 0, 1, b"new")
        self.assertEqual(response.status, 200)
        name = json.loads(response.text)["name"]
        self.assertEqual(name, "clip_1000.mp4")
        self.assertEqual(existing.read_bytes(), b"original")
        self.assertEqual((self.input_dir / name).read_bytes(), b"new")

    async def test_missing_reference_audio_part_cleans_staging(self):
        response = await self.post(REFERENCE_AUDIO, "audio001", "voice.wav", 1, 2, b"last")
        self.assertEqual((response.status, response.text), (400, "Missing chunk 0."))
        self.assertEqual(list(self.input_dir.iterdir()), [])
        self.assertFalse((self.audio_chunks / "audio001").exists())

    async def test_reference_audio_preserves_relative_path_and_identical_reuse(self):
        for session, reused in (("audio002", False), ("audio003", True)):
            response = await self.post(REFERENCE_AUDIO, session, "voice.wav", 0, 2, b"first")
            self.assertEqual(json.loads(response.text), {"status": "ok", "chunk_index": 0})
            response = await self.post(REFERENCE_AUDIO, session, "voice.wav", 1, 2, b"last")
            self.assertEqual(response.status, 200)
            self.assertEqual(json.loads(response.text), {
                "name": "voice.wav", "fileName": "voice.wav", "relPath": "voice.wav",
                "subfolder": "", "type": "input", "reused": reused, "sourceKind": "audio",
            })
            self.assertFalse((self.audio_chunks / session).exists())
        self.assertEqual([path.name for path in self.input_dir.iterdir()], ["voice.wav"])
        self.assertEqual((self.input_dir / "voice.wav").read_bytes(), b"firstlast")


if __name__ == "__main__":
    unittest.main()
