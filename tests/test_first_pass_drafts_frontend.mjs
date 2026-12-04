/** Real draft panel and queue builder; fake Comfy host and local server records. */
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';

const { chromium } = createRequire(import.meta.url)('playwright');
const browser = await chromium.launch({
    headless: true,
    ...(process.env.CHROME_BIN ? { executablePath: process.env.CHROME_BIN } : {}),
});
try {
    const page = await browser.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.route('http://192.0.2.1:8188/**', async route => {
        const pathname = new URL(route.request().url()).pathname;
        if (pathname === '/') return route.fulfill({ contentType: 'text/html', body: '<!doctype html><main class="cstk-overview"><div class="cs-list"></div></main>' });
        if (pathname === '/scripts/app.js') return route.fulfill({
            contentType: 'text/javascript', body: 'export const app={graph:{_nodes:[],links:{}},registerExtension(){}};',
        });
        if (pathname === '/scripts/api.js') return route.fulfill({
            contentType: 'text/javascript', body: 'export const api=new EventTarget();',
        });
        if (/^\/web\/js\/[a-z0-9_]+\.js$/.test(pathname)) {
            const file = fileURLToPath(new URL('..' + pathname, import.meta.url));
            return route.fulfill({ contentType: 'text/javascript', body: await fs.readFile(file, 'utf8') });
        }
        if (pathname === '/view') return route.fulfill({ contentType: 'video/mp4', body: '' });
        return route.fulfill({ status: 404 });
    });
    await page.goto('http://192.0.2.1:8188');
    const fixture = await page.evaluate(async () => {
        const { app } = await import('/scripts/app.js');
        const { api } = await import('/scripts/api.js');
        const { FirstPassDrafts } = await import('/web/js/cinestack_first_pass_drafts.js');
        const { installDirectorQueueGuard } = await import('/web/js/cinestack_director_preflight.js');
        const { setLocale } = await import('/web/js/minimax_i18n.js');
        setLocale('zh');
        const name = { name: 'cache_name', value: '' };
        const node = { graph: app.graph, id: 56, widgets: [name], inputs: [{ name: 'refine', link: 10 }] };
        const refine = {
            graph: app.graph, id: 39, type: 'CineStackH3DirectorRefine', mode: 0,
            inputs: [{ name: 'sigmas', link: 11 }], widgets: [{ name: 'mode', value: 'refine' }],
        };
        app.graph._nodes = [node, refine];
        app.graph.links = { 10: { origin_id: 39 } };
        const timeline = {
            executionMode: 'legacy',
            output: { rollingGeneration: false, exportMode: 'segments', rollingBaseManifest: '/old/manifest.json' },
            runSelectEnabled: true, runSelection: [0],
            run_select_enabled: true, run_selection: [0],
            segments: [{ prompt: 'Base', first_pass_seed: '1' }, { prompt: 'Second shot', first_pass_seed: '2' }],
        };
        const source = {
            workflow: { nodes: [{ id: 56, widgets_values: ['unchanged'] }] },
            output: {
                '1': { class_type: 'UNETLoader', inputs: { unet_name: 'current' } },
                '11': { class_type: 'BasicScheduler', inputs: { model: ['1', 0] } },
                '39': { class_type: 'CineStackH3DirectorRefine', inputs: { sigmas: ['11', 0], cfg: 6 } },
                '56': { class_type: 'CineStackH3Director', inputs: {
                    cache_name: 'Team film', seed: '18446744073709551615', cfg: 1,
                    model: ['1', 0], refine: ['39', 0], timeline_data: JSON.stringify(timeline),
                } },
                '78': { class_type: 'OtherSource', inputs: {} },
                '90': { class_type: 'SaveVideo', inputs: { video: ['56', 8] } },
                '91': { class_type: 'SaveVideo', inputs: { video: ['56', 9] } },
                '92': { class_type: 'SaveVideo', inputs: { video: ['78', 0] } },
                '93': { class_type: 'VideoPostFilter', inputs: { video: ['56', 9] } },
                '94': { class_type: 'SaveVideo', inputs: { video: ['93', 0] } },
            },
        };
        app.graphToPrompt = async () => source;
        const canvasJobs = [];
        app.queuePrompt = async (...args) => { canvasJobs.push(args); return true; };
        installDirectorQueueGuard(app, { directorForNode: () => null, flushDirectors() {}, clearRunStatus() {} });
        const drafts = new Map();
        const calls = [];
        const requests = [];
        api.fetchApi = async url => {
            requests.push(url);
            const parsed = new URL(url, location.origin);
            if (parsed.searchParams.get('cache_name') !== 'Team film') return Response.json({ drafts: [] });
            const id = parsed.pathname.split('/').at(-1);
            return Response.json(id === 'first_pass_drafts' ? { drafts: [...drafts.values()] } : { draft: drafts.get(id) });
        };
        api.queuePrompt = async (number, payload, options) => {
            calls.push({ number, payload, options });
            const current = payload.output['56'].inputs;
            const timeline = JSON.parse(current.timeline_data);
            const request = timeline.firstPassDraft;
            if (request.action === 'capture') {
                drafts.set(request.id, {
                    id: request.id, title: request.title, status: 'ready', created_at: '2026-12-01T00:00:00Z',
                    segment_count: timeline.segments.length,
                    preview: { filename: 'first_pass.mp4', subfolder: `测试片/${request.title}`, type: 'output' },
                    snapshot: { timeline_data: current.timeline_data, inputs: { seed: current.seed, cfg: current.cfg } },
                });
            }
            return { prompt_id: `host-job-${calls.length}` };
        };
        const editor = { node, updateDomWidgetHeight() {}, flushTimelineSync() {} };
        const ui = new FirstPassDrafts(editor, document.querySelector('main'));
        globalThis.h3 = { app, api, ui, calls, requests, name, source, timeline, drafts, editor, canvasJobs };
        return { secure: isSecureContext, nativeUUID: typeof crypto.randomUUID };
    });
    assert.deepEqual(fixture, { secure: false, nativeUUID: 'undefined' });
    await page.locator('summary').click();
    const capture = page.locator('[data-draft="capture"]');
    const prepare = page.locator('[data-draft="prepare"]');
    const submit = page.locator('[data-draft="run"]');
    assert.equal(await capture.isDisabled(), true, 'legacy workflow can stay unnamed without activating draft capture');
    await page.evaluate(() => { h3.name.value = 'Team film'; h3.ui.updateScope(); });
    const draftName = page.locator('[data-draft="name"]');
    for (const [title, index] of [['A', 1], ['B', 2], ['C', 3]]) {
        await page.evaluate(({ title, index }) => {
            h3.timeline.segments[0].prompt = `Prompt ${title}`;
            h3.timeline.segments[0].first_pass_seed = String(index);
            h3.source.output['56'].inputs.timeline_data = JSON.stringify(h3.timeline);
        }, { title, index });
        await draftName.fill(title);
        await capture.click();
        await page.getByRole('radio', { name: `选用 ${title}` }).waitFor();
    }
    const chosen = page.getByRole('radio', { name: '选用 B' });
    await chosen.check();
    await page.evaluate(async () => {
        const third = [...h3.drafts.values()].at(-1);
        third.status = 'running';
        await h3.ui.refresh();
        third.status = 'ready';
        await h3.ui.refresh();
    });
    assert.equal(await chosen.isChecked(), true, 'a later completion does not change the selected draft');
    const row = page.locator('.cs-draft-row').filter({ has: chosen });
    const preview = row.getByRole('button', { name: '预览' });
    const query = new URL(await row.getByRole('link', { name: '下载' }).getAttribute('href'), 'http://192.0.2.1:8188');
    assert.equal(query.pathname, '/view');
    assert.equal(query.searchParams.get('subfolder'), '测试片/B');
    assert.equal(await page.locator('video').getAttribute('src'), null, 'no video is loaded before selection');
    await preview.click();
    assert.equal(await page.locator('video').getAttribute('src'), query.pathname + query.search);
    await page.evaluate(() => {
        h3.savedTarget = h3.source.output['91'];
        delete h3.source.output['91'];
    });
    await prepare.click();
    await page.getByText('直接连接已启用的 SaveVideo').waitFor();
    assert.equal(await submit.isVisible(), false, 'final SaveVideo is checked before confirmation is shown');
    assert.equal(await page.evaluate(() => h3.calls.length), 3);
    await page.evaluate(() => { h3.source.output['91'] = h3.savedTarget; });
    await prepare.click();
    await submit.waitFor();
    assert.equal(await submit.textContent(), '仅二采「B」· 2 段');
    assert.equal(await page.locator('.cs-draft-confirm p').first().textContent(),
        '「B」· 2 段 · 全部导出＋滚动生成。使用此稿的一采缓存和当前 Refine 接线，最终视频交给 SaveVideo #91。');
    assert.equal(await page.getByText('顶部「运行」和工作台「运行当前画布」使用画布当前设置。').isVisible(), true);
    assert.equal(await page.evaluate(() => h3.calls.length), 3, 'preparation alone never submits a task');
    await page.evaluate(() => {
        h3.source.output['101'] = h3.source.output['91'];
        delete h3.source.output['91'];
    });
    await submit.click();
    await page.getByText('最终视频的保存节点已变化').waitFor();
    assert.equal(await submit.isVisible(), false);
    assert.equal(await page.evaluate(() => h3.calls.length), 3, 'a changed target requires a fresh confirmation');
    await prepare.click();
    await submit.waitFor();
    assert.match(await page.locator('.cs-draft-confirm p').first().textContent(), /SaveVideo #101/);
    await page.evaluate(() => {
        h3.source.output['39'].inputs.cfg = 9;
        h3.source.output['56'].inputs.cfg = 15;
        h3.source.output['56'].inputs.seed = 8;
        const queuePrompt = h3.api.queuePrompt;
        h3.api.queuePrompt = async (...args) => {
            await new Promise(resolve => { h3.releaseAdmission = resolve; });
            return queuePrompt(...args);
        };
        h3.restoreQueue = () => { h3.api.queuePrompt = queuePrompt; };
    });
    await submit.click();
    await page.waitForFunction(() => Boolean(h3.releaseAdmission));
    const competing = await page.evaluate(async () => {
        const canvas = await h3.app.queuePrompt(0, 1);
        await h3.ui.run();
        return { canvas, canvasCount: h3.canvasJobs.length, draftCount: h3.calls.length };
    });
    assert.deepEqual(competing, { canvas: false, canvasCount: 0, draftCount: 3 });
    await page.evaluate(() => { h3.releaseAdmission(); h3.restoreQueue(); });
    await page.getByText('已提交 B · 任务 host-job-4').waitFor();
    assert.equal(await page.evaluate(() => h3.app.queuePrompt(0, 1)), true, 'current canvas remains independently runnable');
    const output = await page.evaluate(() => {
        const first = h3.calls.slice(0, 3);
        const refine = h3.calls.at(-1);
        return { first, refine, source: h3.source, requests: h3.requests };
    });
    const captures = output.first.map(call => JSON.parse(call.payload.output['56'].inputs.timeline_data));
    assert.equal(new Set(captures.map(item => item.firstPassDraft.id)).size, 3);
    for (const [i, timeline] of captures.entries()) {
        const call = output.first[i];
        assert.equal(timeline.executionMode, 'first_pass');
        assert.equal(timeline.runSelectEnabled, false);
        assert.deepEqual(timeline.runSelection, []);
        assert.equal(timeline.run_select_enabled, undefined);
        assert.equal(timeline.run_selection, undefined);
        assert.deepEqual(timeline.output, { rollingGeneration: true, exportMode: 'all' });
        assert.match(timeline.firstPassDraft.id, /^[0-9a-f]{32}$/);
        assert.equal(timeline.segments[0].prompt, `Prompt ${'ABC'[i]}`);
        assert.deepEqual(call.options.partialExecutionTargets, ['90']);
        assert.deepEqual(Object.keys(call.payload.output), ['1', '11', '39', '56', '90']);
    }
    const actual = JSON.parse(output.refine.payload.output['56'].inputs.timeline_data);
    assert.equal(actual.executionMode, 'refine_only');
    assert.deepEqual(actual.firstPassDraft, { action: 'refine', id: captures[1].firstPassDraft.id, runId: actual.firstPassDraft.runId });
    assert.match(actual.firstPassDraft.runId, /^[0-9a-f]{32}$/);
    assert.equal(actual.segments[0].prompt, 'Prompt B', 'current C text is kept on canvas, the executed prompt is B');
    assert.equal(actual.segments[0].first_pass_seed, '2');
    assert.equal(output.refine.payload.output['56'].inputs.seed, '18446744073709551615');
    assert.equal(output.refine.payload.output['56'].inputs.cfg, 1);
    assert.equal(output.refine.payload.output['39'].inputs.cfg, 9, 'current second-pass settings are preserved');
    assert.deepEqual(output.refine.options.partialExecutionTargets, ['101']);
    assert.deepEqual(Object.keys(output.refine.payload.output), ['1', '11', '39', '56', '101']);
    assert.equal(JSON.parse(output.source.output['56'].inputs.timeline_data).segments[0].prompt, 'Prompt C');
    assert.equal(JSON.parse(output.source.output['56'].inputs.timeline_data).output.rollingBaseManifest, '/old/manifest.json');
    assert.equal(output.source.output['56'].inputs.seed, 8);
    assert.equal(output.source.output['56'].inputs.cfg, 15);
    assert.deepEqual(output.source.workflow, { nodes: [{ id: 56, widgets_values: ['unchanged'] }] });
    assert.equal(output.refine.payload.workflow, undefined, 'SaveVideo cannot embed a stale canvas as the candidate workflow');
    assert.ok(output.requests.every(url => url.includes('node_id=56&cache_name=Team+film')));
    assert.equal(await chosen.isChecked(), true);

    await page.evaluate(() => {
        h3.api.dispatchEvent(new CustomEvent('execution_success', { detail: { prompt_id: 'host-job-4' } }));
    });
    await prepare.click();
    await submit.waitFor();
    await page.evaluate(() => { h3.source.output['56'].inputs.cfg = ['1', 0]; });
    await submit.click();
    await page.getByText('cfg 的接线已变化').waitFor();
    assert.equal(await page.evaluate(() => h3.calls.length), 4, 'a newly wired value is not overwritten by a saved literal');

    await page.evaluate(() => {
        h3.source.output['56'].inputs.cfg = 15;
        h3.app.graphToPrompt = () => new Promise(resolve => { h3.releasePrompt = () => resolve(h3.source); });
    });
    await submit.click();
    await page.waitForFunction(() => Boolean(h3.releasePrompt));
    await page.getByRole('radio', { name: '选用 C' }).check();
    await page.evaluate(() => {
        h3.releasePrompt();
        h3.app.graphToPrompt = async () => h3.source;
    });
    await page.getByText('导演台、候选稿或二采接线已变化').waitFor();
    assert.equal(await page.evaluate(() => h3.calls.length), 4, 'changing drafts while building the actual prompt cancels submission');

    await page.evaluate(() => {
        h3.api.queuePrompt = async (...args) => {
            h3.calls.push(args);
            h3.api.dispatchEvent(new CustomEvent('execution_error', {
                detail: { prompt_id: 'failed-before-reply', exception_message: '缺少上游模型' },
            }));
            return { prompt_id: 'failed-before-reply' };
        };
    });
    await capture.click();
    await page.getByText('缺少上游模型').waitFor();
    assert.equal(await page.evaluate(() => h3.ui.pending.size), 0, 'terminal events arriving before the queue acknowledgment are reconciled');
    await page.evaluate(() => { delete h3.source.output['90']; });
    await capture.click();
    await page.getByText('直接连接已启用的 SaveVideo').waitFor();
    assert.equal(await page.evaluate(() => h3.calls.length), 5, 'missing first-pass sink queues no unrelated nodes');
    await page.evaluate(() => h3.ui.dispose());
    assert.equal(await page.locator('.cs-drafts').count(), 0);
    assert.deepEqual(errors, []);
    console.log('First-pass drafts: LAN UUID, three isolated submissions, B-only strict refine, preview, graph preservation and queue guards passed.');
} finally {
    await browser.close();
}
