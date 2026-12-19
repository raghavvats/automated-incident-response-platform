from datetime import datetime, timedelta, timezone

from irp.analysis import detect_onset, group_exceptions, parse_frames

from tests.fakes import FakeProm

TB = '''Traceback (most recent call last):
  File "/usr/local/lib/python3.12/site-packages/starlette/routing.py", line 73, in app
    response = await f(request)
  File "/app/payments/app.py", line 40, in create_charge
    charge = compute_charge(req)
  File "/app/payments/app.py", line 26, in apply_discount
    rate = DISCOUNTS.get(code.strip().upper(), 0.0)
AttributeError: 'NoneType' object has no attribute 'strip'
'''


def test_parse_frames_maps_container_paths_to_repo():
    frames = parse_frames(TB, "/app/", "services/")
    assert frames[1].file == "services/payments/app.py"
    assert frames[2].function == "apply_discount" and frames[2].line == 26
    assert "site-packages" in frames[0].file


def test_group_exceptions_counts_and_normalizes():
    entries = [{"service": "payments", "exception": "AttributeError", "stacktrace": TB, "_ts_ns": i,
                "request_id": f"r{i}", "endpoint": "/charges"} for i in range(5)]
    groups = group_exceptions(entries, "/app/", "services/")
    assert len(groups) == 1
    sig, meta = groups[0]
    assert sig.count == 5
    assert sig.message == "'NoneType' object has no attribute 'strip'"
    assert meta["endpoints"] == ["/charges"]


def test_detect_onset_finds_step_change():
    fault = datetime(2026, 12, 19, 10, 0, 0, tzinfo=timezone.utc)
    prom = FakeProm()
    prom.set("payments", base_err=0.0, fault_at=fault, fault_err=0.6)
    res = detect_onset(prom, "payments", "error", fault + timedelta(seconds=40))
    assert res["onset"] is not None
    assert abs((res["onset"] - fault).total_seconds()) <= 15
