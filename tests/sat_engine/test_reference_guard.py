import pytest

from sat_engine import __main__ as cli
from sat_engine.pipeline import originality as o


def _boom(*a, **k):
    raise AssertionError("LLM/session must not run")


def test_empty_refs_abort_before_run(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(o, "_cache", None)
    monkeypatch.setenv("SAT_REFERENCE_DIR", str(tmp_path / "missing"))
    monkeypatch.setattr(cli, "run_session", _boom)
    assert cli.main(["--seed", "1", "--section", "rw"]) == 1
    out = capsys.readouterr().out
    assert "ABORT" in out and str(tmp_path / "missing") in out


def test_save_refused_without_refs(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(o, "_cache", [])
    monkeypatch.setenv("SAT_REFERENCE_DIR", str(tmp_path))
    assert cli.main(["--backfill-taxonomy", "--plan-in", str(tmp_path / "p.json"), "--save"]) == 1
    assert "ABORT" in capsys.readouterr().out


def test_flag_proceeds_with_warning(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(o, "_cache", [])
    monkeypatch.setattr(cli, "run_session", lambda *a, **k: {"sections": {}, "failures": [], "ok": True, "session_id": "s", "store": {}, "originality_references": 0})
    assert cli.main(["--seed", "1", "--section", "rw", "--allow-no-references"]) == 0
    out = capsys.readouterr().out
    assert "WARNING" in out and "originality_references: 0" in out


def test_env_override_counts_pages(monkeypatch, tmp_path):
    d = tmp_path / "src"
    d.mkdir()
    (d / "page_1.txt").write_text("alpha beta gamma delta epsilon zeta", encoding="utf-8")
    monkeypatch.setattr(o, "_cache", None)
    monkeypatch.setenv("SAT_REFERENCE_DIR", str(tmp_path))
    assert o.require_references() == 1
    monkeypatch.setattr(o, "_cache", None)
    monkeypatch.setenv("SAT_REFERENCE_DIR", str(tmp_path / "none"))
    with pytest.raises(o.NoReferencesError):
        o.require_references()
    assert o.require_references(allow_none=True) == 0
