"""Read-only: count/list documents tagged translation_status == "en_only_pending" (English-only mode output).

Run: python -m scripts.list_en_only_pending [--batch <en_only_batch>] [--list N]
Writes/deletes NOTHING. Counts per collection (and per batch); --list prints up to N doc ids per collection.
"""

from __future__ import annotations

import argparse
from collections import Counter
from typing import Any, Dict, Iterable, Optional

from core.english_only import BATCH_FIELD, TAG_FIELD, TAG_PENDING
from core.question_types import ALL_QUESTION_COLLECTIONS


def pending_query(db: Any, collection: str, batch: Optional[str] = None) -> Any:
    query = db.collection(collection).where(TAG_FIELD, "==", TAG_PENDING)
    return query.where(BATCH_FIELD, "==", batch) if batch else query


def summarize(db: Any, collections: Iterable[str] = ALL_QUESTION_COLLECTIONS, batch: Optional[str] = None, list_ids: int = 0) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    for collection in collections:
        batches: Counter = Counter()
        ids = []
        for snap in pending_query(db, collection, batch).select([BATCH_FIELD]).stream():
            batches[(snap.to_dict() or {}).get(BATCH_FIELD)] += 1
            if len(ids) < list_ids:
                ids.append(snap.id)
        result[collection] = {"pending": sum(batches.values()), "by_batch": dict(batches), "ids": ids}
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batch", help="only this en_only_batch value")
    parser.add_argument("--list", type=int, default=0, metavar="N", help="also print up to N doc ids per collection")
    args = parser.parse_args()
    from database.db_manager import init_firebase

    summary = summarize(init_firebase(), batch=args.batch, list_ids=args.list)
    for collection, info in summary.items():
        print(f"{collection}: {info['pending']} pending  by_batch={info['by_batch']}")
        for doc_id in info["ids"]:
            print(f"  {doc_id}")
    print(f"TOTAL pending: {sum(i['pending'] for i in summary.values())}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
