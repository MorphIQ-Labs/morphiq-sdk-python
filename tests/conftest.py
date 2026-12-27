import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def cases():
    return json.loads((ROOT / "tests/fixtures/pricing.json").read_text())["cases"]


@pytest.fixture
def regime_cases():
    return json.loads((ROOT / "tests/fixtures/regime.json").read_text())["cases"]


@pytest.fixture
def greeks_cases():
    return json.loads((ROOT / "tests/fixtures/greeks.json").read_text())["cases"]


@pytest.fixture
def standard_greeks_cases():
    return json.loads((ROOT / "tests/fixtures/standard_greeks.json").read_text())["cases"]


@pytest.fixture
def iv_cases():
    return json.loads((ROOT / "tests/fixtures/implied_volatility.json").read_text())["cases"]


@pytest.fixture
def implied_greeks_cases():
    return json.loads((ROOT / "tests/fixtures/implied_greeks.json").read_text())["cases"]


@pytest.fixture
def batch_cases():
    return json.loads((ROOT / "tests/fixtures/batch.json").read_text())["cases"]


@pytest.fixture
def scenario_cases():
    return json.loads((ROOT / "tests/fixtures/scenarios.json").read_text())["cases"]


@pytest.fixture
def scenario_quotes():
    return json.loads((ROOT / "tests/fixtures/scenario_quotes.json").read_text())["cases"]


@pytest.fixture
def contract_fields():
    """Declared model fields, for comparison with a schema's properties."""

    def fields(model, properties):
        return set(model.model_fields)

    return fields


@pytest.fixture(autouse=True)
def isolate_credentials(monkeypatch):
    monkeypatch.delenv("MORPHIQ_API_KEY", raising=False)
    monkeypatch.delenv("MORPHIQ_API_BASE_URL", raising=False)


@pytest.fixture
def fixture_api(
    cases,
    regime_cases,
    greeks_cases,
    standard_greeks_cases,
    iv_cases,
    implied_greeks_cases,
    batch_cases,
    scenario_cases,
    scenario_quotes,
):
    """Loopback replay of contract fixtures; no numerical implementation or external calls."""
    received = []
    cases = (
        cases
        + regime_cases
        + greeks_cases
        + standard_greeks_cases
        + iv_cases
        + implied_greeks_cases
        + batch_cases
        + scenario_cases
        + scenario_quotes
    )

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            received.append((self.path, self.headers.get("Authorization"), body))
            match = next(
                (case for case in cases if case["request"] == body and case["path"] == self.path),
                None,
            )
            if match is None:
                self.send_error(422)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(match["response"]).encode())

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", received
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.fixture(params=["api_zero", "api_charged", "invalid", "disconnect"])
def failing_api(request, cases):
    """Controlled HTTP failures for executable examples, without runtime patching."""
    failure = request.param
    received = []
    expected = {
        "api_zero": "Commercial CU charged: 0",
        "api_charged": "Commercial CU charged: 7",
        "invalid": "Invalid response; request_id=failure-test-id",
        "disconnect": "execution and charges may be unknown",
    }[failure]

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            if failure == "disconnect":
                self.close_connection = True
                return
            if failure == "invalid":
                status, body = 200, {}
            else:
                charged = 7 if failure == "api_charged" else 0
                status = 500 if charged else 422
                body = {
                    "type": "https://developers.morphiqlabs.com/docs/errors#pricing_failed",
                    "title": "Pricing failed",
                    "status": status,
                    "detail": "Synthetic failure",
                    "code": "pricing_failed",
                    "metadata": {
                        **cases[0]["response"]["metadata"],
                        "request_id": "failure-test-id",
                        "billing": {"charged_cu": charged},
                    },
                }
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("x-request-id", "failure-test-id")
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", received, expected
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.fixture
def account_response():
    """Synthetic account evidence with exact counters beyond float precision."""
    provenance = json.loads((ROOT / "contracts/provenance.json").read_text())
    return {
        "account": {
            "account_id": "0000000000000000000000000000002a",
            "status": "active",
            "as_of": "2026-12-26T10:00:00Z",
            "budget": {
                "period": "utc_calendar_month",
                "allowance_cu": 5000,
                "period_start": "2026-12-01T00:00:00Z",
                "billing_period_end": "2027-01-01T00:00:00Z",
            },
            "policy": {
                "plan": "standard",
                "revision": "a" * 64,
                "valid_until": "2026-12-27T00:00:00Z",
                "limit_scope": "instance",
                "max_items_per_request": 100,
                "max_concurrent_requests": 2,
                "requests_per_second": 3,
                "burst_requests": 4,
            },
            "usage": {
                "unallocated_balance_cu": 91,
                "outstanding_grants_cu": 10,
                "settled_cu_all_time": 2**64 - 101,
                "credited_cu_all_time": 1,
                "forgiven_overage_cu_all_time": 0,
                "deposited_cu_all_time": 2**64 - 1,
                "overage_cu_all_time": 0,
                "expired_allowance_cu_all_time": 0,
                "settlement_loss_cu": 0,
                "provisional": True,
            },
        },
        "metadata": {
            "request_id": "account-test",
            "service_version": "fixture",
            "contract": {"version": provenance["contract_version"], "sha256": provenance["sha256"]},
            "billing": {"charged_cu": 0},
        },
    }
