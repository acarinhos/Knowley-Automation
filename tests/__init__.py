"""Test suite. The dedup ledger is off by default (same fake question every run); even when DEDUP_ENABLED=1 is forced,
the ledger file lives in a temp dir that is removed at exit, never in data/."""
import atexit
import os
import shutil
import tempfile

os.environ.setdefault("DEDUP_ENABLED", "0")
# Quarantine gate off by default (many fixtures are partial docs); its own tests switch it on explicitly.
os.environ.setdefault("QUARANTINE_ENABLED", "0")
if "DEDUP_LEDGER_PATH" not in os.environ:
    _tmp = tempfile.mkdtemp(prefix="knowley_test_ledger_")
    os.environ["DEDUP_LEDGER_PATH"] = os.path.join(_tmp, "question_ledger.jsonl")
    atexit.register(shutil.rmtree, _tmp, True)
