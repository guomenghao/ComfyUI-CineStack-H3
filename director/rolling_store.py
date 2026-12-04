"""Durable per-segment references into immutable rolling output videos."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil

import folder_paths

from ..lib.managed_paths import resolve_under_root
from ..lib.video_ranges import compose_ranges
from .execution_mode import director_execution_mode, rolling_full_export
from .segment_cache import _cache_dir_or_none, _cache_root, first_pass_cache_fingerprint
from .audio_export import resolve_audio_mode
from .low_memory import _has_audio


def _read(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"滚动导出记录无法读取：{path}：{exc}") from exc


def _stamp(path):
    info = Path(path).stat()
    return {"size": info.st_size, "mtime_ns": info.st_mtime_ns}


def _clip_canvas(clips):
    return max(clip["width"] for clip in clips), max(clip["height"] for clip in clips)


def _output_path(value):
    root = Path(folder_paths.get_output_directory())
    return resolve_under_root(root / value, root)


def _read_entries(path):
    path = _output_path(path)
    if path is None:
        raise ValueError("滚动成片索引必须位于 ComfyUI 输出目录内。")
    if not path.exists():
        return {}
    payload = _read(path)
    if not isinstance(payload, dict) or payload.get("version") != 1 or not isinstance(payload.get("segments"), dict):
        raise ValueError("滚动成片索引格式无效；请指定已有完整 manifest 或使用新的缓存名。")
    return payload["segments"]


def _base_manifest(plan):
    return str((plan.raw.get("output") or {}).get("rollingBaseManifest") or "").strip()


def _unselected_stage_issues(plan, entries, selected, stage, *, compare_identity, pending_indices=frozenset()):
    for seg in plan.segments:
        if seg.index in selected or seg.index in pending_indices:
            continue
        number = seg.timeline_index + 1
        label = f"第 {number} 段"
        label_en = f"Shot {number}"
        stage_name = "一采" if stage == "first" else "最终"
        stage_name_en = "first-pass" if stage == "first" else "final"
        missing = {"code": "rolling_stage_missing", "segment": number, "stage": stage}
        mismatch = {**missing, "code": "rolling_stage_mismatch"}
        record = entries.get(str(seg.index), {})
        if not isinstance(record, dict):
            yield {**mismatch, "message": f"{label}：已有视频记录损坏",
                   "message_en": f"{label_en} has a damaged saved video record."}
            continue
        clip = record.get(stage)
        if not clip:
            yield {**missing, "message": f"{label}：缺少{stage_name}视频记录",
                   "message_en": f"{label_en} has no saved {stage_name_en} video."}
            continue
        if compare_identity:
            expected = first_pass_cache_fingerprint(seg, plan)
            stored = record.get("identity", {})
            if not isinstance(stored, dict):
                yield {**mismatch, "message": f"{label}：已有结果身份记录损坏",
                       "message_en": f"{label_en} has damaged identity metadata for its saved video."}
            else:
                diff = [k for k in sorted(set(expected) | set(stored)) if expected.get(k) != stored.get(k)]
                if diff:
                    yield {**mismatch, "message": f"{label}：已有结果身份不符（{', '.join(diff)}）",
                           "message_en": f"{label_en} has different saved settings ({', '.join(diff)})."}
        if record.get("audio_mode") != resolve_audio_mode(plan):
            yield {**mismatch, "message": f"{label}：音频模式已变化",
                   "message_en": f"{label_en} uses a different saved audio mode."}
        try:
            media = _output_path(clip["path"])
            if media is None or media.suffix.lower() != ".mp4":
                raise ValueError("旧视频必须为 ComfyUI 输出目录内的 MP4")
            if _stamp(media) != clip["stamp"]:
                yield {**mismatch, "message": f"{label}：视频文件被替换或修改",
                       "message_en": f"{label_en}'s saved video file has changed."}
            for key in ("start_frame", "frames", "width", "height"):
                if type(clip[key]) is not int or clip[key] < (0 if key == "start_frame" else 1):
                    raise ValueError(f"{key} 无效")
        except (OSError, KeyError, TypeError, ValueError) as exc:
            yield {**mismatch, "message": f"{label}：视频缺失或记录损坏（{exc}）",
                   "message_en": f"{label_en}'s saved video is missing or its record is damaged."}


def inspect_unselected_stages(node_id, plan):
    """Check known disk records without importing a manifest or reserving a store."""
    if not rolling_full_export(plan) or plan.run_indices is None:
        return None, frozenset(), []
    root = _cache_dir_or_none(node_id)
    entries = _read_entries(root / "rolling_videos.json") if root is not None else {}
    selected = plan.run_indices
    stage = "first" if director_execution_mode(plan) == "first_pass" else "final"
    # A legacy manifest can only provide slots missing from the index. Checking
    # those here would require knowing which exact clip the importer will use.
    pending = frozenset(seg.index for seg in plan.segments
                        if seg.index not in selected and str(seg.index) not in entries) if _base_manifest(plan) else frozenset()
    issues = list(_unselected_stage_issues(plan, entries, selected, stage,
                                          compare_identity=False, pending_indices=pending))
    return entries, pending, issues


class RollingStore:
    def __init__(self, plan, node_id):
        self.plan = plan
        root = _cache_root(node_id)
        if root is None:
            raise ValueError("滚动生成：无法打开成片索引目录。")
        self.path = root / "rolling_videos.json"
        self.selected = set(range(len(plan.segments))) if plan.run_indices is None else set(plan.run_indices)
        self.full = rolling_full_export(plan)
        self.stage = "first" if director_execution_mode(plan) == "first_pass" else "final"
        self.entries = _read_entries(self.path)
        self.imported = False
        source = _base_manifest(plan)
        if self.full and source and any(seg.index not in self.selected and str(seg.index) not in self.entries
                                        for seg in plan.segments):
            self._import_manifest(source)
        if self.full:
            pack = plan.refine or {}
            if director_execution_mode(plan) == "legacy" and pack.get("enabled") and pack.get("confirm_first_pass"):
                raise ValueError("尚未开始采样：滚动生成＋全部导出需要统一输出阶段。\n请在导演台时间轴上方的“分段工作台 → 执行方式”点击“仅一采”（生成并保存一采），或“仅二采”（使用匹配的一采缓存）。\n当前“跟随工作流”启用了“先确认一采”，可能混用两个阶段。没有一采缓存时，请先选择“仅一采”；无需关闭滚动生成。")
            self._validate_unselected()

    def _import_manifest(self, path):
        path = _output_path(path)
        if path is not None and path.is_dir():
            path = _output_path(path / "manifest.json")
        if path is None or path.suffix.lower() != ".json":
            raise ValueError("旧版 manifest 必须位于 ComfyUI 输出目录内。")
        payload = _read(path)
        if not isinstance(payload, dict) or payload.get("mode") != "rolling" or payload.get("status") != "completed":
            raise ValueError("已有结果必须是成功完成的滚动生成 manifest.json。")
        if float(payload.get("frame_rate", 0)) != float(self.plan.frame_rate):
            raise ValueError("已有结果帧率与当前时间轴不一致。")
        # Prefer a new full manifest; v2 selected-run manifests must cover all slots.
        full = payload.get("full_export")
        if full:
            rows = full["segments"]
        else:
            rows = payload.get("segments", [])
        numbers = [row.get("segment") for row in rows]
        if sorted(numbers) != list(range(1, len(self.plan.segments) + 1)):
            raise ValueError("已有 manifest 未覆盖当前完整时间轴，或段数/顺序不符。")
        for seg in self.plan.segments:
            if seg.index in self.selected or str(seg.index) in self.entries:
                continue  # An explicit base fills missing slots, never rolls back newer work.
            row = next(r for r in rows if r["segment"] == seg.timeline_index + 1)
            fp = first_pass_cache_fingerprint(seg, self.plan)
            if str(row.get("first_pass_seed")) != str(fp["seed"]):
                raise ValueError(f"第 {seg.timeline_index + 1} 段旧结果 seed 与当前不符。")
            record = {"identity": row.get("identity", fp), "audio_mode": resolve_audio_mode(self.plan),
                      "imported_from": str(path.resolve()),
                      "identity_origin": row.get("identity_origin", "manifest" if row.get("identity") else "user_selected_legacy_manifest")}
            for stage in ("first", "final", "face_pre"):
                info = row.get(stage)
                merged = payload.get("merged", {}).get(stage)
                if full:
                    merged = full.get("merged", {}).get(stage)
                if info and merged:
                    # Resolve beside the manifest first, supporting moved output folders.
                    name = Path(str(merged["path"]).replace("\\", "/")).name
                    candidate = _output_path(path.parent / name)
                    source = candidate if candidate is not None and candidate.is_file() else _output_path(merged["path"])
                    if source is not None and source.suffix.lower() == ".mp4" and source.is_file():
                        record[stage] = {**info, "path": str(source), "stamp": _stamp(source),
                                         "audio": _has_audio(source), "segment": seg.timeline_index + 1}
            self.entries[str(seg.index)] = record
        self.imported = True

    def _validate_unselected(self, *, after_sampling=False):
        problems = [issue["message"] for issue in _unselected_stage_issues(
            self.plan, self.entries, self.selected, self.stage, compare_identity=True,
        )]
        if problems:
            progress = "本轮选中段已生成，整片合并已停止" if after_sampling else "滚动全部导出已停止，未开始采样"
            raise ValueError(progress + "：\n" + "\n".join(problems)
                             + "\n可指定旧版完整输出的 manifest.json，或改为分段导出；不会自动补跑未选段。")

    def _publish_full_stage(self, run, stage, clips):
        name = "timeline_first_pass.mp4" if stage == "first" else "timeline_final.mp4"
        dest = run.root / name
        if len(self.selected) == len(self.plan.segments) and stage in run.merged:
            source = run.merged[stage]["path"]
            try:
                os.link(source, dest)
            except OSError:
                shutil.copy2(source, dest)
        else:
            compose_ranges(clips, dest, float(self.plan.frame_rate))
        return dest

    def commit(self, run):
        if self.full:
            self._validate_unselected(after_sampling=True)  # Detect files removed/replaced during sampling too.
        entries = {k: v for k, v in self.entries.items() if int(k) < len(self.plan.segments)}
        audio_flags = {}
        stage_canvases = {}
        for index, row in run.entries.items():
            seg = self.plan.segments[index]
            record = {"identity": first_pass_cache_fingerprint(seg, self.plan),
                      "audio_mode": resolve_audio_mode(self.plan), "identity_origin": "generated"}
            row["identity"] = record["identity"]
            for stage in ("first", "final", "face_pre"):
                if row.get(stage) and stage in run.merged:
                    path = str(Path(run.merged[stage]["path"]).resolve())
                    if path not in audio_flags:
                        audio_flags[path] = _has_audio(path)
                    record[stage] = {**row[stage], "path": path, "stamp": _stamp(path),
                                     "audio": audio_flags[path], "segment": seg.timeline_index + 1}
                    # A geometry-changing run has already padded the whole stage.
                    if stage not in stage_canvases:
                        stage_clips = [entry[stage] for entry in run.entries.values() if entry.get(stage)]
                        stage_canvases[stage] = _clip_canvas(stage_clips)
                    record[stage]["width"], record[stage]["height"] = stage_canvases[stage]
            # Replacing first pass invalidates that slot's old final stage too.
            entries[str(index)] = record
        notes = []
        if self.full:
            clips, rows, cursor = [], [], 0
            for seg in self.plan.segments:
                record = entries.get(str(seg.index), {})
                clip = record.get(self.stage)
                if not clip:
                    raise ValueError(f"滚动全部导出：第 {seg.timeline_index + 1} 段没有本轮要求的阶段，未混用一/二采。")
                source = _output_path(clip["path"])
                if source is None or source.suffix.lower() != ".mp4":
                    raise ValueError(f"滚动全部导出：第 {seg.timeline_index + 1} 段视频必须位于 ComfyUI 输出目录内。")
                clip = {**clip, "path": str(source)}
                clips.append(clip)
                rows.append({"segment": seg.timeline_index + 1, "index": seg.index,
                             "first_pass_seed": str(record["identity"]["seed"]), "identity": record["identity"],
                             "identity_origin": record.get("identity_origin", "generated"),
                             "reused": seg.index not in self.selected, "source": dict(clip),
                             self.stage: {"start_frame": cursor, "frames": clip["frames"]}})
                cursor += clip["frames"]
            width, height = _clip_canvas(clips)
            dest = self._publish_full_stage(run, self.stage, clips)
            for row in rows:
                row[self.stage].update(width=width, height=height)
            run.full_export = {"segments": rows, "frames": cursor,
                               "merged": {self.stage: {"path": str(dest), "complete": True}}}
            notes += [f"全部导出：新生成 {len(self.selected)} 段，复用 {len(rows) - len(self.selected)} 段，共 {cursor} 帧 → {dest}",
                      "未选段复用保存画面；不会重新采样或重算其接缝。替换段可能需要人工检查前后接点。"]
            # A final-stage full export may also expose its full first-pass comparison.
            # Never substitute a selected-only clip for a whole-timeline port.
            if self.stage == "final":
                first_clips = []
                missing = []
                for seg in self.plan.segments:
                    clip = entries.get(str(seg.index), {}).get("first")
                    try:
                        source = _output_path(clip["path"]) if clip else None
                        if source is None or source.suffix.lower() != ".mp4" or _stamp(source) != clip["stamp"]:
                            raise ValueError("缺少、已变更或不在 ComfyUI 输出目录内")
                        for key in ("start_frame", "frames", "width", "height"):
                            if type(clip[key]) is not int or clip[key] < (0 if key == "start_frame" else 1):
                                raise ValueError("范围无效")
                    except (OSError, KeyError, TypeError, ValueError):
                        missing.append(str(seg.timeline_index + 1))
                    else:
                        first_clips.append({**clip, "path": str(source)})
                if missing:
                    reason = "一采全片缺少有效视频记录：第 " + "、".join(missing) + " 段；未重新生成这些段。"
                    run.full_export["unavailable"] = {"first": reason}
                    notes.append(reason)
                else:
                    first_dest = self._publish_full_stage(run, "first", first_clips)
                    width, height = _clip_canvas(first_clips)
                    position = 0
                    for row, clip in zip(rows, first_clips):
                        row["first"] = {"start_frame": position, "frames": clip["frames"],
                                        "width": width, "height": height}
                        position += clip["frames"]
                    run.full_export["merged"]["first"] = {"path": str(first_dest), "complete": True}
                    notes.append(f"一采完整对比视频（复用已保存结果）：{first_dest}")
            if any(entries[str(seg.index)].get("identity_origin") == "user_selected_legacy_manifest" for seg in self.plan.segments):
                notes.append("旧 manifest 由用户显式指定；旧版缺少完整参数身份，请确认段序与素材版本。")
        staging = self.path.with_suffix(".tmp")
        staging.write_text(json.dumps({"version": 1, "segments": entries}, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(staging, self.path)
        return notes
