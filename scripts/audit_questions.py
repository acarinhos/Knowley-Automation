"""Read-only audit: run the quarantine gate over existing documents. Writes/deletes NOTHING.

Run: python -m scripts.audit_questions [--collection questions] [--limit 500]
Reads at most --limit documents (hard cap 2000) and reports the severe/soft rates and the reasons.
"""

from __future__ import annotations

import argparse
import time
from collections import Counter
from typing import Any, Dict, Iterable, Tuple

from core.question_gate import SEVERE, validate_question
from core.question_types import ALL_QUESTION_COLLECTIONS, COLLECTION_BY_TYPE

MAX_LIMIT = 2000
DEFAULT_LIMIT = 500


def audit_docs(docs: Iterable[Tuple[str, Dict[str, Any]]], collection: str) -> Dict[str, Any]:
    default_type = next((t for t, c in COLLECTION_BY_TYPE.items() if c == collection), "multiple_choice")
    severe, soft, examples = Counter(), Counter(), {}
    total = bad_docs = soft_docs = 0
    started = time.perf_counter()
    for doc_id, data in docs:
        total += 1
        ok, issues = validate_question(data, data.get("question_type") or default_type)
        bad_docs += not ok
        soft_docs += any(i.severity != SEVERE for i in issues)
        for i in issues:
            (severe if i.severity == SEVERE else soft)[i.code] += 1
            examples.setdefault(i.code, f"{doc_id[:12]}: {i.detail}")
    elapsed = time.perf_counter() - started
    return {
        "collection": collection, "checked": total, "severe_docs": bad_docs, "soft_docs": soft_docs,
        "severe_rate": round(bad_docs / total, 4) if total else 0.0,
        "severe_by_code": dict(severe.most_common()), "soft_by_code": dict(soft.most_common()),
        "examples": examples, "ms_per_question": round(elapsed / total * 1000, 3) if total else 0.0,
    }


def main(argv: Any = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collection", default="questions", choices=sorted(ALL_QUESTION_COLLECTIONS))
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    args = parser.parse_args(argv)
    limit = max(1, min(args.limit, MAX_LIMIT))

    from database.db_manager import init_firebase

    db = init_firebase()
    docs = ((d.id, d.to_dict() or {}) for d in db.collection(args.collection).limit(limit).stream())  # read-only
    report = audit_docs(docs, args.collection)
    print(f"collection={report['collection']} checked={report['checked']} severe_docs={report['severe_docs']} "
          f"({report['severe_rate']:.1%}) soft_docs={report['soft_docs']} {report['ms_per_question']} ms/question")
    for title, key in (("SEVERE", "severe_by_code"), ("SOFT", "soft_by_code")):
        for code, n in report[key].items():
            print(f"  {title} {code}: {n}  e.g. {report['examples'].get(code)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
