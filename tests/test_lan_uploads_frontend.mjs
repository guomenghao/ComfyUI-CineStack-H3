/** Exercise the real versioned upload modules in both browser security contexts. */
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';

const { chromium } = createRequire(import.meta.url)('playwright');
const root = fileURLToPath(new URL('../', import.meta.url));
const assets = JSON.parse(execFileSync(process.env.PYTHON || 'python3', ['-c', `
import importlib, json, sys, types
from pathlib import Path
pkg = types.ModuleType("upload_browser")
pkg.__path__ = [str(Path.cwd())]
sys.modules[pkg.__name__] = pkg
assets = importlib.import_module("upload_browser.frontend_assets").get_frontend_assets()
print(json.dumps({"token": assets.token, "files": {key: val.decode() for key, val in assets.files.items()}}))
`], { cwd: root, maxBuffer: 8 * 1024 * 1024 }));
const base = `/extensions/ComfyUI-CineStack-H3/${assets.token}/`;
const testExports = {
    'minimax_image_batch.js': 'uploadMedia',
    'minimax_timeline.js': 'uploadToInputSmart',
};

const browser = await chromium.launch({
    headless: true,
    ...(process.env.CHROME_BIN ? { executablePath: process.env.CHROME_BIN } : {}),
});
try {
    for (const [origin, secure] of [['http://192.0.2.1:8188', false], ['https://director.test', true]]) {
        const page = await browser.newPage();
        await page.route(`${origin}/**`, async (route) => {
            const pathname = new URL(route.request().url()).pathname;
            if (pathname === '/') return route.fulfill({ contentType: 'text/html', body: '<!doctype html>' });
            let source;
            if (pathname === '/scripts/app.js') source = 'export const app={registerExtension(){}};';
            if (pathname === '/scripts/api.js') source = 'export const api=new EventTarget();';
            if (pathname.startsWith(base)) {
                const name = pathname.slice(base.length);
                source = assets.files[name];
                if (source && testExports[name]) source += `\nexport {${testExports[name]}};`;
            }
            if (source === undefined) return route.fulfill({ status: 404 });
            return route.fulfill({ contentType: 'text/javascript', body: source });
        });
        await page.goto(origin);
        const result = await page.evaluate(async (base) => {
            const uploads = {};
            const directAttempts = [];
            const videoProgress = [];
            const videoProgressAtDecode = [];
            const nativeAvailable = typeof crypto.randomUUID === 'function';
            let nativeCalls = 0;
            if (nativeAvailable) {
                const randomUUID = crypto.randomUUID.bind(crypto);
                crypto.randomUUID = () => { nativeCalls++; return randomUUID(); };
            }
            const { api } = await import('/scripts/api.js');
            api.fetchApi = async (url, { body, method }) => {
                if (url === '/upload/image') {
                    directAttempts.push(body.get('image').name);
                    return new Response('File too large', { status: 413 });
                }
                if (url === '/cinestack/h3/import_pack') {
                    const { filename } = JSON.parse(body);
                    return Response.json({ timeline: { imported: filename } });
                }
                const filename = body.get('filename');
                const chunk = body.get('chunk');
                const part = {
                    url, method, id: body.get('upload_id'), bytes: chunk.size, partName: chunk.name,
                    index: Number(body.get('chunk_index')), total: Number(body.get('total_chunks')),
                };
                (uploads[filename] ??= []).push(part);
                const last = part.index + 1 === part.total;
                if (url === '/cinestack/h3/prepare_reference_audio_chunk') {
                    return Response.json(last ? { relPath: 'reference/prepared.wav' } : {});
                }
                if (url === '/cinestack/h3/upload_chunk') {
                    const locator = filename === 'timeline.mp4'
                        ? { name: 'timeline_2.mp4', subfolder: 'loaded', type: 'input' }
                        : { name: filename };
                    const response = Response.json(last ? locator : {});
                    if (filename === 'timeline.mp4') {
                        const json = response.json.bind(response);
                        response.json = () => {
                            videoProgressAtDecode.push(videoProgress.length);
                            return json();
                        };
                    }
                    return response;
                }
                throw new Error(`Unexpected route ${url}`);
            };
            const [{ importDirectorPack }, { uploadToInputSmart }, { uploadMedia }, { prepareLocalReferenceAudio }] =
                await Promise.all([
                    import(base + 'minimax_pack.js'), import(base + 'minimax_timeline.js'),
                    import(base + 'minimax_image_batch.js'), import(base + 'minimax_ref_audio.js'),
                ]);
            const block = new Blob([new Uint8Array(8 * 1024 * 1024)]);
            const pack = new File(Array(12).fill(block), 'story.mmxpack.zip', { type: 'application/zip' });
            const inputClick = HTMLInputElement.prototype.click;
            HTMLInputElement.prototype.click = function () {
                const selection = new DataTransfer();
                selection.items.add(pack);
                this.files = selection.files;
                this.dispatchEvent(new Event('change'));
            };
            let imported;
            try {
                await importDirectorPack({ applyImportedTimeline(timeline) { imported = timeline.imported; } });
            } finally {
                HTMLInputElement.prototype.click = inputClick;
            }
            const videoFile = new File([block, 'tail'], 'timeline.mp4', { type: 'video/mp4' });
            const [video, image, audio] = await Promise.all([
                uploadToInputSmart(videoFile, (...args) => videoProgress.push(args)),
                uploadMedia(new File([block, 'tail'], 'picture.png', { type: 'image/png' })),
                prepareLocalReferenceAudio(new File([block, 'tail'], 'reference.mp4', { type: 'video/mp4' })),
            ]);

            async function rejected(promise) {
                try { await promise; } catch (error) { return error.message; }
                throw new Error('Expected the transfer to reject');
            }
            const { setLocale } = await import(base + 'minimax_i18n.js');
            setLocale('en');
            async function failChunk(fixture) {
                let attempts = 0;
                let notifications = 0;
                api.fetchApi = async (url) => {
                    if (url === '/upload/image') return new Response('File too large', { status: 413 });
                    attempts++;
                    return fixture();
                };
                const message = await rejected(uploadToInputSmart(videoFile, () => notifications++));
                return { attempts, notifications, message };
            }
            const explicitFailure = await failChunk(() => new Response('Chunk rejected', { status: 422 }));
            const emptyFailure = await failChunk(() => new Response('', { status: 502 }));
            const incomplete = await failChunk(() => Response.json({ status: 'ok' }));
            const directPolicyCalls = [];
            api.fetchApi = async (url) => {
                directPolicyCalls.push(url);
                if (url === '/upload/image') return new Response('Request size policy', { status: 400 });
                return Response.json({ name: 'picture.png' });
            };
            const videoDirectPolicy = await rejected(uploadToInputSmart(videoFile));
            const imageDirectPolicy = await uploadMedia(new File([block], 'picture.png', { type: 'image/png' }));
            return {
                secure: isSecureContext, nativeAvailable, nativeCalls, directAttempts, uploads,
                paths: [imported, video.name, image.name, audio.relPath],
                video, videoProgress, videoProgressAtDecode, explicitFailure, emptyFailure, incomplete,
                directPolicyCalls, videoDirectPolicy, imageDirectPolicy,
            };
        }, base);
        assert.equal(result.secure, secure, origin);
        assert.equal(result.nativeAvailable, secure, origin);
        assert.equal(result.nativeCalls, secure ? 8 : 0, origin);
        assert.deepEqual(result.directAttempts.sort(), ['picture.png', 'timeline.mp4']);
        const packName = 'story.mmxpack.zip.bin.zip';  // Existing chunk filename normalization.
        assert.deepEqual(result.paths, [packName, 'timeline_2.mp4', 'picture.png', 'reference/prepared.wav']);
        assert.deepEqual(result.video, { name: 'timeline_2.mp4', subfolder: 'loaded', type: 'input' });
        assert.deepEqual(result.videoProgress, [[.5, 1, 2], [1, 2, 2]]);
        assert.deepEqual(result.videoProgressAtDecode, [1, 2]);
        assert.deepEqual(result.explicitFailure, { attempts: 1, notifications: 0, message: 'Chunk rejected' });
        assert.deepEqual(result.emptyFailure, { attempts: 1, notifications: 0, message: 'Chunk upload failed (502)' });
        assert.deepEqual(result.incomplete, { attempts: 2, notifications: 2, message: 'Chunk upload incomplete' });
        assert.equal(result.videoDirectPolicy, 'Request size policy');
        assert.deepEqual(result.imageDirectPolicy, { name: 'picture.png' });
        assert.deepEqual(result.directPolicyCalls, ['/upload/image', '/upload/image', '/cinestack/h3/upload_chunk']);
        const ids = new Set();
        for (const [name, route, chunks] of [
            [packName, '/cinestack/h3/upload_chunk', 12],
            ['timeline.mp4', '/cinestack/h3/upload_chunk', 2],
            ['picture.png', '/cinestack/h3/upload_chunk', 2],
            ['reference.mp4', '/cinestack/h3/prepare_reference_audio_chunk', 2],
        ]) {
            const parts = result.uploads[name];
            assert.equal(parts.length, chunks, name);
            const id = parts[0].id;
            assert.match(id, /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/);
            parts.forEach((part, index) => {
                const bytes = index === chunks - 1 && chunks === 2 ? 4 : 8 * 1024 * 1024;
                assert.deepEqual(part, { url: route, method: 'POST', id, bytes, partName: `${name}.part`, index, total: chunks });
            });
            ids.add(id);
        }
        assert.equal(ids.size, 4, origin);
        await page.close();
        console.log(`Passed four chunked media upload routes, progress and failure handling on ${origin}`);
    }
} finally {
    await browser.close();
}
