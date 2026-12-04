"""Finish Director outputs after sampling, continuity and cache writes."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import torch

from .export_handoff import merged_segment_views


@dataclass
class DeliveryFrames:
    """Frame references for one output stage during sampling and delivery."""

    selected: list[torch.Tensor]
    timeline: list[torch.Tensor]
    completed: dict[int, torch.Tensor]


def finish_file_delivery(run, *, is_rolling, run_indices, frame_counts, final, first,
                         held_for_confirmation, reports, observe, on_complete):
    """Finalize files only after the executor has released the working set."""
    observe("merge_before")
    reports.extend(run.finish())
    observe("merge_after")
    on_complete()
    if is_rolling and run.full_export:
        counts = [row[run.store.stage]["frames"] for row in run.full_export["segments"]]
    else:
        counts = [frame_counts[index] for index in run_indices]
    poster = torch.full((1, 2, 2, 3), 0.5)
    return (poster, final, [], "\n".join(reports), counts, poster, first,
            held_for_confirmation, None, [])


def finish_image_delivery(plan, *, final, first, face_pre, timeline_segments, run_indices,
                          frame_counts, completed_audio, selected_audio, export_segments_mode,
                          export_pre_face_refine, held_for_confirmation, reports, merged_outputs,
                          concat, observe):
    """Assemble the legacy IMAGE/AUDIO result without retaining duplicate movies."""
    observe("merge_before")
    final_source = final.timeline or final.selected
    first_source = first.timeline or first.selected
    face_source = face_pre.timeline or face_pre.selected
    segments = timeline_segments if final.timeline else [plan.segments[i] for i in run_indices]

    # Continuity may have trimmed a predecessor after it was appended to the timeline.
    for pos, seg in enumerate(segments):
        patched = final.completed.get(seg.index)
        if patched is not None:
            final_source[pos] = patched
        for stage, source in ((first, first_source), (face_pre, face_source)):
            patched = stage.completed.get(seg.index)
            if patched is not None and pos < len(source):
                source[pos] = patched

    audio_by_slot: list[dict[str, Any]] = []
    missing_audio: list[int] = []
    for seg in segments:
        audio = completed_audio.get(seg.index)
        if isinstance(audio, dict) and audio.get("waveform") is not None:
            audio_by_slot.append(audio)
        else:
            audio_by_slot.append({})
            missing_audio.append(seg.index + 1)
    if missing_audio and plan.export_mode == "all":
        reports.append(
            "Audio cache missing for segment(s) "
            f"{missing_audio} — those slots are silent in the merge. "
            "Re-run them once (or run all) to refresh audio cache."
        )

    if plan.export_mode == "all" and final.timeline:
        selected_audio[:] = audio_by_slot
        counts = [int(chunk.shape[0]) for chunk in final_source]
    else:
        # Per-segment export keeps the selected run order and true clip lengths.
        selected_audio[:] = [
            completed_audio.get(index) or (selected_audio[pos] if pos < len(selected_audio) else {})
            for pos, index in enumerate(run_indices)
        ]
        counts = [
            int(frame_counts.get(index) or (final.selected[pos].shape[0] if pos < len(final.selected) else 0))
            for pos, index in enumerate(run_indices)
        ]

    face_video = None
    if export_segments_mode:
        final_video = final.selected[-1] if final.selected else torch.full((1, 1, 1, 3), 0.5)
        first_video = first.selected[-1] if first.selected else final_video
        if export_pre_face_refine:
            face_video = face_pre.selected[-1] if face_pre.selected else final_video
        reports.append(
            "Export mode: segments — released prior-segment pixels after mp4 "
            "and continuity pin (no full-timeline concat)."
        )
    else:
        def merge(source, label):
            observe("merge_output_before", current={"sources": source}, output_stage=label)
            result = concat(source, segments, plan, observe=observe, output_stage=label)
            merged_outputs[label] = result
            observe("merge_output_after", output_stage=label)
            return result

        def merge_if_distinct(source, label):
            if len(source) == len(final_source) and all(a is b for a, b in zip(source, final_source)):
                return final_video
            return merge(source, label)

        final_video = merge(final_source, "final")
        first_source = first_source or list(final.selected)
        first_video = merge_if_distinct(first_source, "first")
        if export_pre_face_refine:
            face_source = face_source or list(final_source)
            face_video = merge_if_distinct(face_source, "face_pre")

        # Replace the borrowed lists in-place so diagnostics also release the original frames.
        final.selected[:] = merged_segment_views(final_source, final_video, final.selected)
        first.selected[:] = merged_segment_views(first_source, first_video, first.selected)
        if export_pre_face_refine:
            face_pre.selected[:] = merged_segment_views(face_source, face_video, face_pre.selected)

    if not export_pre_face_refine:
        face_pre.selected.clear()
    if not export_segments_mode:
        for stage in (final, first, face_pre):
            stage.completed.clear()
            stage.timeline.clear()
        observe("export_frame_handoff_after")

    observe("merge_after", current={"outputs": (final_video, first_video, face_video)})
    return (final_video, final.selected, selected_audio, "\n".join(reports), counts, first_video,
            first.selected, held_for_confirmation, face_video, face_pre.selected)
