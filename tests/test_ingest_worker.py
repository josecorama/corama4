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


def test_slice_batch_covers_all_rows_without_overlap():
    from datetime import date, timedelta
    import il_local_sync as L

    rows = [{"Code": f"U-{i}", "bids_url": f"https://example.gov/{i}"} for i in range(487)]
    d1, d2 = date(2026, 12, 13), date(2026, 12, 14)
    slices_d1 = [L.slice_batch(rows, i, 4, today=d1) for i in range(4)]
    assert [len(s) for s in slices_d1] == [121, 122, 122, 122]
    combined = [r["Code"] for s in slices_d1 for r in s]
    assert len(combined) == 487 and set(combined) == {r["Code"] for r in rows}
    # Tail of batch 0 on day 1 rotates away from the tail on day 2 so time budgets cannot strand it
    tail_code = slices_d1[0][-1]["Code"]
    slices_d2 = [L.slice_batch(rows, i, 4, today=d2) for i in range(4)]
    assert slices_d1[0][0]["Code"] != slices_d2[0][0]["Code"]
    assert all(s[-1]["Code"] != tail_code for s in slices_d2)
    # Batch membership stays stable across days (rotation happens inside each batch)
    assert {r["Code"] for r in slices_d1[0]} == {r["Code"] for r in slices_d2[0]}
    assert L.slice_batch(rows, 4, 4, today=d1) == []
    assert L.slice_batch(rows, -1, 4, today=d1) == []
    assert L.slice_batch(rows, 0, 1, today=d1) == rows

    # Even when n is divisible by 2*total_batches (e.g. 488), coprime step lets every source reach [:60]
    rows_488 = [{"Code": f"U-{i}", "bids_url": f"https://example.gov/{i}"} for i in range(488)]
    seen_in_first_60 = set()
    for offset in range(4):
        day = d1 + timedelta(days=offset)
        for bi in range(4):
            seen_in_first_60.update(r["Code"] for r in L.slice_batch(rows_488, bi, 4, today=day)[:60])
    assert len(seen_in_first_60) == 488


def test_local_batch_hours_parsing():
    assert ingest_worker.local_batch_hours("22, 7, 17, 12, 7, 99, bad") == [7, 12, 17, 22]
    assert ingest_worker.local_batch_hours("invalid") == [ingest_worker.HOUR_UTC]


def test_staggered_four_batches_run_across_day_and_resume(monkeypatch):
    monkeypatch.setenv("IL_LOCAL_BATCH_HOURS_UTC", "7,12,17,22")
    monkeypatch.setenv("IL_LOCAL_INGEST_ENABLED", "true")
    monkeypatch.setenv("BIDBUY_INGEST_ENABLED", "false")
    monkeypatch.setenv("PNI_LEADS_ENABLED", "false")
    monkeypatch.setattr(ingest_worker, "HOUR_UTC", 7)

    ran = []
    monkeypatch.setattr(
        ingest_worker,
        "run_propose_local",
        lambda recipients, base_url, send_email, batch_index=None, total_batches=1: (
            ran.append((batch_index, total_batches)) or 0
        ),
    )

    db = FakeDb()
    # 07:00 UTC -> run_once runs batch 0; no other batch due yet
    t07 = datetime(2026, 12, 13, 7, 5, tzinfo=timezone.utc)
    assert ingest_worker.run_once(db, t07)
    assert not ingest_worker.run_local_batch_if_due(db, t07)
    assert ran == [(0, 4)]

    # 11:59 UTC -> batch 1 not due yet
    assert not ingest_worker.run_local_batch_if_due(db, datetime(2026, 12, 13, 11, 59, tzinfo=timezone.utc))

    # 12:00 UTC -> batch 1 runs once, second call is a no-op
    t12 = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
    assert ingest_worker.run_local_batch_if_due(db, t12)
    assert not ingest_worker.run_local_batch_if_due(db, t12)
    assert ran == [(0, 4), (1, 4)]

    # Simulate restart at 22:30 UTC -> catches up batch 2 then batch 3 without repeating 0 or 1
    t22 = datetime(2026, 12, 13, 22, 30, tzinfo=timezone.utc)
    assert ingest_worker.run_local_batch_if_due(db, t22)
    assert ingest_worker.run_local_batch_if_due(db, t22)
    assert not ingest_worker.run_local_batch_if_due(db, t22)
    assert ran == [(0, 4), (1, 4), (2, 4), (3, 4)]
    assert db.ref.state["il_local_batches"]["done"] == {"b0": "ok", "b1": "ok", "b2": "ok", "b3": "ok"}

    # Next day 07:00 UTC -> resets and runs batch 0 again
    t_next = datetime(2026, 12, 14, 7, 0, tzinfo=timezone.utc)
    assert ingest_worker.run_once(db, t_next)
    assert ran[-1] == (0, 4)


def test_firebase_array_coercion_in_done_state_is_handled_safely(monkeypatch):
    monkeypatch.setenv("IL_LOCAL_BATCH_HOURS_UTC", "7,12,17,22")
    monkeypatch.setenv("IL_LOCAL_INGEST_ENABLED", "true")
    ran = []
    monkeypatch.setattr(
        ingest_worker,
        "run_propose_local",
        lambda recipients, base_url, send_email, batch_index=None, total_batches=1: (
            ran.append(batch_index) or 0
        ),
    )
    # Simulate Firebase RTDB returning legacy numeric keys as a JSON array
    db = FakeDb({"il_local_batches": {"date": "2026-12-13", "done": ["ok", "exit_1"]}})
    t17 = datetime(2026, 12, 13, 17, 0, tzinfo=timezone.utc)
    assert ingest_worker.next_due_local_batch(db.ref.state, t17) == 2
    assert ingest_worker.run_local_batch_if_due(db, t17)
    assert ran == [2]
    assert db.ref.state["il_local_batches"]["done"] == {"b0": "ok", "b1": "exit_1", "b2": "ok"}


def test_run_once_skips_batch_zero_if_already_completed_earlier(monkeypatch):
    monkeypatch.setenv("IL_LOCAL_BATCH_HOURS_UTC", "5,12,17,22")
    monkeypatch.setenv("IL_LOCAL_INGEST_ENABLED", "true")
    monkeypatch.setenv("BIDBUY_INGEST_ENABLED", "false")
    monkeypatch.setenv("PNI_LEADS_ENABLED", "false")
    monkeypatch.setattr(ingest_worker, "HOUR_UTC", 7)

    ran = []
    monkeypatch.setattr(
        ingest_worker,
        "run_propose_local",
        lambda recipients, base_url, send_email, batch_index=None, total_batches=1: (
            ran.append((batch_index, total_batches)) or 0
        ),
    )

    db = FakeDb()
    assert ingest_worker.run_local_batch_if_due(db, datetime(2026, 12, 13, 5, 0, tzinfo=timezone.utc))
    assert ran == [(0, 4)]
    assert ingest_worker.run_once(db, datetime(2026, 12, 13, 7, 0, tzinfo=timezone.utc))
    assert ran == [(0, 4)]  # batch 0 was not run twice


def test_stale_running_batch_recovers_after_worker_restart(monkeypatch):
    monkeypatch.setenv("IL_LOCAL_BATCH_HOURS_UTC", "7,12,17,22")
    monkeypatch.setenv("IL_LOCAL_INGEST_ENABLED", "true")
    t_start = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
    state = {"il_local_batches": {"date": "2026-12-13", "done": {"b0": "ok", "b1": f"running:{int(t_start.timestamp())}"}}}

    # 10 minutes later -> still actively running, do not duplicate
    assert ingest_worker.next_due_local_batch(state, datetime(2026, 12, 13, 12, 10, tzinfo=timezone.utc)) is None

    # 60 minutes later (> RUNNING_STALE_SECONDS) -> considered crashed, eligible for retry
    t_later = datetime(2026, 12, 13, 13, 0, tzinfo=timezone.utc)
    assert ingest_worker.next_due_local_batch(state, t_later) == 1


def test_decimal_il_local_max_seconds_does_not_crash_import(monkeypatch):
    import importlib
    monkeypatch.setenv("IL_LOCAL_MAX_SECONDS", "2400.0")
    reloaded = importlib.reload(ingest_worker)
    assert reloaded.RUNNING_STALE_SECONDS == 3000
