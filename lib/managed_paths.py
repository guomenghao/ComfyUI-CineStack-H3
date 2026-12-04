"""Resolve existing or planned paths against a configured ComfyUI directory."""

from pathlib import Path


def resolve_under_root(path, root) -> Path | None:
    """Return the resolved path only when it stays inside the resolved root."""
    try:
        candidate = Path(path).resolve()
        directory = Path(root).resolve()
    except (OSError, RuntimeError, TypeError, ValueError):
        return None
    return candidate if candidate.is_relative_to(directory) else None
