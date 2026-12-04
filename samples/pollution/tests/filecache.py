"""Tiny file-cache stand-in for the "CI read a stale cache" sample.

The watched file is ``cache/ci_cache.json`` as a path *relative to the
process working directory*.  The minimizer runner starts every attempt in a
fresh temporary working directory and ``chdir``'s into it, so all reads and
writes here land in that attempt's own workdir and the checkpoint tracer can
attribute each change to the case/fixture that performed it.

Only the standard library is used so the sample also runs under
``python -I`` (isolated mode) in the subprocess runner.
"""
from __future__ import annotations

import json
from pathlib import Path

# This is exactly the relative path suggested by the web "load sample"
# button and the value users can type into the watch-file field.
CACHE_REL = Path("cache") / "ci_cache.json"


def cache_path() -> Path:
    """Return the watched cache path (relative to the current workdir)."""
    return CACHE_REL


def load_cache() -> dict | None:
    """Return the cached payload, or ``None`` when the cache file is absent."""
    if not CACHE_REL.is_file():
        return None
    return json.loads(CACHE_REL.read_text(encoding="utf-8"))


def save_cache(payload: dict) -> None:
    """Persist ``payload`` as pretty JSON via an atomic replace."""
    CACHE_REL.parent.mkdir(parents=True, exist_ok=True)
    tmp = CACHE_REL.with_name(CACHE_REL.name + ".tmp")
    tmp.write_text(
        json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    tmp.replace(CACHE_REL)


def delete_cache() -> None:
    """Remove the cache file if it exists (used by the cleanup demo case)."""
    try:
        CACHE_REL.unlink()
    except FileNotFoundError:
        pass
