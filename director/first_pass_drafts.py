"""Durable, project-scoped first-pass candidates and isolated refinement writes."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
from stat import S_ISREG
from uuid import uuid4

import folder_paths

from . import junctions, segment_cache as cache
from .execution_mode import rolling_full_export

_ID = re.compile(r"[0-9a-f]{32}")
_INSTANCE_ID = uuid4().hex
_DIRECTOR_INPUTS = {
    "task_type": "global_task_type", "global_prompt": "global_prompt",
    "total_frames": "total_frames", "frame_rate": "frame_rate", "width": "width",
    "height": "height", "ref_max_size": "ref_max_size", "seed": "sample_seed",
    "cfg": "sample_cfg", "steps": "sample_steps", "sampler": "sample_sampler",
    "scheduler": "sample_scheduler", "shift_video": "sample_shift_video",
    "shift_audio": "sample_shift_audio",
}
_TIMELINE_FIELDS = frozenset("""
    version timelineMode editMode edit_mode totalFrames frameRate width height refMaxSize
    global output segments shots video videoClips keyframes gen genImage startImage endImage
    start_image end_image durationSec taskType task_type prompt negativePrompt negative_prompt
    refs refAudios refVideos ref_audios ref_videos imageFile loras
    referenceVideo reference_video continuousReference continuous_reference executionMode
    splitPoints split_points autoSegmentCount auto_segment_count runSelectEnabled
    run_select_enabled runSelection run_selection externalGroupsWitness refImageSize
    ref_image_size continuity continuityEnabled continuity_enabled continuityMode
    continuity_mode continuityOverlapFrames continuity_overlap_frames continuityRedraw
    continuity_redraw continuityKeepTail continuity_keep_tail
""".split())
_PREVIEW_FIELDS = ("filename", "subfolder", "type", "stage", "scope", "available", "complete")
_DEPENDENCIES = frozenset(_DIRECTOR_INPUTS) | {
    "model", "video_vae", "audio_vae", "clip", "selflift", "semantic_bridge",
    "i2v_groups", "r2v_groups", "sigmas",
}
_LOADER_FILES = {
    "UNETLoader": {"unet_name": "diffusion_models"},
    "CheckpointLoaderSimple": {"ckpt_name": "checkpoints"},
    "VAELoader": {"vae_name": "vae"},
    "CLIPLoader": {"clip_name": "text_encoders"},
    "DualCLIPLoader": {"clip_name1": "text_encoders", "clip_name2": "text_encoders"},
    "TripleCLIPLoader": {name: "text_encoders" for name in ("clip_name1", "clip_name2", "clip_name3")},
    "LoraLoader": {"lora_name": "loras"},
    "LoraLoaderModelOnly": {"lora_name": "loras"},
}


@dataclass(frozen=True)
class DraftIntent:
    action: str
    id: str
    title: str
    run_id: str | None


def _checked_id(value):
    if not isinstance(value, str) or _ID.fullmatch(value) is None:
        raise ValueError("一采候选 ID 必须为 32 位小写十六进制字符。")
    return value


def _timeline(raw):
    if isinstance(raw, str):
        return json.loads(raw) if raw.strip() else {}
    return raw if isinstance(raw, dict) else {}


def parse_draft_intent(raw) -> DraftIntent | None:
    try:
        timeline = _timeline(raw)
    except json.JSONDecodeError:
        # The legacy plan parser owns errors in legacy timeline JSON.
        return None
    if not isinstance(timeline, dict) or "firstPassDraft" not in timeline:
        return None
    data = timeline["firstPassDraft"]
    if not isinstance(data, dict) or data.get("action") not in ("capture", "refine"):
        raise ValueError("一采候选操作必须为 capture 或 refine。")
    action = data["action"]
    draft_id = _checked_id(data.get("id"))
    title = data.get("title", "")
    if not isinstance(title, str):
        raise ValueError("一采候选名称必须为文本。")
    run_id = _checked_id(data.get("runId")) if action == "refine" else None
    if run_id == draft_id:
        raise ValueError("二采运行 ID 必须独立于一采候选 ID。")
    return DraftIntent(action, draft_id, title.strip()[:100], run_id)


def _source_key(draft_id):
    return f"_first_pass_draft_{_checked_id(draft_id)}"


def _records(project_key):
    if not project_key:
        raise ValueError("一采候选需要有效的项目缓存名。")
    key = hashlib.sha256(project_key.encode("utf-8")).hexdigest()
    return cache._cache_dir("_first_pass_drafts") / key


def _record_path(project_key, draft_id):
    return _records(project_key) / f"{_checked_id(draft_id)}.json"


def _read_record(path):
    record = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(record, dict) or record.get("version") != 1 or record.get("id") != path.stem:
        raise ValueError("一采候选记录格式无效。")
    return record


def _publish_record(path, record):
    path.parent.mkdir(parents=True, exist_ok=True)
    staging = path.with_name(f".{path.stem}.{uuid4().hex}.tmp")
    try:
        staging.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
        os.replace(staging, path)
    finally:
        staging.unlink(missing_ok=True)


def _stamp(path):
    info = path.stat()
    if not S_ISREG(info.st_mode) or not info.st_size:
        raise ValueError(f"文件为空或不可读取：{path.name}")
    return [info.st_size, info.st_mtime_ns]


def _preview_path(row):
    output = Path(folder_paths.get_output_directory()).resolve()
    filename, subfolder = row["filename"], row["subfolder"]
    if filename != Path(filename).name or not filename.lower().endswith(".mp4"):
        raise ValueError("一采候选预览文件名无效。")
    result = (output / subfolder / filename).resolve()
    if not result.is_relative_to(output):
        raise ValueError("一采候选预览已离开输出目录。")
    return result


def _public(record):
    result = {name: record[name] for name in ("id", "title", "created_at", "status", "segment_count")}
    result["preview"] = ({key: record["preview"][key] for key in _PREVIEW_FIELDS}
                         if result["status"] == "ready" else None)
    if record.get("reason"):
        result["reason"] = record["reason"]
    if result["status"] == "running" and record.get("instance") != _INSTANCE_ID:
        result.update(status="interrupted", reason="服务已重启；这份候选没有完成封存。")
    return result


def list_drafts(project_key) -> list[dict]:
    result = []
    for path in _records(project_key).glob("[0-9a-f]*.json"):
        try:
            record = _read_record(path)
            if record.get("project_key") == project_key:
                result.append(_public(record))
        except (OSError, ValueError, KeyError):
            continue
    return sorted(result, key=lambda item: item["created_at"], reverse=True)


def _get_ready(project_key, draft_id):
    try:
        record = _read_record(_record_path(project_key, draft_id))
        if record.get("project_key") != project_key or record.get("status") != "ready":
            raise ValueError("记录尚未完成或不属于当前项目。")
        preview = _preview_path(record["preview"])
        if _stamp(preview) != record["preview_stamp"]:
            raise ValueError("一采预览文件已被修改。")
        root = cache._cache_dir(_source_key(draft_id))
        if _stamp(root / "draft_snapshot.json") != record["snapshot_stamp"]:
            raise ValueError("一采候选参数快照已被修改。")
        if not record["artifacts"]:
            raise ValueError("一采候选没有封存的分段缓存。")
        for name, stamp in record["artifacts"].items():
            if name != Path(name).name or _stamp(root / name) != stamp:
                raise ValueError(f"一采缓存文件已变化：{name}")
        return record
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"所选一采候选不可用：{exc}；未执行采样。") from exc


def get_draft(project_key, draft_id) -> dict:
    record = _get_ready(project_key, draft_id)
    try:
        path = cache._cache_dir(_source_key(draft_id)) / "draft_snapshot.json"
        snapshot = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(snapshot, dict):
            raise ValueError("参数快照格式无效。")
    except (OSError, ValueError) as exc:
        raise ValueError(f"无法读取一采候选参数快照：{exc}") from exc
    return {**_public(record), "snapshot": snapshot}


def draft_cache_signature(project_key, intent):
    """Observe persisted candidate state without creating or mutating cache dirs."""
    if intent.action == "capture":
        return (intent.action, intent.id)
    try:
        record = _get_ready(project_key, intent.id)
        stamp = tuple(_stamp(_record_path(project_key, intent.id)))
        return (intent.action, intent.id, intent.run_id, stamp, tuple(record["preview_stamp"]))
    except ValueError as exc:
        return (intent.action, intent.id, intent.run_id, str(exc))


def _link(value):
    return (isinstance(value, (tuple, list)) and len(value) == 2
            and isinstance(value[0], (int, str)) and type(value[1]) is int)


def _node_inputs(prompt, node_id):
    entry = prompt.get(str(node_id)) if isinstance(prompt, dict) else None
    if not isinstance(entry, dict) or not isinstance(entry.get("inputs"), dict):
        raise ValueError("实际提交的工作流缺少一采候选的导演台节点或输入。")
    return entry["inputs"]


def _provenance(prompt, node_id):
    if prompt is None:
        return None
    inputs = _node_inputs(prompt, node_id)
    digests = {}
    visiting = set()

    def upstream(node_id):
        node_id = str(node_id)
        if node_id in visiting:
            raise ValueError("一采依赖图存在循环。")
        if node_id in digests:
            return digests[node_id]
        visiting.add(node_id)
        values = _node_inputs(prompt, node_id)
        kind = prompt[node_id].get("class_type")
        canonical = {}
        for key, value in values.items():
            if _link(value) and str(value[0]) in prompt:
                canonical[key] = {"node": upstream(value[0]), "port": value[1]}
            else:
                canonical[key] = value
        files = {}
        for key, folder in _LOADER_FILES.get(kind, {}).items():
            value = values.get(key)
            if isinstance(value, str):
                try:
                    path = getattr(folder_paths, "get_full_path", lambda *_: None)(folder, value)
                    if path:
                        files[key] = _stamp(Path(path))
                except (OSError, KeyError, ValueError):
                    files[key] = None
        digest = _digest([kind, canonical, files])
        visiting.remove(node_id)
        digests[node_id] = digest
        return digest

    return _digest({key: (upstream(value[0]), value[1]) for key, value in inputs.items()
                    if key in _DEPENDENCIES and _link(value)})


def _digest(value):
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def _snapshot(raw, plan, prompt, node_id):
    submitted = _node_inputs(prompt, node_id) if prompt is not None else {}
    inputs = {}
    for name, attr in _DIRECTOR_INPUTS.items():
        value = submitted.get(name, getattr(plan, attr))
        if type(value) in (str, int, float, bool):
            inputs[name] = str(plan.sample_seed) if name == "seed" else value
    timeline = {key: value for key, value in _timeline(raw).items() if key in _TIMELINE_FIELDS}
    if isinstance(timeline.get("output"), dict):
        timeline["output"] = {key: value for key, value in timeline["output"].items()
                              if key not in ("rollingBaseManifest", "rolling_base_manifest")}
    return {"timeline_data": json.dumps(timeline, ensure_ascii=False), "inputs": inputs}


class DraftRun:
    def __init__(self, intent, project_key, plan, raw, mode, *, prompt, node_id, from_prompt):
        expected = "first_pass" if intent.action == "capture" else "refine_only"
        indices = {seg.index for seg in plan.segments}
        if (mode != expected or not rolling_full_export(plan) or not indices
                or {seg.timeline_index for seg in plan.segments} != set(range(len(indices)))
                or (plan.run_indices is not None and set(plan.run_indices) != indices)):
            raise ValueError("一采候选只支持完整时间轴：请选择全部段、全部导出和滚动生成，并使用对应采样阶段。")
        external = (plan.raw or {}).get("externalGroups") or {}
        if external.get("active") and int(external.get("count") or 0) != len(indices):
            raise ValueError("一采候选要求运行全部外接素材组。")
        self.intent = intent
        self.path = _record_path(project_key, intent.id)
        self.source_key = _source_key(intent.id)
        self.write_key = self.source_key if intent.action == "capture" else f"_first_pass_refine_{intent.run_id}"
        self.record = None
        self.started = False
        if from_prompt:
            inputs = _node_inputs(prompt, node_id)
            if _timeline(inputs.get("timeline_data")) != _timeline(raw):
                raise ValueError("实际提交的导演台候选设置已变化，请重新提交。")
            if any(not _link(inputs.get(name)) for name in ("model", "clip", "video_vae", "audio_vae")):
                raise ValueError("实际提交的导演台缺少 MODEL、CLIP 或音视频 VAE 接线。")
        provenance = _provenance(prompt, node_id)
        if intent.action == "capture":
            self.snapshot = _snapshot(raw, plan, prompt, node_id)
            self.record = {
                "version": 1, "id": intent.id, "project_key": project_key,
                "title": intent.title or f"候选 {intent.id[:8]}",
                "created_at": datetime.now(timezone.utc).isoformat(), "status": "running",
                "segment_count": len(indices), "instance": _INSTANCE_ID,
                "provenance": provenance,
            }
        else:
            self.record = _get_ready(project_key, intent.id)
            if provenance != self.record["provenance"]:
                raise ValueError("一采候选与当前首采依赖不一致：请恢复模型、VAE、CLIP 或其他一采接线；未执行采样。")
            if self.record.get("segments") != sorted(indices):
                raise ValueError("一采候选与当前段集合不一致；未执行采样。")

    @property
    def capturing(self):
        return self.intent.action == "capture"

    def start(self):
        if self.capturing and self.path.exists():
            raise ValueError("这个一采候选 ID 已被使用，请发起新的运行。")
        try:
            cache._cache_dir(self.write_key).mkdir(parents=True, exist_ok=False)
        except FileExistsError as exc:
            raise ValueError("这个候选或二采运行 ID 已被使用，请发起新的运行。") from exc
        self.started = True
        if self.capturing:
            _publish_record(self.path, self.record)
            _publish_record(cache._cache_dir(self.source_key) / "draft_snapshot.json", self.snapshot)
            del self.snapshot

    def fail(self):
        if self.capturing and self.started and self.record["status"] == "running":
            self.record["status"] = "failed"
            self.record["reason"] = "一采未完成。请查看对应任务日志。"
            _publish_record(self.path, self.record)

    def check_segment(self, index):
        root = cache._cache_dir(self.source_key)
        prefix = f"seg_{index:04d}.pre."
        try:
            for name, stamp in self.record["artifacts"].items():
                if name.startswith(prefix) and _stamp(root / name) != stamp:
                    raise ValueError(f"一采缓存文件已变化：{name}")
        except (OSError, ValueError) as exc:
            raise ValueError(f"第 {index + 1} 段所选一采候选运行期间发生变化：{exc}") from exc

    def finish(self, plan, rolling_run):
        rows = plan._rolling_video_results
        if not self.capturing:
            final = next((row for row in rows if row["stage"] == "final"), None)
            if not final or not (final["available"] and final["complete"] and final["scope"] == "timeline"):
                raise ValueError("二采未交付完整的最终视频。")
            original = _preview_path(self.record["preview"])
            if _stamp(original) != self.record["preview_stamp"]:
                raise ValueError("所选一采候选的原始预览文件在二采期间已改变。")
            preview = {**self.record["preview"], "path": str(original)}
            rows[:] = [preview if row["stage"] == "first" else row for row in rows]
            return

        preview = next((row for row in rows if row["stage"] == "first"), None)
        if not preview or not (preview["available"] and preview["complete"] and preview["scope"] == "timeline"):
            raise ValueError("一采候选缺少可播放的完整一采视频。")
        preview = {name: preview[name] for name in _PREVIEW_FIELDS}
        ranges = {row["index"]: row["first"]["frames"] for row in rolling_run.full_export["segments"]}
        root = cache._cache_dir(self.source_key)
        for seg in plan.segments:
            problem = cache.first_pass_cache_problem(self.source_key, seg, plan)
            if problem:
                raise ValueError(f"第 {seg.timeline_index + 1} 段候选未封存：{problem}")
            payload = cache.load_first_pass_cache(self.source_key, seg, plan, include_frames=False, raise_on_error=True)
            if not payload or payload["handoff"].get("export_frames") != ranges.get(seg.index):
                raise ValueError(f"第 {seg.timeline_index + 1} 段一采缓存与视频区间不一致。")
            del payload
            if not (root / f"seg_{seg.index:04d}.pre.boundary.pt").is_file():
                raise ValueError(f"第 {seg.timeline_index + 1} 段缺少一采首尾缓存。")
            junctions.load_boundary(self.source_key, seg, plan, "tail")
        record = {**self.record, "status": "ready", "preview": preview,
                  "preview_stamp": _stamp(_preview_path(preview)), "segments": sorted(ranges),
                  "snapshot_stamp": _stamp(root / "draft_snapshot.json"),
                  "artifacts": {p.name: _stamp(p) for p in root.glob("seg_*.pre.*")}}
        _publish_record(self.path, record)
        self.record = record
