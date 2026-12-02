from __future__ import annotations

import hashlib
import json
from typing import Any, Optional, Tuple


def compute_query_hash(search_request: dict, manifest_fingerprint: Optional[str] = None) -> str:
    payload = dict(search_request or {})
    payload.pop("initial_cursor", None)
    payload.pop("query_hash", None)
    if manifest_fingerprint is not None:
        payload["manifest_fingerprint"] = str(manifest_fingerprint)
    canonical = json.dumps(payload, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _safe_checkpoint(resume_repo: Any, query_hash: str) -> Optional[dict[str, Any]]:
    if resume_repo is None or not hasattr(resume_repo, "get_checkpoint"):
        return None
    checkpoint = resume_repo.get_checkpoint(query_hash)
    if not isinstance(checkpoint, dict):
        return None
    raw_since = checkpoint.get("since")
    if not isinstance(raw_since, str) or not raw_since.strip():
        return None
    # A checkpoint of version 2 belongs to `load_search_progress`; its cursor column is not a cursor of X.
    if _decode_v2(checkpoint.get("cursor")) is not None:
        return None
    since = raw_since.strip()
    cursor = checkpoint.get("cursor")
    if cursor is not None and not isinstance(cursor, str):
        cursor = str(cursor)
    return {
        "since": since,
        "cursor": cursor,
    }


def _resume_from_checkpoint(
    resume_repo: Any,
    query_hash: str,
) -> Optional[Tuple[str, Optional[str]]]:
    try:
        checkpoint = _safe_checkpoint(resume_repo, query_hash)
    except Exception:
        return None
    if checkpoint is None:
        return None
    return checkpoint["since"], checkpoint["cursor"]


def resolve_resume_start(
    mode: str,
    csv_path: Optional[str],
    requested_since: str,
    resume_repo,
    query_hash: str,
) -> Tuple[str, Optional[str]]:
    checkpoint_result = _resume_from_checkpoint(resume_repo, query_hash)
    if checkpoint_result is None:
        return requested_since, None
    return checkpoint_result


# A checkpoint of this version holds every open interval of a search with its cursor, in the `cursor` column as JSON.
# An older checkpoint holds one plain cursor for the whole query.
CHECKPOINT_VERSION = 2


def _decode_v2(cursor: Any) -> Optional[dict[str, Any]]:
    if not isinstance(cursor, str) or not cursor.startswith("{"):
        return None
    try:
        payload = json.loads(cursor)
    except ValueError:
        return None
    if isinstance(payload, dict) and payload.get("v") == CHECKPOINT_VERSION:
        return payload
    return None


class SearchProgress:
    """The open intervals of a search and the cursor of each, saved after each page.

    A search runs several intervals in parallel. One cursor for the whole query, which each interval overwrote,
    lost the progress of every other interval, and a resume never planned the first intervals again.
    """

    def __init__(self, repo: Any, query_hash: str, since: str, until: str) -> None:
        self._repo = repo
        self._query_hash = query_hash
        self._since = since
        self._until = until
        self._open: dict[str, dict[str, Any]] = {}

    @staticmethod
    def key(task: dict[str, Any]) -> str:
        query = task.get("query") or {}
        return f"{query.get('since')}|{query.get('until')}"

    def add(self, tasks: list[dict[str, Any]]) -> None:
        for task in tasks:
            query = task.get("query") or {}
            self._open[self.key(task)] = {
                "since": query.get("since"),
                "until": query.get("until"),
                "cursor": query.get("cursor"),
            }

    def advance(self, task: dict[str, Any], cursor: Optional[str]) -> None:
        entry = self._open.get(self.key(task))
        if entry is not None:
            entry["cursor"] = cursor

    def finish(self, task: dict[str, Any]) -> None:
        self._open.pop(self.key(task), None)

    def open_intervals(self) -> list[dict[str, Any]]:
        return [dict(entry) for entry in self._open.values()]

    def save(self) -> None:
        if self._repo is None or not hasattr(self._repo, "save_checkpoint"):
            return
        payload = {"v": CHECKPOINT_VERSION, "intervals": self.open_intervals()}
        try:
            self._repo.save_checkpoint(
                self._query_hash, json.dumps(payload, separators=(",", ":")), self._since, self._until
            )
        except Exception:
            pass


def load_search_progress(resume_repo: Any, query_hash: str) -> Optional[dict[str, Any]]:
    """The bounds and the open intervals of an interrupted search, or None for no checkpoint of this version."""
    if resume_repo is None or not hasattr(resume_repo, "get_checkpoint"):
        return None
    try:
        checkpoint = resume_repo.get_checkpoint(query_hash)
    except Exception:
        return None
    if not isinstance(checkpoint, dict):
        return None
    payload = _decode_v2(checkpoint.get("cursor"))
    if payload is None:
        return None
    intervals = [i for i in payload.get("intervals") or [] if isinstance(i, dict) and i.get("since") and i.get("until")]
    return {"since": checkpoint.get("since"), "until": checkpoint.get("until"), "intervals": intervals}


def load_target_cursors(resume_repo: Any, key: str) -> dict[str, str]:
    """The cursor of each unfinished profile of an interrupted timeline or follower run."""
    if resume_repo is None or not hasattr(resume_repo, "get_checkpoint"):
        return {}
    try:
        checkpoint = resume_repo.get_checkpoint(key)
    except Exception:
        return {}
    payload = _decode_v2((checkpoint or {}).get("cursor"))
    cursors = (payload or {}).get("cursors")
    return {str(k): str(v) for k, v in cursors.items() if v} if isinstance(cursors, dict) else {}


def save_target_cursors(resume_repo: Any, key: str, cursors: dict[str, str]) -> None:
    """Keep the cursors of the unfinished profiles, or delete the checkpoint when every profile finished."""
    if resume_repo is None:
        return
    try:
        if cursors:
            payload = {"v": CHECKPOINT_VERSION, "cursors": dict(cursors)}
            resume_repo.save_checkpoint(key, json.dumps(payload, separators=(",", ":")), "", "")
        elif hasattr(resume_repo, "clear_checkpoint"):
            resume_repo.clear_checkpoint(key)
    except Exception:
        pass
