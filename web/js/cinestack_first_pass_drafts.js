/** Whole-timeline first-pass drafts share a server library without editing the running graph. */
import { app } from "../../scripts/app.js";
import { api } from "../../scripts/api.js";
import { directorWidgetValue, withDirectorSubmission } from "./cinestack_director_preflight.js";
import { videoUrl } from "./cinestack_video_results.js";
import { createUploadId } from "./minimax_gen_timeline.js";
import { getLocale, onLocaleChange } from "./minimax_i18n.js";
import { connectedRefineForDirector } from "./minimax_refine.js";

const ROUTE = "/cinestack/h3/first_pass_drafts";
const DRAFT_ID = /^[0-9a-f]{32}$/;
const DIRECTOR = "CineStackH3Director";
const LITERAL_INPUTS = [
    "task_type", "global_prompt", "total_frames", "frame_rate", "width", "height", "ref_max_size",
    "seed", "cfg", "steps", "sampler", "scheduler", "shift_video", "shift_audio",
];
const COPY = {
    title: ["一采候选稿", "First-pass drafts"],
    description: ["整片候选使用当前一采设置。换稿前可修改提示词或分段 seed；每稿单独保存。", "Whole-timeline drafts use the current first-pass settings. Change prompts or segment seeds between drafts to compare takes."],
    scope: ["团队缓存名", "Shared cache name"],
    name: ["候选稿名称（可选）", "Draft name (optional)"],
    noScope: ["请在导演台「性能」填写缓存文件夹名。团队成员需使用同一台 ComfyUI、相同缓存名和节点 ID。", "Set a cache folder name under Performance. Team members use the same ComfyUI server, cache name, and Director node ID."],
    capture: ["保存为一采候选并运行", "Queue first-pass draft"],
    refresh: ["刷新候选列表", "Refresh drafts"],
    loading: ["正在读取候选…", "Loading drafts…"],
    empty: ["这个导演台暂无候选稿。", "There are no drafts for this Director."],
    preparing: ["正在核对候选稿和当前接线…", "Checking the selected draft and current wiring…"],
    prepare: ["准备仅二采", "Prepare second pass"],
    run: ["仅二采「{name}」· {count}", "Refine “{name}” only · {count}"],
    submitting: ["正在提交「{name}」…", "Submitting “{name}”…"],
    queueBusy: ["另一项任务正在提交，请等候当前请求完成。", "Another request is being submitted. Wait for it to finish."],
    clear: ["返回选稿", "Back to draft selection"],
    selected: ["选用 {name}", "Select {name}"],
    ready: ["可预览", "Ready to preview"],
    running: ["一采进行中", "First pass running"],
    failed: ["一采失败", "First pass failed"],
    interrupted: ["一采中断", "First pass interrupted"],
    queued: ["已入队，等待一采", "Queued for first pass"],
    unavailable: ["暂不可用", "Unavailable"],
    preview: ["预览", "Preview"],
    download: ["下载", "Download"],
    unnamed: ["候选稿", "Draft"],
    count: ["{count} 段", "{count} segments"],
    whole: ["整片", "Full timeline"],
    chosen: ["「{name}」· {count} · 全部导出＋滚动生成。使用此稿的一采缓存和当前 Refine 接线，最终视频交给 SaveVideo {targets}。", "“{name}” · {count} · Rolling + All export. This uses the draft's first-pass cache and current Refine wiring, with the final video sent to SaveVideo {targets}."],
    canvasRun: ["顶部「运行」和工作台「运行当前画布」使用画布当前设置。", "The main Run and Run current canvas buttons use the canvas's current settings."],
    blocked: ["请让当前导演台的「{port}」直接连接已启用的 SaveVideo，再提交。", "Connect this Director's “{port}” output directly to an active SaveVideo, then submit."],
    firstPort: ["一采视频 · 文件", "First-pass video · file"],
    finalPort: ["最终视频 · 文件", "Final video · file"],
    noRefine: ["请连接并启用影栈 Refine（refine / upscale），并连接二采 SIGMAS。", "Connect an enabled CineStack Refine (refine / upscale) and second-pass SIGMAS."],
    linked: ["{key} 的接线已变化，请恢复候选一采对应的接线后再试。", "The {key} connection has changed. Restore its first-pass connection and retry."],
    current: ["导演台、候选稿或二采接线已变化，请核对后重新提交。", "The Director, selected draft, or Refine wiring changed. Review and submit again."],
    targetChanged: ["最终视频的保存节点已变化，请重新准备此稿并确认新的 SaveVideo。", "The final SaveVideo target changed. Prepare the draft again and confirm the new output."],
    prompt: ["无法读取当前导演台的实际提交设置。请确认节点已启用、工作流可正常序列化。", "Could not read the Director's submitted settings. Check that the node is active and the workflow can be serialized."],
    another: ["本轮依赖另一个导演台生成。请在独立的导演台工作流中运行整片候选。", "This run needs another Director. Queue the whole-timeline draft from a standalone Director workflow."],
    badSnapshot: ["候选稿一采快照无法读取。请刷新列表后重新选择。", "Could not read this draft's first-pass settings. Refresh the list and select it again."],
    noQueue: ["当前 ComfyUI 前端不支持候选稿提交，请更新前端。", "Update the ComfyUI frontend to submit draft jobs."],
    unconfirmed: ["未收到 ComfyUI 任务 ID。请先查看宿主队列，确认后再决定是否重新提交。", "ComfyUI did not return a task ID. Check its queue before retrying."],
    admitted: ["已提交 {name} · 任务 {id}", "Queued {name} · task {id}"],
    playback: ["无法预览，请检查候选文件是否仍在服务器。", "Preview failed. Check that the draft file is still on the server."],
};
const label = (key, fields = {}) => {
    const copy = COPY[key][getLocale() === "en" ? 1 : 0];
    return copy.replace(/\{(\w+)\}/g, (_, field) => String(fields[field] ?? ""));
};
const graphForQueue = () => app.rootGraph || app.graph || app.canvas?.graph;
const linkInput = (value) => Array.isArray(value) && value.length === 2 && Number.isInteger(value[1]);
const newId = () => createUploadId().replaceAll("-", "");
const graphHasNode = (graph, node) => graph && (graph.getNodeById?.(node.id) === node
    || (graph._nodes || graph.nodes || []).includes?.(node));

function record(value) {
    return value && typeof value === "object" && !Array.isArray(value);
}

function timelineSettings(value, message) {
    let result;
    try { result = typeof value === "string" ? JSON.parse(value) : structuredClone(value); }
    catch { result = null; }
    if (!record(result)) throw new Error(label(message));
    return result;
}

function buildDraftPrompt(serialized, scope, request, snapshot) {
    const payload = structuredClone(serialized);
    const nodes = payload?.output;
    const director = nodes?.[scope.nodeId];
    const inputs = director?.inputs;
    if (director?.class_type !== DIRECTOR || !record(inputs)) throw new Error(label("prompt"));
    if (inputs.cache_name !== scope.cacheName) throw new Error(label("current"));
    if (linkInput(inputs.timeline_data)) throw new Error(label("linked", { key: "timeline_data" }));

    let timeline;
    if (request.action === "refine") {
        timeline = timelineSettings(snapshot?.timeline_data, "badSnapshot");
        if (!record(snapshot?.inputs)) throw new Error(label("badSnapshot"));
        for (const name of LITERAL_INPUTS) {
            if (!Object.hasOwn(snapshot.inputs, name)) continue;
            if (linkInput(inputs[name])) throw new Error(label("linked", { key: name }));
            const value = snapshot.inputs[name];
            if (!["string", "number", "boolean"].includes(typeof value)) throw new Error(label("badSnapshot"));
            inputs[name] = value;
        }
    } else {
        timeline = timelineSettings(inputs.timeline_data, "prompt");
    }
    timeline.executionMode = request.action === "capture" ? "first_pass" : "refine_only";
    timeline.runSelectEnabled = false;
    timeline.runSelection = [];
    delete timeline.run_select_enabled;
    delete timeline.run_selection;
    timeline.output = { ...(timeline.output || {}), rollingGeneration: true, exportMode: "all" };
    delete timeline.output.rollingBaseManifest;
    timeline.firstPassDraft = request;
    inputs.timeline_data = JSON.stringify(timeline);

    const first = request.action === "capture";
    const outputSlot = first ? 8 : 9;
    const roots = Object.entries(nodes).filter(([, node]) => {
        const video = node.inputs?.video;
        return node.class_type === "SaveVideo" && linkInput(video)
            && String(video[0]) === scope.nodeId && video[1] === outputSlot;
    }).map(([id]) => id);
    if (!roots.length) throw new Error(label("blocked", { port: label(first ? "firstPort" : "finalPort") }));

    // Retain the exact upstream inputs used by these outputs, including the current Refine links.
    const required = new Map();
    function visit(id) {
        if (required.has(id)) return;
        const node = nodes[id];
        if (!node) throw new Error(label("prompt"));
        if (node.class_type === DIRECTOR && id !== scope.nodeId) throw new Error(label("another"));
        required.set(id, node);
        for (const input of Object.values(node.inputs || {})) {
            if (linkInput(input)) visit(String(input[0]));
        }
    }
    roots.forEach(visit);
    payload.output = Object.fromEntries(required);
    // The canvas document represents the user's edits, not this candidate prompt.
    // Keep Comfy's actual API prompt metadata and omit the different canvas snapshot.
    delete payload.workflow;
    return { payload, roots };
}

function queueProblem(error) {
    const response = error?.response?.error;
    return [response?.message, response?.details].filter(Boolean).join(" · ") || String(error?.message || error);
}

function listStamp(row) {
    if (!row.created_at) return "";
    const value = typeof row.created_at === "number" && row.created_at < 1e12 ? row.created_at * 1000 : row.created_at;
    const stamp = new Date(value);
    return Number.isNaN(stamp.getTime()) ? "" : stamp.toLocaleString();
}

export const DRAFT_STYLES = `
.cstk-overview .cs-drafts{border-bottom:1px solid var(--cs-border);padding:0 12px;min-width:0}
.cstk-overview .cs-drafts>summary{padding:10px 0;font-weight:650}
.cstk-overview .cs-drafts p{margin:6px 0;color:var(--cs-muted);overflow-wrap:anywhere}
.cstk-overview .cs-drafts .cs-draft-actions,.cstk-overview .cs-draft-side{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.cstk-overview .cs-drafts .cs-draft-actions{margin:8px 0}
.cstk-overview .cs-drafts input[type=text]{max-width:100%;flex:1 1 140px}
.cstk-overview .cs-draft-row{display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;padding:8px 0;border-top:1px solid var(--cs-border)}
.cstk-overview .cs-draft-row label{overflow-wrap:anywhere}
.cstk-overview .cs-draft-row small{display:block;margin-left:20px;color:var(--cs-muted)}
.cstk-overview .cs-draft-side a{color:var(--cs-accent)}
.cstk-overview .cs-draft-player{width:100%;max-height:300px;background:#000}
.cstk-overview .cs-draft-confirm{border-top:1px solid var(--cs-border);padding-top:4px}
.cstk-overview .cs-draft-confirm button[data-draft=run]{background:#254d39;color:#e9fff2;border-color:#75b892;font-weight:650;overflow-wrap:anywhere;max-width:100%}
.cstk-overview .cs-draft-confirm button[data-draft=run]:hover{background:#325c45}
.cstk-overview:has(.cs-drafts[open] .cs-draft-confirm:not([hidden])) .cs-queue{background:var(--cs-surface);color:var(--cs-text);border-color:var(--cs-border)}
.cstk-overview .cs-drafts .cs-draft-status[data-error=true]{color:var(--cs-error)}
`;

export class FirstPassDrafts {
    constructor(editor, parent) {
        this.editor = editor;
        this.root = document.createElement("details");
        this.root.className = "cs-drafts";
        this.root.innerHTML = `<summary></summary><p data-draft="description"></p><p data-draft="scope"></p>
            <div class="cs-draft-actions"><input type="text" maxlength="80" data-draft="name">
            <button type="button" data-draft="capture"></button><button type="button" data-draft="refresh"></button></div>
            <div class="cs-draft-list"></div><video class="cs-draft-player" controls playsinline preload="none" hidden></video>
            <div class="cs-draft-actions"><button type="button" data-draft="prepare" disabled></button></div>
            <div class="cs-draft-confirm" hidden><p></p><p data-draft="canvasRun"></p><div class="cs-draft-actions">
            <button type="button" data-draft="run"></button><button type="button" data-draft="clear"></button></div></div>
            <p class="cs-draft-status" role="status" aria-live="polite"></p>`;
        parent.querySelector(".cs-list").before(this.root);
        this.controls = Object.fromEntries([...this.root.querySelectorAll("[data-draft]")].map((element) => [element.dataset.draft, element]));
        this.list = this.root.querySelector(".cs-draft-list");
        this.player = this.root.querySelector("video");
        this.confirmation = this.root.querySelector(".cs-draft-confirm");
        this.status = this.root.querySelector(".cs-draft-status");
        this.drafts = [];
        this.pending = new Map();
        this.refining = new Map();
        this.listRequest = 0;
        this.listScope = null;
        this.controls.refresh.onclick = () => this.refresh(true);
        this.controls.capture.onclick = () => this.capture();
        this.controls.prepare.onclick = () => this.prepare();
        this.controls.run.onclick = () => this.run();
        this.controls.clear.onclick = () => { this.prepared = null; this.paintControls(); };
        this.player.onerror = () => { if (!this.player.hidden) this.message(label("playback"), true); };
        this.root.addEventListener("toggle", () => {
            if (this.root.open) {
                this.refresh(true);
                clearInterval(this.poll);
                this.poll = setInterval(() => this.refresh(), 4000);
            } else {
                clearInterval(this.poll);
                this.closePreview();
            }
            this.editor.updateDomWidgetHeight?.();
        });
        this.onExecution = ({ type, detail }) => {
            const id = detail?.prompt_id;
            if (!id) return;
            this.submissionEvents?.set(id, { type, detail });
            this.updateExecution(type, detail);
        };
        this.events = ["execution_start", "execution_success", "execution_error", "execution_interrupted"];
        for (const event of this.events) api.addEventListener?.(event, this.onExecution);
        this.unsub = onLocaleChange(() => this.render());
        this.updateScope();
    }

    scope() {
        const nodeId = String(this.editor.node.id);
        const cacheName = directorWidgetValue(this.editor.node, "cache_name");
        if (!/^\d+$/.test(nodeId) || typeof cacheName !== "string" || !cacheName.trim()) return null;
        return { nodeId, cacheName, key: `${nodeId}\0${cacheName}` };
    }

    updateScope(scope = this.scope()) {
        if (this.listScope === scope?.key) return;
        this.listScope = scope?.key;
        this.selected = null;
        this.prepared = null;
        this.drafts = [];
        this.closePreview();
        this.message("");
        this.render();
    }

    async read(scope, id = "") {
        const query = new URLSearchParams({ node_id: scope.nodeId, cache_name: scope.cacheName });
        const response = await api.fetchApi(`${ROUTE}${id ? `/${id}` : ""}?${query}`, { cache: "no-store" });
        const data = await response.json();
        if (!response.ok || data.error) throw new Error(data.error || `HTTP ${response.status}`);
        return data;
    }

    async refresh(showFeedback = false) {
        if (this.disposed) return;
        const request = ++this.listRequest;
        const scope = this.scope();
        this.updateScope(scope);
        if (!scope) return;
        if (showFeedback) this.message(label("loading"));
        try {
            const data = await this.read(scope);
            if (this.disposed || request !== this.listRequest || scope.key !== this.scope()?.key) return;
            this.drafts = (Array.isArray(data.drafts) ? data.drafts : []).filter(row => DRAFT_ID.test(row?.id));
            for (const row of this.drafts) this.pending.delete(row.id);
            if (showFeedback) this.message("");
            this.render();
        } catch (error) {
            if (!this.disposed && request === this.listRequest && scope.key === this.scope()?.key && showFeedback) {
                this.message(queueProblem(error), true);
            }
        }
    }

    async readQueueGraph(scope) {
        if (typeof api.queuePrompt !== "function" || typeof app.graphToPrompt !== "function") {
            throw new Error(label("noQueue"));
        }
        const graph = graphForQueue();
        const node = this.editor.node;
        if (!graphHasNode(graph, node)) throw new Error(label("prompt"));
        this.editor.flushTimelineSync?.();
        const serialized = await app.graphToPrompt(graph);
        if (this.disposed || graph !== graphForQueue() || !graphHasNode(graph, node) || scope.key !== this.scope()?.key) {
            throw new Error(label("current"));
        }
        return serialized;
    }

    async queue(scope, request, snapshot) {
        const accepted = await withDirectorSubmission(app, async () => {
            const refining = request.action === "refine";
            const signature = refining ? this.refineSignature() : null;
            const serialized = await this.readQueueGraph(scope);
            if (refining && (this.selected !== request.id || this.prepared?.draft.id !== request.id
                || !this.drafts.some((row) => row.id === request.id && row.status === "ready")
                || signature !== this.refineSignature())) {
                throw new Error(label("current"));
            }
            const { payload, roots } = buildDraftPrompt(serialized, scope, request, snapshot);
            if (refining && (roots.length !== this.prepared.roots.length
                || roots.some((id) => !this.prepared.roots.includes(id)))) {
                this.prepared = null;
                throw new Error(label("targetChanged"));
            }
            const earlyEvents = new Map();
            this.submissionEvents = earlyEvents;
            try {
                const result = await api.queuePrompt(0, payload, { partialExecutionTargets: roots });
                const promptId = result?.prompt_id;
                if (typeof promptId !== "string" || !promptId) throw new Error(label("unconfirmed"));
                return { promptId, early: earlyEvents.get(promptId) };
            } finally { this.submissionEvents = null; }
        });
        if (accepted === false) throw new Error(label("queueBusy"));
        return accepted;
    }

    updateExecution(type, detail) {
        const terminal = type !== "execution_start";
        let changed = false;
        for (const [draft, row] of this.pending) {
            if (row.promptId !== detail.prompt_id) continue;
            changed = true;
            if (terminal) {
                this.pending.delete(draft);
                if (type === "execution_error" && row.scope === this.scope()?.key) {
                    this.message(detail.exception_message || label("failed"), true);
                }
            } else row.status = "running";
        }
        for (const [draft, promptId] of this.refining) {
            if (terminal && promptId === detail.prompt_id) {
                changed = true;
                this.refining.delete(draft);
                if (type === "execution_error" && this.selected === draft) {
                    this.message(detail.exception_message || label("failed"), true);
                }
            }
        }
        if (changed) {
            this.render();
            if (this.root.open) this.refresh();
        }
    }

    async capture() {
        const scope = this.scope();
        if (!scope || this.busy || this.disposed) return;
        const title = this.controls.name.value.trim();
        const name = title || label("unnamed");
        const request = { action: "capture", id: newId(), ...(title ? { title } : {}) };
        this.busy = true;
        this.message(label("submitting", { name }));
        this.paintControls();
        try {
            const { promptId, early } = await this.queue(scope, request);
            if (this.disposed) return;
            this.pending.set(request.id, { id: request.id, title: name, status: "queued", promptId, scope: scope.key });
            if (scope.key === this.scope()?.key) {
                this.controls.name.value = "";
                this.message(label("admitted", { name, id: promptId }));
                this.refresh();
            }
            if (early) this.updateExecution(early.type, early.detail);
        } catch (error) { this.message(queueProblem(error), true); }
        finally { this.busy = false; this.render(); }
    }

    refineSignature() {
        const refine = connectedRefineForDirector(this.editor.node);
        if (!["refine", "upscale"].includes(directorWidgetValue(refine, "mode"))
            || refine?.inputs?.find((input) => input.name === "sigmas")?.link == null) throw new Error(label("noRefine"));
        return JSON.stringify([refine.id, refine.inputs?.map(({ name, link }) => [name, link]),
            refine.widgets?.map(({ name, value }) => [name, value])]);
    }

    async prepare() {
        const scope = this.scope();
        const id = this.selected;
        if (!scope || !id || this.busy || this.disposed || this.refining.has(id)) return;
        this.busy = true;
        this.prepared = null;
        this.message(label("preparing"));
        this.paintControls();
        try {
            const signature = this.refineSignature();
            const { draft } = await this.read(scope, id);
            if (this.disposed || id !== this.selected || scope.key !== this.scope()?.key) return;
            if (draft?.id !== id || draft.status !== "ready" || !record(draft.snapshot)) throw new Error(label("badSnapshot"));
            const timeline = timelineSettings(draft.snapshot.timeline_data, "badSnapshot");
            const count = draft.segment_count || timeline.segments?.length || timeline.shots?.length;
            const serialized = await this.readQueueGraph(scope);
            if (id !== this.selected || signature !== this.refineSignature()) throw new Error(label("current"));
            const { roots } = buildDraftPrompt(serialized, scope, { action: "refine", id }, draft.snapshot);
            this.prepared = { draft, scope, count, roots };
            this.message("");
        } catch (error) { this.message(queueProblem(error), true); }
        finally {
            this.busy = false;
            this.paintControls();
            if (this.prepared) this.controls.run.focus({ preventScroll: true });
        }
    }

    async run() {
        const prepared = this.prepared;
        if (!prepared || this.busy || this.disposed) return;
        const { draft, scope } = prepared;
        if (this.refining.has(draft.id)) return;
        if (this.selected !== draft.id || scope.key !== this.scope()?.key) {
            this.message(label("current"), true);
            return;
        }
        this.busy = true;
        this.message(label("submitting", { name: draft.title || label("unnamed") }));
        this.paintControls();
        try {
            const request = { action: "refine", id: draft.id, runId: newId() };
            const { promptId, early } = await this.queue(scope, request, draft.snapshot);
            if (this.disposed) return;
            this.refining.set(draft.id, promptId);
            this.prepared = null;
            this.message(label("admitted", { name: draft.title || label("unnamed"), id: promptId }));
            if (early) this.updateExecution(early.type, early.detail);
        } catch (error) { this.message(queueProblem(error), true); }
        finally { this.busy = false; this.paintControls(); }
    }

    message(text, error = false) {
        if (this.disposed) return;
        this.status.textContent = text;
        this.status.dataset.error = String(error);
        this.editor.updateDomWidgetHeight?.();
    }

    closePreview() {
        if (this.player.hidden) return;
        this.player.hidden = true;
        this.player.pause();
        this.player.removeAttribute("src");
        this.player.load();
    }

    preview(url) {
        this.player.hidden = false;
        this.player.src = url;
        this.editor.updateDomWidgetHeight?.();
    }

    paintControls() {
        if (this.disposed) return;
        const scope = this.scope();
        const chosen = this.drafts.find((row) => row.id === this.selected);
        this.controls.scope.textContent = scope ? `${label("scope")} · ${scope.cacheName}` : label("noScope");
        for (const action of ["capture", "refresh", "prepare", "clear", "canvasRun"]) this.controls[action].textContent = label(action);
        this.controls.name.placeholder = label("name");
        this.controls.name.setAttribute("aria-label", label("name"));
        this.controls.name.disabled = !scope || this.busy;
        this.controls.capture.disabled = !scope || this.busy;
        this.controls.refresh.disabled = !scope || this.busy;
        this.controls.prepare.disabled = !scope || this.busy || chosen?.status !== "ready" || this.refining.has(this.selected);
        const current = this.prepared?.scope.key === scope?.key && this.prepared?.draft.id === this.selected
            && chosen?.status === "ready";
        this.controls.prepare.hidden = current;
        this.confirmation.hidden = !current;
        this.controls.run.disabled = this.busy || !current || this.refining.has(this.selected);
        if (current) {
            const { draft, count, roots } = this.prepared;
            const summary = {
                name: draft.title || label("unnamed"),
                count: count ? label("count", { count }) : label("whole"),
                targets: roots.map((id) => `#${id}`).join(", "),
            };
            this.confirmation.querySelector("p").textContent = label("chosen", summary);
            this.controls.run.textContent = this.busy ? label("submitting", summary) : label("run", summary);
        }
        this.editor.updateDomWidgetHeight?.();
    }

    render() {
        if (this.disposed) return;
        this.root.querySelector("summary").textContent = label("title");
        this.controls.description.textContent = label("description");
        this.player.setAttribute("aria-label", label("preview"));
        const scope = this.scope();
        const rows = [...this.pending.values()].filter((row) => row.scope === scope?.key).reverse().concat(this.drafts);
        const signature = JSON.stringify([scope?.key, getLocale(), rows]);
        if (this.rowSignature !== signature) {
            this.rowSignature = signature;
            this.list.replaceChildren();
            if (!rows.length && scope) {
                const empty = document.createElement("p");
                empty.textContent = label("empty");
                this.list.append(empty);
            }
            for (const row of rows) {
                const name = row.title || label("unnamed");
                const entry = document.createElement("div");
                entry.className = "cs-draft-row";
                entry.dataset.draftId = row.id;
                const info = document.createElement("div");
                const select = document.createElement("label");
                const choice = document.createElement("input");
                choice.type = "radio";
                choice.name = `cinestack-draft-${scope.nodeId}`;
                choice.checked = row.id === this.selected;
                choice.disabled = row.status !== "ready";
                choice.setAttribute("aria-label", label("selected", { name }));
                choice.onchange = () => {
                    this.selected = row.id;
                    this.prepared = null;
                    this.paintControls();
                };
                select.append(choice, name);
                const details = document.createElement("small");
                const statusKey = ["ready", "queued", "running", "failed", "interrupted"].includes(row.status) ? row.status : "unavailable";
                details.textContent = [label(statusKey), listStamp(row), row.segment_count ? label("count", { count: row.segment_count }) : ""]
                    .filter(Boolean).join(" · ");
                info.append(select, details);
                if (typeof row.reason === "string" && row.reason) {
                    const reason = document.createElement("small");
                    reason.textContent = row.reason;
                    info.append(reason);
                }
                entry.append(info);
                const url = row.preview ? videoUrl(row.preview) : null;
                if (url) {
                    const actions = document.createElement("div");
                    actions.className = "cs-draft-side";
                    const preview = document.createElement("button");
                    preview.type = "button";
                    preview.textContent = label("preview");
                    preview.onclick = () => this.preview(url);
                    const download = document.createElement("a");
                    download.href = url;
                    download.download = row.preview.filename;
                    download.textContent = label("download");
                    actions.append(preview, download);
                    entry.append(actions);
                }
                this.list.append(entry);
            }
        }
        this.paintControls();
    }

    dispose() {
        this.disposed = true;
        clearInterval(this.poll);
        this.closePreview();
        this.unsub?.();
        for (const event of this.events) api.removeEventListener?.(event, this.onExecution);
        this.root.remove();
    }
}
