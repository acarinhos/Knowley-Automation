"""python -m ap_engine --course ap_biology --count 10 [--seed N] [--save]  (see README.md)"""
import argparse
import json

from . import taxonomy as tx
from .config import FIRESTORE_COLLECTION, WRITES_ENV


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="ap_engine", description=__doc__)
    ap.add_argument("--course", choices=[*tx.COURSE_SLUGS, "all"], help="AP course slug (or all)")
    ap.add_argument("--count", type=int, default=10, choices=range(1, tx.ORDER_RANGE[1] + 1), metavar=f"1-{tx.ORDER_RANGE[1]}", help="questions per course (max = order_in_set limit)")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--providers", help="comma-separated provider order, e.g. gemini,groq")
    ap.add_argument("--save", action="store_true", help=f"write to Firestore collection {FIRESTORE_COLLECTION!r} (also needs {WRITES_ENV}=1)")
    ap.add_argument("--dry-run", action="store_true", help="explicit dry run (the default): nothing is written; cannot be combined with --save")
    ap.add_argument("--report", action="store_true", help="read-only coverage report (Firestore if configured, else local outputs), then exit")
    ap.add_argument("--json", action="store_true", help="with --report: JSON output")
    ap.add_argument("--local", action="store_true", help="with --report: never touch Firestore")
    ap.add_argument("--list-courses", action="store_true", help="print courses with units and approximate weights, then exit")
    ap.add_argument("--validate", action="store_true", help="validate all course blueprints, then exit")
    ap.add_argument("--fields-doc", action="store_true", help="regenerate ap_engine/docs/AP_DATA_FIELDS.md/.csv, then exit")
    a = ap.parse_args(argv)
    if a.dry_run and a.save:
        ap.error("--dry-run and --save are mutually exclusive")
    if a.validate:
        from .blueprint.model import validate_all
        print(f"OK: {len(validate_all())} course blueprints valid")
        return 0
    if a.report:
        from . import report
        print(report.run(a.course, a.json, a.local))
        return 0
    if a.list_courses:
        for s in tx.COURSE_SLUGS:
            c = tx.course(s)
            print(f"{s}: {c['name']} ({len(c['units'])} units, calculator={c['calculator']['policy']})")
            for u in c["units"]:
                print(f"    {u['number']}. {u['title']} ~{u['weight']}%")
        return 0
    if a.fields_doc:
        from pathlib import Path
        for p in tx.fields_doc_files(Path(__file__).parent / "docs"):
            print(p)
        return 0
    if not a.course:
        ap.error("--course is required")
    from .pipeline import run_session
    prov = a.providers.split(",") if a.providers else None
    for c in (tx.COURSE_SLUGS if a.course == "all" else [a.course]):
        r = run_session(c, a.count, a.seed, prov, a.workers, a.save)
        print(json.dumps({"course": c, "accepted": len(r["accepted"]), "rejected": len(r["rejected"]), "saved": r["saved"], "file": r["file"], "key_longest": r["key_longest"]}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
