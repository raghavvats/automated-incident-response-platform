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


GO_ERR = """error: reserve stock for "sku-42": insufficient quantity

example.com/shop/services/inventory.(*store).reserve()
\t/src/services/inventory/store.go:88
example.com/shop/services/inventory.(*server).handleReserve.func1()
\t/src/services/inventory/handlers.go:41
example.com/shop/libs/platform/httpserver.(*Router).Handle.func1()
\t/src/libs/platform/httpserver/router.go:68
net/http.HandlerFunc.ServeHTTP()
\t/usr/local/go/src/net/http/server.go:2220
"""

GO_PANIC = """panic: runtime error: invalid memory address or nil pointer dereference

goroutine 87 [running]:
runtime/debug.Stack()
\t/usr/local/go/src/runtime/debug/stack.go:26 +0x5e
example.com/shop/libs/platform/httpserver.(*Router).Handle.func1.1()
\t/src/libs/platform/httpserver/router.go:61 +0x8b
panic({0x8a2f40?, 0xd1e5c0?})
\t/usr/local/go/src/runtime/panic.go:785 +0x132
main.computeCharge({0x64, 0x0})
\t/src/services/payments/charge.go:15 +0x1d
main.(*server).handleCharge(0xc0001a2000, {0x9b1f28, 0xc0002b4000})
\t/src/services/payments/handlers.go:40 +0x125
created by net/http.(*Server).Serve in goroutine 1
\t/usr/local/go/src/net/http/server.go:3360 +0x485
"""


def test_parse_go_errtrace_outermost_first_with_bare_names():
    frames = parse_frames(GO_ERR, "/src/", "")
    assert [f.function for f in frames] == ["ServeHTTP", "Handle", "handleReserve", "reserve"]
    assert frames[-1].file == "services/inventory/store.go" and frames[-1].line == 88
    assert frames[1].file == "libs/platform/httpserver/router.go"
    assert frames[0].file.startswith("/usr/local/go/")


def test_parse_go_panic_drops_recovery_frames():
    frames = parse_frames(GO_PANIC, "/src/", "")
    assert [f.function for f in frames] == ["Serve", "handleCharge", "computeCharge"]
    assert frames[-1].file == "services/payments/charge.go" and frames[-1].line == 15


def test_group_exceptions_takes_go_message_from_first_line():
    entries = [{"service": "payments", "exception": "runtime.errorString", "stacktrace": GO_PANIC,
                "_ts_ns": i} for i in range(3)]
    sig, meta = group_exceptions(entries, "/src/", "")[0]
    assert sig.message == "runtime error: invalid memory address or nil pointer dereference"
    assert meta["stacktrace_excerpt"].startswith("panic:")


def test_detect_onset_finds_step_change():
    fault = datetime(2026, 12, 19, 10, 0, 0, tzinfo=timezone.utc)
    prom = FakeProm()
    prom.set("payments", base_err=0.0, fault_at=fault, fault_err=0.6)
    res = detect_onset(prom, "payments", "error", fault + timedelta(seconds=40))
    assert res["onset"] is not None
    assert abs((res["onset"] - fault).total_seconds()) <= 15


def test_detect_onset_tolerates_earlier_incident_in_lookback():
    fault = datetime(2026, 12, 19, 10, 0, 0, tzinfo=timezone.utc)
    alert = fault + timedelta(seconds=40)

    class Prom:
        def query_range(self, expr, start, end, step):
            pts, t = [], start
            while t <= end:
                dt = (t - fault).total_seconds()
                # a previous incident filled most of the lookback, then 3 minutes of recovery
                v = 0.55 if dt < -180 else (0.0 if dt < 0 else 0.6)
                pts.append((t.timestamp(), v))
                t += timedelta(seconds=step)
            return [({}, pts)]

    res = detect_onset(Prom(), "payments", "error", alert)
    assert res["onset"] is not None
    assert abs((res["onset"] - fault).total_seconds()) <= 10
