import pathlib

import pytest

from ap_engine import config, store

from .helpers import q


class Doc:
    def __init__(self, d, k): self.d, self.k = d, k
    @property
    def exists(self): return self.k in self.d
    def get(self): return self
    def set(self, v): self.d[self.k] = v


class Col:
    def __init__(self, d): self.d = d
    def document(self, k): return Doc(self.d, k)


class DB:
    def __init__(self): self.data, self.names = {}, []
    def collection(self, n): self.names.append(n); return Col(self.data)


def test_collection_and_flag_names():
    assert config.FIRESTORE_COLLECTION == "ap_questions" and config.WRITES_ENV == "AP_GENERATION_WRITES_ENABLED"
    assert config.WRITES_ENV != "KNOWLEY_GENERATION_WRITES_ENABLED"


def test_dry_run_default_and_sat_flag_ignored(monkeypatch):
    monkeypatch.setenv("KNOWLEY_GENERATION_WRITES_ENABLED", "1")
    monkeypatch.setenv(config.WRITES_ENV, "1")
    db = DB()
    assert store.save_questions([q()], db=db)["written"] == 0 and not db.data  # dry_run is the default
    monkeypatch.delenv(config.WRITES_ENV)
    assert store.save_questions([q()], dry_run=False, db=db)["written"] == 0 and not db.data  # the SAT flag alone is not enough


def test_write_and_dedupe(monkeypatch):
    monkeypatch.setenv(config.WRITES_ENV, "true")
    db = DB()
    r = store.save_questions([q(), q("  what drove the change?  ")], dry_run=False, session_id="s", db=db)
    assert (r["written"], r["skipped"]) == (1, 1)
    doc = list(db.data.values())[0]
    assert db.names == ["ap_questions"] and doc["session_id"] == "s" and doc["exam"] == "AP"


@pytest.mark.parametrize("name", ["generated_sat_questions", "questions", "other"])
def test_collection_guard(name):
    with pytest.raises(ValueError):
        store.save_questions([q()], collection=name)


@pytest.mark.expects_block
def test_real_firestore_blocked_by_safety_net(monkeypatch):
    monkeypatch.setenv("FIREBASE_CREDENTIALS_PATH", "x.json")
    with pytest.raises(RuntimeError):
        store.get_db()


def test_no_sat_dependency():
    for p in pathlib.Path(store.__file__).parent.rglob("*.py"):
        t = p.read_text(encoding="utf-8")
        assert "import sat_engine" not in t and "from sat_engine" not in t, p
        assert "generated_sat_questions" not in t.replace('FORBIDDEN_COLLECTIONS = ("generated_sat_questions"', "") or p.name == "config.py", p
