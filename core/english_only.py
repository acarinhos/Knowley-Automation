"""Temporary English-only generation mode (TRANSLATION_ENGLISH_ONLY=1; default OFF).

While on: questions are generated in English only (no translation call of any kind) and every written document is
tagged so it can be found and translated later:

    translation_status = "en_only_pending"     (query: where translation_status == "en_only_pending")
    en_only_batch      = "<UTC run start, e.g. 2026-11-22T14:03:07Z>"   (one value per process, or ENGLISH_ONLY_BATCH)

Whoever translates a tagged document later should set translation_status to "translated" (the tag then stops matching).
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any, MutableMapping, Optional

TAG_FIELD = "translation_status"
TAG_PENDING = "en_only_pending"
TAG_DONE = "translated"
BATCH_FIELD = "en_only_batch"
_FALSE = {"", "0", "false", "no", "off"}
_batch: Optional[str] = None


def english_only_enabled() -> bool:
    return os.getenv("TRANSLATION_ENGLISH_ONLY", "").strip().casefold() not in _FALSE


def batch_id() -> str:
    global _batch
    override = os.getenv("ENGLISH_ONLY_BATCH", "").strip()
    if override:
        return override
    if _batch is None:
        _batch = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return _batch


def tag_document(doc: MutableMapping[str, Any]) -> MutableMapping[str, Any]:
    """No-op when the mode is off. Tags the document (and its nested payload copy) in place."""
    if not english_only_enabled():
        return doc
    batch = batch_id()
    for target in (doc, doc.get("payload")):
        if isinstance(target, MutableMapping):
            target[TAG_FIELD], target[BATCH_FIELD] = TAG_PENDING, batch
    return doc
