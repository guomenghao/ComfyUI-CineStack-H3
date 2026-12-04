"""Read the metadata available before an ordinary Director submission."""
from __future__ import annotations

from .execution_mode import director_execution_mode, rolling_full_export
from .junctions import inspect_required_boundaries
from .rolling_store import inspect_unselected_stages


def inspect_submit_preflight(node_id, plan):
    """Report definite missing dependencies while leaving execution checks authoritative."""
    external = plan.raw.get("externalGroups")
    if (getattr(plan, "external_groups_witness", None)
            or (isinstance(external, dict) and external.get("active"))):
        return {"status": "unverified", "issues": [{
            "code": "external_unverified", "message": "外接素材组的完整接线和素材将在执行前核验。",
            "message_en": "The connected groups and their media will be verified before sampling.",
        }]}

    mode = director_execution_mode(plan)
    if (mode == "legacy" and rolling_full_export(plan)
            and (plan.refine or {}).get("enabled") and (plan.refine or {}).get("confirm_first_pass")):
        return {"status": "unverified", "issues": []}

    try:
        entries, pending, issues = inspect_unselected_stages(node_id, plan)
    except (OSError, ValueError) as exc:
        return {"status": "blocked", "issues": [{
            "code": "rolling_index_invalid", "message": str(exc),
            "message_en": "The saved rolling video index could not be read or validated.",
        }]}
    if mode == "first_pass":
        issues.extend(inspect_required_boundaries(node_id, plan, entries=entries, pending_indices=pending))

    if issues:
        return {"status": "blocked", "issues": issues}
    if pending:
        return {"status": "unverified", "issues": [{
            "code": "manifest_unverified", "message": "将通过指定的旧版完整结果检查缺少索引的段。",
            "message_en": "The supplied legacy manifest will be checked for shots without index records.",
        }]}
    if mode == "legacy" and plan.run_indices is not None and plan.continuity_enabled:
        return {"status": "unverified", "issues": [{
            "code": "legacy_unverified", "message": "沿用工作流时，邻段引导在确定实际执行阶段后核验。",
            "message_en": "Neighbour guides will be checked after the workflow determines the sampling stage.",
        }]}
    return {"status": "ready", "issues": []}
