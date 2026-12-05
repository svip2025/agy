"""Atomic JSON state load/save with a .bak fallback.

Used by daemon.save/load and planner.write_state_merge so a crash or
kill -9 cannot truncate state.json (protections / invalidated_structures).
A truncated or missing main file is recovered from the last successful
write's .bak. If both files are unreadable, loading raises — it never
invents an empty state.
"""
from __future__ import annotations

import json
import os
from typing import Callable

from bot.paths import ensure_parent

LogFn = Callable[[str], None]


class StateCorruptError(ValueError):
    """Both state.json and its .bak are missing or invalid."""


def bak_path(path: str) -> str:
    return path + ".bak"


def tmp_path(path: str) -> str:
    return f"{path}.{os.getpid()}.tmp"


def _log(msg: str, log: LogFn | None) -> None:
    if log:
        log(msg)


def _require_object(data, source: str) -> dict:
    if not isinstance(data, dict):
        raise ValueError(f"{source} is not a JSON object")
    return data


def read_state_file(path: str) -> dict:
    """Read one state file; raise if missing, invalid JSON, or not an object."""
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    return _require_object(data, os.path.basename(path))


def _atomic_write(path: str, data: dict) -> None:
    """Write data to path via a sibling .tmp + fsync + os.replace. Does not touch .bak."""
    data = _require_object(data, "state")
    ensure_parent(path)
    tmp = tmp_path(path)
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1, ensure_ascii=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def save_state(path: str, data: dict, log: LogFn | None = None) -> None:
    """Atomically write the main state file, then refresh path.bak.

    The live file is never truncated in place. The backup is replaced only
    after the main file has been successfully replaced, and itself uses
    tmp+os.replace so a failed bak write leaves the previous bak intact.
    A bak-only failure is logged and does not raise: the main write already
    landed.
    """
    _atomic_write(path, data)
    try:
        _atomic_write(bak_path(path), data)
    except OSError as ex:
        _log(
            f"state bak write failed after successful main write: {type(ex).__name__}: {ex}"[:240],
            log,
        )


def _repair_main(path: str, data: dict, log: LogFn | None = None) -> None:
    """Write recovered data back to the main path without changing bak."""
    try:
        _atomic_write(path, data)
    except OSError as ex:
        _log(f"state repair write failed: {type(ex).__name__}: {ex}"[:200], log)


def load_state(path: str, log: LogFn | None = None) -> dict:
    """Load state.json, falling back to state.json.bak if the main file is bad.

    If both are missing or invalid, raise StateCorruptError. Never returns {}.
    """
    main_err: Exception | None = None
    try:
        return read_state_file(path)
    except FileNotFoundError as ex:
        main_err = ex
        _log(f"state missing: {os.path.basename(path)}; trying bak", log)
    except (json.JSONDecodeError, ValueError, OSError) as ex:
        main_err = ex
        _log(f"state unreadable ({type(ex).__name__}: {ex}); trying bak"[:240], log)

    bak = bak_path(path)
    try:
        data = read_state_file(bak)
    except FileNotFoundError as ex:
        raise StateCorruptError(
            f"{os.path.basename(path)} is missing or invalid and {os.path.basename(bak)} is missing; "
            "refusing to invent empty state (would drop protections)"
        ) from (main_err or ex)
    except (json.JSONDecodeError, ValueError, OSError) as ex:
        raise StateCorruptError(
            f"{os.path.basename(path)} is missing or invalid and {os.path.basename(bak)} is unreadable "
            f"({type(ex).__name__}: {ex}); refusing to invent empty state (would drop protections)"
        ) from (main_err or ex)

    _log(f"recovered state from {os.path.basename(bak)}", log)
    _repair_main(path, data, log=log)
    return data
