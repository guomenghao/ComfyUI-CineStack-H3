/** Run conditions and queue orchestration shared by Comfy and the Director workbench. */
import { normalizeSegmentSeed } from "./minimax_segment_seed.js";

const FILE_VIDEO_SLOTS = [8, 9];
const LEGACY_MEDIA_SLOTS = [0, 1, 4, 6, 7];
const OUTPUT_NAMES = {
    0: "images", 1: "audio", 4: "source_images", 6: "images_pre_refine",
    7: "images_pre_face_refine", 8: "first_pass_video", 9: "final_video",
};
const outputNodeTypes = new Set();
const activeSubmissions = new WeakSet();

const queueGraph = (host) => host.rootGraph || host.graph || host.canvas?.graph;
const isActiveNode = (node) => node && (node.mode == null || node.mode === 0);
const isPromptLink = (value) =>
    Array.isArray(value) && value.length === 2 && typeof value[1] === "number";

export const directorWidget = (node, name) => node?.widgets?.find((widget) => widget.name === name);

export function directorWidgetValue(node, name) {
    const value = directorWidget(node, name)?.value;
    return value && typeof value === "object" && "value" in value ? value.value : value;
}

function readTimeline(value) {
    if (typeof value !== "string") return value;
    try { return JSON.parse(value); } catch { return null; }
}

function exactSeed(value) {
    try { return normalizeSegmentSeed(value); } catch { return null; }
}

function runScope(timeline) {
    const enabled = Boolean(timeline.runSelectEnabled || timeline.run_select_enabled);
    const selection = timeline.runSelection ?? timeline.run_selection;
    const indices = enabled && Array.isArray(selection)
        ? [...new Set(selection.map(Number).filter(Number.isInteger))].sort((a, b) => a - b)
        : [];
    const segments = Array.isArray(timeline.segments) ? timeline.segments : [];
    const rows = Array.isArray(timeline.shots) && (timeline.timelineMode === "fl2v" || !segments.length)
        ? timeline.shots : segments;
    const selected = enabled ? indices : rows.map((_, index) => index);
    const shots = selected.map(index => {
        const row = rows[index];
        return [row?.id ?? null, exactSeed(row?.first_pass_seed ?? row?.firstPassSeed)];
    });
    return JSON.stringify([enabled, indices, shots]);
}

export function directorSubmissionSettings(timeline, serialized, node) {
    const compiled = readTimeline(serialized);
    return {
        mode: timeline.executionMode || "legacy",
        rolling: timeline.output?.rollingGeneration === true,
        lowMemory: timeline.output?.lowMemoryMode === true,
        exportMode: timeline.output?.exportMode || "all",
        scope: compiled ? runScope(compiled) : undefined,
        seed: node && node.inputs?.find(input => input.name === "seed")?.link == null
            ? exactSeed(directorWidgetValue(node, "seed")) : null,
    };
}

function graphConsumers(node) {
    const graph = node.graph;
    const links = graph?.links;
    const values = links instanceof Map ? links.values() : Object.values(links || {});
    const result = [];
    for (const link of values) {
        const origin = link?.origin_id ?? link?.[1];
        const slot = link?.origin_slot ?? link?.[2];
        if (String(origin) !== String(node.id) || !OUTPUT_NAMES[slot]) continue;
        const targetId = link.target_id ?? link[3];
        const targetSlot = link.target_slot ?? link[4];
        const target = graph.getNodeById?.(targetId)
            || graph._nodes?.find((entry) => String(entry.id) === String(targetId));
        if (isActiveNode(target)) {
            result.push({slot: Number(slot), targetId, kind: target.type || target.comfyClass,
                input: target.inputs?.[targetSlot]?.name});
        }
    }
    return result;
}

function describeWiring({slot, targetId, kind, input}) {
    return `${OUTPUT_NAMES[slot]} → #${targetId}${kind ? ` ${kind}` : ""}${input ? `.${input}` : ""}`;
}

function deliveryWiringIssue(settings, consumers) {
    const files = consumers.filter(link => FILE_VIDEO_SLOTS.includes(link.slot));
    const legacy = consumers.filter(link => LEGACY_MEDIA_SLOTS.includes(link.slot));
    if (!settings.rolling && files.length) {
        return {code: "fileVideo", details: files.map(describeWiring), blocking: true};
    }
    const requiredSlot = settings.mode === "first_pass" ? 8 : settings.mode === "refine_only" ? 9 : null;
    const compatibleFiles = files.filter(link => requiredSlot === null || link.slot === requiredSlot);
    if ((settings.rolling || settings.lowMemory) && legacy.length) {
        return {code: "legacyMediaWiring", details: legacy.map(describeWiring),
            blocking: !compatibleFiles.length};
    }
    if (settings.rolling && !compatibleFiles.length) {
        return {code: "missingRollingSave", details: files.map(describeWiring), blocking: false};
    }
    return null;
}

export function directorRunAvailability({ node, timeline, rows, runEnabled, refine, cache, canQueue }) {
    const settings = directorSubmissionSettings(timeline);
    const selectedCount = rows.filter((_, index) => runEnabled(index)).length;
    const confirm = directorWidgetValue(refine, "confirm_first_pass");
    const stageConflict = settings.mode === "legacy" && settings.rolling
        && settings.exportMode !== "segments" && Boolean(refine)
        && (confirm === true || confirm === 1 || String(confirm).toLowerCase() === "true");
    const wiringIssue = deliveryWiringIssue(settings, graphConsumers(node));
    const fileVideoConflict = wiringIssue?.code === "fileVideo";
    let reason = selectedCount ? "" : "noSelection";
    let ready = false;

    try {
        for (const row of rows) normalizeSegmentSeed(row.first_pass_seed);
    } catch {
        reason = "invalidSeed";
    }
    if (settings.mode === "refine_only") {
        const wiredSigmas = refine?.inputs?.find((input) => input.name === "sigmas")?.link != null;
        if (!["refine", "upscale"].includes(directorWidgetValue(refine, "mode")) || !wiredSigmas) {
            reason = "noRefine";
        } else if (!cache?.can_confirm_refine) {
            if (!cache) reason = "stale";
            else reason = cache.confirm_refine_reason === "refine_skipped" ? "skipped" : "blocked";
        } else {
            ready = true;
        }
    }
    if (stageConflict && !reason) reason = "conflict";
    if (wiringIssue?.blocking) reason = wiringIssue.code;
    if (!canQueue) reason = "noQueue";

    return { ...settings, selectedCount, stageConflict, fileVideoConflict, wiringIssue, preflight: cache?.submit_preflight,
        reason, ready };
}

export async function recheckDirectorRunCache(director, signature) {
    return await director.checkCache() && signature === director.signature() && !director.disposed;
}

// Remember the host's output types so a Director outside the selected graph will not block Run.
export function rememberQueueNodeDefinition(definition) {
    if (definition?.output_node === true) outputNodeTypes.add(definition.name);
}

function activePromptNodes(output, options) {
    const targets = Array.isArray(options) ? options : options?.queueNodeIds ?? options?.partialExecutionTargets;
    const ids = Object.keys(output);
    const roots = targets?.length ? targets.map(String)
        : ids.filter((id) => outputNodeTypes.has(output[id].class_type));
    if (!roots.length && !outputNodeTypes.size) return new Set(ids);

    const active = new Set();
    const visit = (id) => {
        if (active.has(id) || !output[id]) return;
        active.add(id);
        for (const value of Object.values(output[id].inputs || {})) {
            if (isPromptLink(value)) visit(String(value[0]));
        }
    };
    roots.forEach(visit);
    return active;
}

function promptConsumers(output, active) {
    const result = new Map();
    for (const id of active) {
        const node = output[id];
        for (const [input, value] of Object.entries(node?.inputs || {})) {
            if (!isPromptLink(value) || !OUTPUT_NAMES[value[1]]) continue;
            const source = String(value[0]);
            if (!result.has(source)) result.set(source, []);
            result.get(source).push({slot: value[1], targetId: id, kind: node.class_type, input});
        }
    }
    return result;
}

function submittedRunIssue(submittedNode, expected, consumers) {
    const inputs = submittedNode?.inputs;
    const timeline = readTimeline(inputs?.timeline_data);
    if (!timeline || typeof timeline !== "object") return {code: "syncMismatch"};
    const submitted = directorSubmissionSettings(timeline);
    const seed = isPromptLink(inputs.seed) ? null : exactSeed(inputs.seed);
    if (submitted.mode !== expected.mode || submitted.rolling !== expected.rolling
        || submitted.lowMemory !== expected.lowMemory || submitted.exportMode !== expected.exportMode
        || (expected.scope !== undefined && runScope(timeline) !== expected.scope)
        || (expected.seed != null && seed != null && seed !== expected.seed)) return {code: "syncMismatch"};
    const wiring = deliveryWiringIssue(submitted, consumers);
    return wiring?.blocking ? wiring : null;
}

async function preflightDirectorQueue(host, directorForNode, options) {
    const graph = queueGraph(host);
    let candidates = [];
    for (const node of graph?._nodes || graph?.nodes || []) {
        if (!isActiveNode(node)) continue;
        const director = directorForNode(node);
        if (director && !director.disposed) {
            candidates.push({ id: String(node.id), director, signature: director.signature() });
        }
    }
    if (!candidates.length) return true;

    if (typeof host.graphToPrompt === "function") {
        let prompt;
        try { prompt = await host.graphToPrompt(graph); }
        catch { return true; } // Let Comfy display its serialization error.

        const output = prompt?.output || {};
        const active = activePromptNodes(output, options);
        const consumers = promptConsumers(output, active);
        candidates = candidates.filter(({ id }) => active.has(id));
        for (const { id, director } of candidates) {
            const issue = submittedRunIssue(output[id], director.settings(), consumers.get(id) || []);
            if (issue) {
                director.reportIssue(issue.code, issue.details);
                return false;
            }
        }
    }

    for (const { director, signature } of candidates) {
        if (director.signature() !== signature) {
            director.reportIssue("changed");
            return false;
        }
        if (!await director.prepare()) return false;
    }
    // An earlier Director can change while a later one's cache is being checked.
    for (const { director, signature } of candidates) {
        if (director.disposed || graph !== queueGraph(host) || director.signature() !== signature) {
            director.reportIssue("changed");
            return false;
        }
    }
    return true;
}

/** Share the submit lock between the canvas action and the candidate panel. */
export async function withDirectorSubmission(host, submit) {
    if (activeSubmissions.has(host)) return false;
    activeSubmissions.add(host);
    try {
        return await submit();
    } finally {
        activeSubmissions.delete(host);
    }
}

/** The adapter supplies a Director's settings, signature, cache recheck and issue reporting. */
export function installDirectorQueueGuard(host, { directorForNode, flushDirectors, clearRunStatus }) {
    if (!host.queuePrompt || host.queuePrompt._cineStackPatched) return;
    const original = host.queuePrompt;
    host.queuePrompt = function (...args) {
        return withDirectorSubmission(host, async () => {
            flushDirectors();
            if (!await preflightDirectorQueue(host, directorForNode, args[2])) return false;
            clearRunStatus();
            return await original.apply(this, args);
        });
    };
    host.queuePrompt._cineStackPatched = true;
}
