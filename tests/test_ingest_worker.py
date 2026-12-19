from datetime import datetime, timezone

import ingest_worker


class FakeRef:
    def __init__(self, state=None):
        self.state = dict(state or {})

    def get(self):
        return dict(self.state)

    def update(self, data):
        self.state.update(data)


class FakeDb:
    def __init__(self, state=None):
        self.ref = FakeRef(state)

    def reference(self, path):
        assert path == ingest_worker.STATE_PATH
        return self.ref


NOW = datetime(2026, 12, 8, 8, 0, tzinfo=timezone.utc)


def test_is_due_only_after_hour_and_once_a_day():
    assert ingest_worker.is_due({}, NOW, hour_utc=7)
    assert not ingest_worker.is_due({}, NOW.replace(hour=6), hour_utc=7)
    assert not ingest_worker.is_due({"last_run_date": "2026-12-08"}, NOW, hour_utc=7)
    assert ingest_worker.is_due({"last_run_date": "2026-12-07"}, NOW, hour_utc=7)


def test_run_once_runs_every_step_even_if_one_fails(monkeypatch):
    calls = []

    def boom():
        calls.append("bidbuy")
        raise RuntimeError("portal down")

    monkeypatch.setattr(ingest_worker, "HOUR_UTC", 7)
    monkeypatch.setattr(ingest_worker, "steps", lambda day: [
        ("bidbuy", boom), ("il_local", lambda: calls.append("il_local") or 0), ("pni_leads", lambda: 1)])
    db = FakeDb()
    assert ingest_worker.run_once(db, NOW)
    assert calls == ["bidbuy", "il_local"]
    steps = db.ref.state["steps"]
    assert steps["bidbuy"].startswith("error: portal down")
    assert steps["il_local"] == "ok" and steps["pni_leads"] == "exit_1"
    assert db.ref.state["last_run_date"] == "2026-12-08" and "finished_at" in db.ref.state
    assert not ingest_worker.run_once(db, NOW)


def test_steps_follow_enable_flags(monkeypatch):
    monkeypatch.setenv("BIDBUY_INGEST_ENABLED", "false")
    monkeypatch.setenv("IL_LOCAL_INGEST_ENABLED", "true")
    monkeypatch.setenv("PNI_LEADS_ENABLED", "false")
    assert [name for name, _ in ingest_worker.steps("2026-12-08")] == ["il_local"]


def test_progress_write_failure_does_not_skip_sources(monkeypatch):
    calls = []

    class FlakyRef(FakeRef):
        def update(self, data):
            if "steps" in data and data["steps"]:
                raise ConnectionError("firebase unavailable")
            super().update(data)

    db = FakeDb()
    db.ref = FlakyRef()
    monkeypatch.setattr(ingest_worker, "HOUR_UTC", 7)
    monkeypatch.setattr(ingest_worker, "steps", lambda day: [
        ("bidbuy", lambda: calls.append("bidbuy") or 0), ("il_local", lambda: calls.append("il_local") or 0)])
    assert ingest_worker.run_once(db, NOW)
    assert calls == ["bidbuy", "il_local"]
