import pytest

from sat_engine.pipeline import originality


@pytest.fixture(autouse=True)
def _fake_reference_page(monkeypatch):
    """Hermetic: the gitignored reference folder may not exist; give the gate one unrelated page (tests that need 0 override _cache)."""
    monkeypatch.delenv("SAT_REFERENCE_DIR", raising=False)
    monkeypatch.setattr(originality, "_cache", [{("zzq", "zzq", "zzq", "zzq", "zzq")}])
