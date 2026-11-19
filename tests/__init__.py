"""Test suite. The dedup ledger is off by default here so existing tests (same fake question every run) never touch the real local ledger file."""
import os

os.environ.setdefault("DEDUP_ENABLED", "0")
