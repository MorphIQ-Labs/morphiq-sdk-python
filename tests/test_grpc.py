from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import grpc
import httpx
import pytest
from google.protobuf import any_pb2

from morphiq_sdk import (
    AccountGetResponse,
    APIError,
    AsyncMorphIQ,
    BooksExplainRequest,
    BooksExplainResponse,
    BooksRevalueRequest,
    BooksRevalueResponse,
    BooksSolveScenarioRequest,
    BooksSolveScenarioResponse,
    ModelsListResponse,
    MorphIQ,
    OptionsBatchGreeksRequest,
    OptionsBatchGreeksResponse,
    OptionsBatchImpliedGreeksRequest,
    OptionsBatchImpliedGreeksResponse,
    OptionsBatchImpliedVolatilityRequest,
    OptionsBatchImpliedVolatilityResponse,
    OptionsBatchPriceRequest,
    OptionsBatchPriceResponse,
    OptionsBatchStandardGreeksRequest,
    OptionsBatchStandardGreeksResponse,
    OptionsGreeksRequest,
    OptionsGreeksResponse,
    OptionsImpliedGreeksRequest,
    OptionsImpliedGreeksResponse,
    OptionsImpliedVolatilityRequest,
    OptionsImpliedVolatilityResponse,
    OptionsPriceRequest,
    OptionsPriceResponse,
    OptionsRevalueRequest,
    OptionsRevalueResponse,
    OptionsSolveScenarioRequest,
    OptionsSolveScenarioResponse,
    OptionsStandardGreeksRequest,
    OptionsStandardGreeksResponse,
    RateCardGetResponse,
    RateCardQuoteResponse,
    RateLimitError,
    RequestTimeout,
    ResponseError,
    SeriesIdentifyRegimeRequest,
    SeriesIdentifyRegimeResponse,
    TransportError,
    _grpc,
)
from morphiq_sdk import client as client_module

ROOT = Path(__file__).resolve().parents[1]
PROVENANCE = json.loads((ROOT / "contracts/provenance.json").read_text())


def _encode_varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _encode_google_rpc_status(code: int, message: str, error_response: dict[str, Any]) -> bytes:
    """Encode a ``google.rpc.Status`` carrying one ``morphiq.api.v1.ErrorResponse`` Any."""
    err_bytes = _grpc.encode_request("ErrorResponse", error_response)
    detail = any_pb2.Any(
        type_url="type.googleapis.com/morphiq.api.v1.ErrorResponse",
        value=err_bytes,
    )
    detail_bytes = detail.SerializeToString()
    msg_bytes = message.encode("utf-8")
    out = bytearray()
    if code:
        out.extend(_encode_varint((1 << 3) | 0))
        out.extend(_encode_varint(code))
    if msg_bytes:
        out.extend(_encode_varint((2 << 3) | 2))
        out.extend(_encode_varint(len(msg_bytes)))
        out.extend(msg_bytes)
    out.extend(_encode_varint((3 << 3) | 2))
    out.extend(_encode_varint(len(detail_bytes)))
    out.extend(detail_bytes)
    return bytes(out)


class _FixtureGrpcHandler(grpc.GenericRpcHandler):
    """Raw unary gRPC handler routing full methods to caller-provided callables."""

    def __init__(
        self,
        handlers: dict[str, Any],
        recorded: list[tuple[str, dict[str, str], bytes]],
    ) -> None:
        self._handlers = handlers
        self._recorded = recorded

    def service(self, handler_call_details: grpc.HandlerCallDetails) -> Any:
        method = handler_call_details.method
        fn = self._handlers.get(method)
        if fn is None:
            return None

        def unary(request_bytes: bytes, context: grpc.ServicerContext) -> bytes:
            meta = {
                str(k).lower(): v.decode() if isinstance(v, bytes) else str(v)
                for k, v in (context.invocation_metadata() or ())
            }
            self._recorded.append((method, meta, bytes(request_bytes)))
            return bytes(fn(bytes(request_bytes), context, meta))

        return grpc.unary_unary_rpc_method_handler(unary)


@pytest.fixture
def grpc_server_factory():
    """Start an in-process insecure gRPC server and tear it down after the test."""
    servers: list[grpc.Server] = []

    def start(handlers: dict[str, Any]) -> tuple[str, list[tuple[str, dict[str, str], bytes]]]:
        recorded: list[tuple[str, dict[str, str], bytes]] = []
        server = grpc.server(ThreadPoolExecutor(max_workers=4))
        server.add_generic_rpc_handlers((_FixtureGrpcHandler(handlers, recorded),))
        port = server.add_insecure_port("127.0.0.1:0")
        server.start()
        servers.append(server)
        return f"http://127.0.0.1:{port}", recorded

    try:
        yield start
    finally:
        for server in servers:
            server.stop(grace=0)


# ---------------------------------------------------------------------------
# Descriptor, provenance, and route parity tests
# ---------------------------------------------------------------------------


def test_protobuf_provenance_digests_match_checked_in_files():
    proto_prov = PROVENANCE["protobuf"]
    proto_dir = ROOT / "contracts/proto/morphiq/api/v1"
    for filename, expected_sha in proto_prov["files"].items():
        actual = hashlib.sha256((proto_dir / filename).read_bytes()).hexdigest()
        assert actual == expected_sha, filename
    descriptor_path = ROOT / proto_prov["descriptor_path"]
    assert (
        hashlib.sha256(descriptor_path.read_bytes()).hexdigest()
        == (proto_prov["descriptor_sha256"])
    )


def test_grpc_routes_cover_every_covered_operation_and_match_descriptor_pool():
    covered_paths = {op.split(" ", 1)[1].lstrip("/") for op in PROVENANCE["covered_operations"]}
    assert set(_grpc.GRPC_ROUTES) == covered_paths
    assert len(_grpc.GRPC_ROUTES) == 20

    pool = _grpc._descriptor_pool()
    for path, route in _grpc.GRPC_ROUTES.items():
        assert route.full_method.startswith("/morphiq.api.v1."), path
        service_full, method_name = route.full_method.lstrip("/").split("/", 1)
        service_desc = pool.FindServiceByName(service_full)
        method_desc = service_desc.FindMethodByName(method_name)
        assert method_desc.input_type.name == route.request_message, path
        assert method_desc.output_type.name == route.response_message, path


def test_rate_card_quote_branches_match_all_canonical_operations():
    pool = _grpc._descriptor_pool()
    quote_desc = pool.FindMessageTypeByName("morphiq.api.v1.RateCardServiceQuoteRequest")
    op_oneof = quote_desc.oneofs_by_name["operation"]
    branches = {field.name: field.message_type.name for field in op_oneof.fields}

    expected: dict[str, str] = {}
    for op_id in client_module._OPERATION_IDS.values():
        collection, method = op_id.split(".")
        path = f"v1/{collection.replace('_', '-')}:{method.replace('_', '-')}"
        expected[op_id.replace(".", "_", 1)] = _grpc.GRPC_ROUTES[path].request_message
    assert branches == expected


def test_parse_grpc_target_and_timeout_seconds():
    assert _grpc.parse_grpc_target("https://api.morphiqlabs.com") == (
        "api.morphiqlabs.com:443",
        True,
    )
    assert _grpc.parse_grpc_target("https://api.morphiqlabs.com:8443") == (
        "api.morphiqlabs.com:8443",
        True,
    )
    assert _grpc.parse_grpc_target("http://127.0.0.1:8080") == ("127.0.0.1:8080", False)
    assert _grpc.parse_grpc_target("http://localhost") == ("localhost:80", False)
    assert _grpc.parse_grpc_target("http://[::1]:50051") == ("[::1]:50051", False)
    with pytest.raises(ValueError, match="URL path"):
        _grpc.parse_grpc_target("https://api.morphiqlabs.com/v1")

    assert _grpc.timeout_seconds(15.0) == 15.0
    assert _grpc.timeout_seconds(httpx.Timeout(12.5)) == 12.5
    assert _grpc.timeout_seconds(httpx.Timeout(None)) is None


# ---------------------------------------------------------------------------
# Fixture transcoding round-trip tests across all 20 operations
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "fixture,path,request_model,response_model",
    [
        ("pricing", "v1/options:price", OptionsPriceRequest, OptionsPriceResponse),
        ("greeks", "v1/options:greeks", OptionsGreeksRequest, OptionsGreeksResponse),
        (
            "standard_greeks",
            "v1/options:standard-greeks",
            OptionsStandardGreeksRequest,
            OptionsStandardGreeksResponse,
        ),
        (
            "implied_volatility",
            "v1/options:implied-volatility",
            OptionsImpliedVolatilityRequest,
            OptionsImpliedVolatilityResponse,
        ),
        (
            "implied_greeks",
            "v1/options:implied-greeks",
            OptionsImpliedGreeksRequest,
            OptionsImpliedGreeksResponse,
        ),
        (
            "regime",
            "v1/series:identify-regime",
            SeriesIdentifyRegimeRequest,
            SeriesIdentifyRegimeResponse,
        ),
    ],
)
def test_fixture_protobuf_round_trip(fixture, path, request_model, response_model):
    route = _grpc.GRPC_ROUTES[path]
    cases = json.loads((ROOT / f"tests/fixtures/{fixture}.json").read_text())["cases"]
    for case in cases:
        wire_req = request_model.model_validate(case["request"]).to_wire()
        raw_req = _grpc.encode_request(route.request_message, wire_req)
        assert _grpc.decode_response(route.request_message, raw_req) == wire_req

        raw_res = _grpc.encode_request(route.response_message, case["response"])
        decoded_res = _grpc.decode_response(route.response_message, raw_res)
        parsed = response_model.model_validate(decoded_res)
        assert parsed.model_dump(exclude_unset=True) == case["response"]


def test_batch_fixtures_protobuf_round_trip(batch_cases, standard_greeks_cases):
    models_by_path = {
        "v1/options:batch-price": (OptionsBatchPriceRequest, OptionsBatchPriceResponse),
        "v1/options:batch-greeks": (OptionsBatchGreeksRequest, OptionsBatchGreeksResponse),
        "v1/options:batch-implied-volatility": (
            OptionsBatchImpliedVolatilityRequest,
            OptionsBatchImpliedVolatilityResponse,
        ),
        "v1/options:batch-implied-greeks": (
            OptionsBatchImpliedGreeksRequest,
            OptionsBatchImpliedGreeksResponse,
        ),
    }
    for case in batch_cases:
        path = case["path"].lstrip("/")
        route = _grpc.GRPC_ROUTES[path]
        req_cls, res_cls = models_by_path[path]
        wire_req = req_cls.model_validate(case["request"]).to_wire()
        raw_req = _grpc.encode_request(route.request_message, wire_req)
        assert _grpc.decode_response(route.request_message, raw_req) == wire_req

        raw_res = _grpc.encode_request(route.response_message, case["response"])
        parsed = res_cls.model_validate(_grpc.decode_response(route.response_message, raw_res))
        assert parsed.model_dump(exclude_unset=True) == case["response"]

    # Also cover BatchStandardGreeks (not in batch.json).
    std_case = standard_greeks_cases[0]
    std_req = OptionsBatchStandardGreeksRequest(
        items=[OptionsStandardGreeksRequest.model_validate(std_case["request"])]
    ).to_wire()
    std_res = {
        "metadata": std_case["response"]["metadata"],
        "results": [{"index": 0, "status": "success", "result": std_case["response"]["result"]}],
    }
    route = _grpc.GRPC_ROUTES["v1/options:batch-standard-greeks"]
    assert (
        _grpc.decode_response(
            route.request_message, _grpc.encode_request(route.request_message, std_req)
        )
        == std_req
    )
    parsed_std = OptionsBatchStandardGreeksResponse.model_validate(
        _grpc.decode_response(
            route.response_message, _grpc.encode_request(route.response_message, std_res)
        )
    )
    assert parsed_std.model_dump(exclude_unset=True) == std_res


def test_scenario_and_quote_fixtures_protobuf_round_trip(scenario_cases, scenario_quotes):
    models_by_path = {
        "v1/options:revalue": (OptionsRevalueRequest, OptionsRevalueResponse),
        "v1/options:solve-scenario": (OptionsSolveScenarioRequest, OptionsSolveScenarioResponse),
        "v1/books:revalue": (BooksRevalueRequest, BooksRevalueResponse),
        "v1/books:explain": (BooksExplainRequest, BooksExplainResponse),
        "v1/books:solve-scenario": (BooksSolveScenarioRequest, BooksSolveScenarioResponse),
    }
    for case in scenario_cases:
        path = case["path"].lstrip("/")
        route = _grpc.GRPC_ROUTES[path]
        req_cls, res_cls = models_by_path[path]
        wire_req = req_cls.model_validate(case["request"]).to_wire()
        raw_req = _grpc.encode_request(route.request_message, wire_req)
        assert _grpc.decode_response(route.request_message, raw_req) == wire_req

        raw_res = _grpc.encode_request(route.response_message, case["response"])
        parsed = res_cls.model_validate(_grpc.decode_response(route.response_message, raw_res))
        assert parsed.model_dump(exclude_unset=True) == case["response"]

    quote_route = _grpc.GRPC_ROUTES["v1/rate-card:quote"]
    for case in scenario_quotes:
        raw_req = _grpc.encode_request(quote_route.request_message, case["request"])
        assert _grpc.decode_response(quote_route.request_message, raw_req) == case["request"]

        raw_res = _grpc.encode_request(quote_route.response_message, case["response"])
        parsed = RateCardQuoteResponse.model_validate(
            _grpc.decode_response(quote_route.response_message, raw_res)
        )
        assert parsed.model_dump(exclude_unset=True) == case["response"]


def test_models_catalog_and_rate_card_get_protobuf_round_trip(cases):
    catalog = json.loads((ROOT / "tests/fixtures/models.json").read_text())
    models_route = _grpc.GRPC_ROUTES["v1/models"]
    raw_catalog = _grpc.encode_request(models_route.response_message, catalog)
    parsed_catalog = ModelsListResponse.model_validate(
        _grpc.decode_response(models_route.response_message, raw_catalog)
    )
    assert parsed_catalog.model_dump(exclude_unset=True) == catalog

    rc_route = _grpc.GRPC_ROUTES["v1/rate-card"]
    rc_req = {"rate_class": "price", "model": "black_scholes_merton/1"}
    assert (
        _grpc.decode_response(
            rc_route.request_message, _grpc.encode_request(rc_route.request_message, rc_req)
        )
        == rc_req
    )
    rc_res = {
        "schedule": {
            "schedule_id": "commercial-v9",
            "schedule_version": "9",
            "record_version": 1,
            "policy_revision": "pol-rev-1",
            "effective_from": "2026-01-01T00:00:00Z",
            "fixed_request_cu": 0,
            "minimum_charge_cu": 0,
            "mcp_cu_per_unit": 2,
            "rounding": "ceil",
            "failure_charging": "none",
            "rates": [
                {
                    "rate_class": "price",
                    "model": "black_scholes_merton/1",
                    "billing_unit": "option",
                    "cu_per_unit": 1,
                    "max_discrete_dividends": 0,
                }
            ],
        },
        "metadata": cases[0]["response"]["metadata"],
    }
    parsed_rc = RateCardGetResponse.model_validate(
        _grpc.decode_response(
            rc_route.response_message, _grpc.encode_request(rc_route.response_message, rc_res)
        )
    )
    assert parsed_rc.model_dump(exclude_unset=True) == rc_res


def test_optional_presence_zero_vs_absent_and_edge_variants(cases, greeks_cases):
    # Partial Greeks: explicit 0.0 delta stays 0.0; absent color stays None with unavailable entry.
    base_meta = cases[0]["response"]["metadata"]
    unavail = {
        "code": "unsupported_greek",
        "type": "https://developers.morphiqlabs.com/docs/errors#unsupported_greek",
        "title": "Unsupported Greek",
        "status": 422,
        "detail": "Greek is unavailable.",
    }
    partial = {
        "metadata": {**base_meta, "engines": []},
        "result": {
            "price": 0.0,
            "greeks": {
                "delta": 0.0,
                "gamma": 0.01,
                "theta": -0.02,
                "vega": 0.15,
                "rho": 0.04,
                "vanna": 0.0,
                "volga": 0.0,
                "charm": 0.0,
                "veta": 0.0,
                "unavailable": {"color": unavail},
            },
            "model": {"id": "black_scholes_merton", "version": "black_scholes_merton/1"},
        },
    }
    raw = _grpc.encode_request("GreeksResponse", partial)
    decoded = _grpc.decode_response("GreeksResponse", raw)
    assert "engines" not in decoded["metadata"]
    assert decoded["result"]["greeks"]["delta"] == 0.0
    assert "color" not in decoded["result"]["greeks"]
    parsed = OptionsGreeksResponse.model_validate(decoded)
    assert parsed.result.greeks.delta == 0.0
    assert parsed.result.greeks.color is None
    assert "color" in parsed.result.greeks.unavailable

    # ScenarioSolveBoundary interval + ScenarioSolveCoverage unresolved + empty ScenarioPoint.
    raw_reval = _grpc.encode_request(
        "RevalueRequest",
        {
            **cases[0]["request"],
            "scenarios": [{}],
        },
    )
    decoded_reval = _grpc.decode_response("RevalueRequest", raw_reval)
    assert decoded_reval["scenarios"] == [{}]

    boundary = {
        "kind": "interval",
        "lower": 90.0,
        "upper": 95.0,
        "value": 0.0,
    }
    assert (
        _grpc.decode_response(
            "ScenarioSolveBoundary", _grpc.encode_request("ScenarioSolveBoundary", boundary)
        )
        == boundary
    )
    coverage = {
        "status": "unresolved",
        "basis": "scan_resolution",
        "cells": [
            {
                "lower": 80.0,
                "upper": 85.0,
                "best_coordinate": 82.5,
                "best_abs_value_error": 1e-4,
                "reason": "refinement_budget_exhausted",
            }
        ],
    }
    assert (
        _grpc.decode_response(
            "ScenarioSolveCoverage", _grpc.encode_request("ScenarioSolveCoverage", coverage)
        )
        == coverage
    )

    # Regime unavailable & active crisis branches.
    crisis_active = {"status": "crisis", "score": 1.42, "episode_start_price_index": 500}
    assert (
        _grpc.decode_response("RegimeCrisis", _grpc.encode_request("RegimeCrisis", crisis_active))
        == crisis_active
    )
    head_unavail = {
        "status": "unavailable",
        "basis": {"target": "selected_state_tendency"},
        "reason_code": "prediction_unavailable",
    }
    assert (
        _grpc.decode_response(
            "RegimeDirectionHead", _grpc.encode_request("RegimeDirectionHead", head_unavail)
        )
        == head_unavail
    )


# ---------------------------------------------------------------------------
# In-process gRPC server sync + async integration tests
# ---------------------------------------------------------------------------


def test_sync_and_async_grpc_client_round_trip(
    grpc_server_factory, cases, scenario_cases, scenario_quotes
):
    catalog = json.loads((ROOT / "tests/fixtures/models.json").read_text())
    book_revalue_case = next(c for c in scenario_cases if c["name"] == "book_revalue")
    quote_case = scenario_quotes[0]
    rc_response = {
        "schedule": {
            "schedule_id": "commercial-v9",
            "schedule_version": "9",
            "record_version": 1,
            "policy_revision": "pol-rev-1",
            "effective_from": "2026-01-01T00:00:00Z",
            "fixed_request_cu": 0,
            "minimum_charge_cu": 0,
            "rounding": "ceil",
            "failure_charging": "none",
            "rates": [],
        },
        "metadata": cases[0]["response"]["metadata"],
    }

    def handle_models(_req: bytes, ctx: grpc.ServicerContext, _meta: dict[str, str]) -> bytes:
        ctx.send_initial_metadata((("x-request-id", "grpc-models-1"),))
        return _grpc.encode_request("ModelsServiceListResponse", catalog)

    def handle_price(req: bytes, ctx: grpc.ServicerContext, _meta: dict[str, str]) -> bytes:
        assert _grpc.decode_response("PriceRequest", req) == cases[0]["request"]
        ctx.send_initial_metadata((("x-request-id", "grpc-price-1"),))
        return _grpc.encode_request("PriceResponse", cases[0]["response"])

    def handle_book_revalue(req: bytes, ctx: grpc.ServicerContext, _meta: dict[str, str]) -> bytes:
        assert (
            _grpc.decode_response("BooksServiceRevalueRequest", req)
            == (book_revalue_case["request"])
        )
        ctx.send_initial_metadata((("x-request-id", "grpc-book-1"),))
        return _grpc.encode_request("BooksServiceRevalueResponse", book_revalue_case["response"])

    def handle_rate_card_get(req: bytes, ctx: grpc.ServicerContext, _meta: dict[str, str]) -> bytes:
        assert _grpc.decode_response("RateCardServiceGetRequest", req) == {
            "rate_class": "price",
            "model": "black_scholes_merton/1",
        }
        ctx.send_initial_metadata((("x-request-id", "grpc-rc-1"),))
        return _grpc.encode_request("RateCardServiceGetResponse", rc_response)

    def handle_rate_card_quote(
        req: bytes, ctx: grpc.ServicerContext, _meta: dict[str, str]
    ) -> bytes:
        assert _grpc.decode_response("RateCardServiceQuoteRequest", req) == quote_case["request"]
        ctx.send_initial_metadata((("x-request-id", "grpc-quote-1"),))
        return _grpc.encode_request("RateCardServiceQuoteResponse", quote_case["response"])

    endpoint, recorded = grpc_server_factory(
        {
            "/morphiq.api.v1.ModelsService/List": handle_models,
            "/morphiq.api.v1.OptionsService/Price": handle_price,
            "/morphiq.api.v1.BooksService/Revalue": handle_book_revalue,
            "/morphiq.api.v1.RateCardService/Get": handle_rate_card_get,
            "/morphiq.api.v1.RateCardService/Quote": handle_rate_card_quote,
        }
    )

    price_req = OptionsPriceRequest.model_validate(cases[0]["request"])
    book_req = BooksRevalueRequest.model_validate(book_revalue_case["request"])
    quote_req_obj = OptionsRevalueRequest.model_validate(quote_case["request"]["request"])

    # Sync client
    with MorphIQ(api_key="grpc-secret-key", base_url=endpoint, protocol="grpc") as client:
        models_res = client.models.list()
        assert models_res.model_dump(exclude_unset=True) == catalog
        assert models_res.headers["x-request-id"] == "grpc-models-1"

        price_res = client.options.price(price_req, max_cu=10)
        assert price_res.model_dump(exclude_unset=True) == cases[0]["response"]
        assert price_res.headers["x-request-id"] == "grpc-price-1"

        book_res = client.books.revalue(book_req)
        assert book_res.model_dump(exclude_unset=True) == book_revalue_case["response"]

        rc_res = client.rate_card.get(rate_class="price", model="black_scholes_merton/1")
        assert rc_res.model_dump(exclude_unset=True) == rc_response

        q_res = client.rate_card.quote(quote_req_obj)
        assert q_res.model_dump(exclude_unset=True) == quote_case["response"]

    # Verify auth & max_cu metadata semantics on sync calls.
    assert "authorization" not in recorded[0][1]  # ModelsService/List is public
    assert recorded[1][1]["authorization"] == "Bearer grpc-secret-key"
    assert recorded[1][1]["x-morphiq-max-cu"] == "10"
    assert recorded[2][1]["authorization"] == "Bearer grpc-secret-key"
    assert recorded[3][1]["authorization"] == "Bearer grpc-secret-key"
    assert recorded[4][1]["authorization"] == "Bearer grpc-secret-key"

    # Async client
    async def run_async() -> None:
        async with AsyncMorphIQ(
            api_key="grpc-async-key", base_url=endpoint, protocol="grpc"
        ) as aclient:
            am = await aclient.models.list()
            assert am.model_dump(exclude_unset=True) == catalog

            ap = await aclient.options.price(price_req, max_cu=25)
            assert ap.model_dump(exclude_unset=True) == cases[0]["response"]
            assert ap.headers["x-request-id"] == "grpc-price-1"

            ab = await aclient.books.revalue(book_req)
            assert ab.model_dump(exclude_unset=True) == book_revalue_case["response"]

            aq = await aclient.rate_card.quote(quote_req_obj)
            assert aq.model_dump(exclude_unset=True) == quote_case["response"]

    asyncio.run(run_async())
    assert "authorization" not in recorded[5][1]
    assert recorded[6][1]["authorization"] == "Bearer grpc-async-key"
    assert recorded[6][1]["x-morphiq-max-cu"] == "25"


def test_grpc_error_status_details_and_key_redaction(grpc_server_factory, cases):
    meta_base = cases[0]["response"]["metadata"]

    def make_abort(
        grpc_code: grpc.StatusCode,
        http_status: int,
        problem: dict[str, Any],
        extra_trailing: tuple[tuple[str, str], ...] = (),
        charged_cu: int | None = None,
    ):
        def handler(_req: bytes, ctx: grpc.ServicerContext, _meta: dict[str, str]) -> bytes:
            metadata = {**meta_base, "request_id": "err-req-42"}
            if charged_cu is not None:
                metadata["billing"] = {"charged_cu": charged_cu}
            status_bin = _encode_google_rpc_status(
                grpc_code.value[0],
                problem["detail"],
                {"metadata": metadata, "error": {**problem, "status": http_status}},
            )
            ctx.set_trailing_metadata(
                (
                    ("x-request-id", "err-req-42"),
                    ("x-echo", "leaked super-secret-key here"),
                    *extra_trailing,
                    ("grpc-status-details-bin", status_bin),
                )
            )
            ctx.abort(grpc_code, problem["detail"])
            return b""

        return handler

    price_req = OptionsPriceRequest.model_validate(cases[0]["request"])

    # 1. 422 with field, solve_trial, billing.charged_cu, and key redaction
    endpoint, recorded = grpc_server_factory(
        {
            "/morphiq.api.v1.OptionsService/Price": make_abort(
                grpc.StatusCode.INVALID_ARGUMENT,
                422,
                {
                    "code": "model_domain",
                    "type": "https://developers.morphiqlabs.com/docs/errors#model_domain",
                    "title": "Model domain error",
                    "detail": "Refused for super-secret-key at spot=0",
                    "field": "market.spot",
                    "solve_trial": {
                        "phase": "search",
                        "coordinate": "spot",
                        "coordinate_value": 50.0,
                        "evaluations": 12,
                    },
                },
                charged_cu=2,
            )
        }
    )

    with MorphIQ(api_key="super-secret-key", base_url=endpoint, protocol="grpc") as client:
        with pytest.raises(APIError) as exc_info:
            client.options.price(price_req)
    err = exc_info.value
    assert err.status_code == 422
    assert err.code == "model_domain"
    assert err.field == "market.spot"
    assert err.request_id == "err-req-42"
    assert err.metadata is not None and err.metadata.charged_cu == 2
    assert err.problem is not None and err.problem.solve_trial is not None
    assert err.problem.solve_trial.phase == "search"
    assert err.problem.solve_trial.evaluations == 12
    assert "super-secret-key" not in err.detail
    assert "[REDACTED]" in err.detail
    assert "super-secret-key" not in err.headers["x-echo"]
    assert "[REDACTED]" in err.headers["x-echo"]
    assert len(recorded) == 1  # Never retried

    # 2. 429 RateLimitError with retry-after (sync and async)
    endpoint_429, _ = grpc_server_factory(
        {
            "/morphiq.api.v1.OptionsService/Price": make_abort(
                grpc.StatusCode.RESOURCE_EXHAUSTED,
                429,
                {
                    "code": "rate_limited",
                    "type": "https://developers.morphiqlabs.com/docs/errors#rate_limited",
                    "title": "Too many requests",
                    "detail": "Slow down",
                },
                extra_trailing=(("retry-after", "3"),),
                charged_cu=0,
            )
        }
    )
    with MorphIQ(api_key="test-api-key", base_url=endpoint_429, protocol="grpc") as client:
        with pytest.raises(RateLimitError) as rl_sync:
            client.options.price(price_req)
    assert rl_sync.value.status_code == 429
    assert rl_sync.value.retry_after == "3"

    async def check_async_429() -> None:
        async with AsyncMorphIQ(
            api_key="test-api-key", base_url=endpoint_429, protocol="grpc"
        ) as aclient:
            with pytest.raises(RateLimitError) as rl_async:
                await aclient.options.price(price_req)
            assert rl_async.value.status_code == 429
            assert rl_async.value.retry_after == "3"

    asyncio.run(check_async_429())

    # 3. 504 server timeout carrying ErrorResponse stays APIError(504), NOT RequestTimeout.
    endpoint_504, _ = grpc_server_factory(
        {
            "/morphiq.api.v1.OptionsService/Price": make_abort(
                grpc.StatusCode.DEADLINE_EXCEEDED,
                504,
                {
                    "code": "request_timeout",
                    "type": "https://developers.morphiqlabs.com/docs/errors#request_timeout",
                    "title": "Request timed out",
                    "detail": "Server deadline exceeded",
                },
                charged_cu=0,
            )
        }
    )
    with MorphIQ(api_key="test-api-key", base_url=endpoint_504, protocol="grpc") as client:
        with pytest.raises(APIError) as err_504:
            client.options.price(price_req)
    assert err_504.value.status_code == 504
    assert err_504.value.code == "request_timeout"


def test_grpc_client_deadline_transport_and_malformed_response(grpc_server_factory, cases):
    price_req = OptionsPriceRequest.model_validate(cases[0]["request"])

    def slow_handler(_req: bytes, _ctx: grpc.ServicerContext, _meta: dict[str, str]) -> bytes:
        time.sleep(0.5)
        return _grpc.encode_request("PriceResponse", cases[0]["response"])

    def bad_bytes_handler(_req: bytes, ctx: grpc.ServicerContext, _meta: dict[str, str]) -> bytes:
        ctx.send_initial_metadata((("x-request-id", "bad-wire-1"),))
        return b"\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff"

    endpoint, recorded = grpc_server_factory(
        {
            "/morphiq.api.v1.OptionsService/Price": slow_handler,
            "/morphiq.api.v1.ModelsService/List": bad_bytes_handler,
        }
    )

    with MorphIQ(
        api_key="test-api-key", base_url=endpoint, protocol="grpc", timeout=0.05
    ) as client:
        with pytest.raises(RequestTimeout, match="charges may be unknown"):
            client.options.price(price_req)
    assert len(recorded) == 1  # No retry after timeout

    with MorphIQ(api_key="test-api-key", base_url=endpoint, protocol="grpc") as client:
        with pytest.raises(ResponseError) as bad_err:
            client.models.list()
    assert bad_err.value.request_id == "bad-wire-1"

    # Unreachable port -> TransportError
    with MorphIQ(
        api_key="test-api-key", base_url="http://127.0.0.1:1", protocol="grpc", timeout=0.5
    ) as c:
        with pytest.raises(TransportError):
            c.models.list()


def test_grpc_constructor_validation_and_caller_owned_channel(grpc_server_factory, cases):
    catalog = json.loads((ROOT / "tests/fixtures/models.json").read_text())
    endpoint, _ = grpc_server_factory(
        {
            "/morphiq.api.v1.ModelsService/List": lambda _r, _c, _m: _grpc.encode_request(
                "ModelsServiceListResponse", catalog
            )
        }
    )

    with pytest.raises(ValueError, match="protocol must be"):
        MorphIQ(api_key="test-api-key", protocol="ws")  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="transport applies only to HTTP"):
        MorphIQ(
            api_key="test-api-key",
            protocol="grpc",
            transport=httpx.MockTransport(lambda _r: None),  # type: ignore[arg-type]
        )

    with pytest.raises(ValueError, match="grpc_channel requires"):
        MorphIQ(api_key="test-api-key", protocol="http", grpc_channel=object())

    with pytest.raises(ValueError, match="protocol must be"):
        AsyncMorphIQ(api_key="test-api-key", protocol="ws")  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="grpc_channel requires"):
        AsyncMorphIQ(api_key="test-api-key", protocol="http", grpc_channel=object())

    # Caller-owned sync channel is NOT closed by client.close().
    target, _ = _grpc.parse_grpc_target(endpoint)
    channel = grpc.insecure_channel(target, options=[("grpc.enable_http_proxy", 0)])
    try:
        with MorphIQ(
            api_key="test-api-key", base_url=endpoint, protocol="grpc", grpc_channel=channel
        ) as client:
            assert len(client.models.list().models) == len(catalog["models"])
        # Channel must still work after client exited!
        with MorphIQ(
            api_key="test-api-key", base_url=endpoint, protocol="grpc", grpc_channel=channel
        ) as client2:
            assert len(client2.models.list().models) == len(catalog["models"])
    finally:
        channel.close()

    # Caller-owned async channel is NOT closed by await client.aclose().
    async def check_async_channel() -> None:
        import grpc.aio as grpc_aio

        achannel = grpc_aio.insecure_channel(target, options=[("grpc.enable_http_proxy", 0)])
        try:
            async with AsyncMorphIQ(
                api_key="test-api-key", base_url=endpoint, protocol="grpc", grpc_channel=achannel
            ) as aclient:
                res = await aclient.models.list()
                assert len(res.models) == len(catalog["models"])
            async with AsyncMorphIQ(
                api_key="test-api-key", base_url=endpoint, protocol="grpc", grpc_channel=achannel
            ) as aclient2:
                res2 = await aclient2.models.list()
                assert len(res2.models) == len(catalog["models"])
        finally:
            await achannel.close()

    asyncio.run(check_async_channel())


def test_missing_grpc_extra_raises_actionable_import_error(monkeypatch):
    def missing() -> Any:
        raise ImportError(
            "gRPC support requires the optional grpc extra: pip install 'morphiq-sdk[grpc]'"
        )

    monkeypatch.setattr(_grpc, "_import_grpc", missing)
    with pytest.raises(ImportError, match=r"morphiq-sdk\[grpc\]"):
        MorphIQ(api_key="k", protocol="grpc")
    with pytest.raises(ImportError, match=r"morphiq-sdk\[grpc\]"):
        AsyncMorphIQ(api_key="k", protocol="grpc")


# ---------------------------------------------------------------------------
# Executable gRPC example tests
# ---------------------------------------------------------------------------


def test_grpc_quickstart_example_runs_standalone(
    grpc_server_factory, cases, scenario_cases, tmp_path
):
    catalog = json.loads((ROOT / "tests/fixtures/models.json").read_text())
    book_revalue_case = next(c for c in scenario_cases if c["name"] == "book_revalue")

    endpoint, recorded = grpc_server_factory(
        {
            "/morphiq.api.v1.ModelsService/List": lambda _r, _c, _m: _grpc.encode_request(
                "ModelsServiceListResponse", catalog
            ),
            "/morphiq.api.v1.OptionsService/Price": lambda _r, _c, _m: _grpc.encode_request(
                "PriceResponse", cases[0]["response"]
            ),
            "/morphiq.api.v1.BooksService/Revalue": lambda _r, _c, _m: _grpc.encode_request(
                "BooksServiceRevalueResponse", book_revalue_case["response"]
            ),
        }
    )

    script = tmp_path / "grpc_quickstart.py"
    shutil.copyfile(ROOT / "examples/grpc_quickstart.py", script)
    result = subprocess.run(
        [sys.executable, str(script)],
        cwd=tmp_path,
        env={
            **os.environ,
            "MORPHIQ_API_BASE_URL": endpoint,
            "MORPHIQ_API_KEY": "example-grpc-secret",
        },
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
    )
    assert [r[0] for r in recorded] == [
        "/morphiq.api.v1.ModelsService/List",
        "/morphiq.api.v1.OptionsService/Price",
        "/morphiq.api.v1.BooksService/Revalue",
    ]
    assert "authorization" not in recorded[0][1]
    assert recorded[1][1]["authorization"] == "Bearer example-grpc-secret"
    assert recorded[2][1]["authorization"] == "Bearer example-grpc-secret"
    assert "Compiled models:" in result.stdout
    assert f"Price: {cases[0]['response']['result']['price']}" in result.stdout
    assert "Book P&L:" in result.stdout
    assert "example-grpc-secret" not in result.stdout + result.stderr


def test_grpc_async_example_quote_only_and_execute(
    grpc_server_factory, batch_cases, scenario_quotes, tmp_path
):
    quote_resp = {
        **scenario_quotes[0]["response"],
        "quote": {**scenario_quotes[0]["response"]["quote"], "total_cu": 14},
    }
    batch_resp = batch_cases[-1]["response"]

    endpoint, recorded = grpc_server_factory(
        {
            "/morphiq.api.v1.RateCardService/Quote": lambda _r, _c, _m: _grpc.encode_request(
                "RateCardServiceQuoteResponse", quote_resp
            ),
            "/morphiq.api.v1.OptionsService/BatchPrice": lambda _r, _c, _m: _grpc.encode_request(
                "BatchPriceResponse", batch_resp
            ),
        }
    )

    script = tmp_path / "grpc_async.py"
    shutil.copyfile(ROOT / "examples/grpc_async.py", script)
    env = {
        **os.environ,
        "MORPHIQ_API_BASE_URL": endpoint,
        "MORPHIQ_API_KEY": "async-grpc-secret",
    }

    quote_only = subprocess.run(
        [sys.executable, str(script)],
        cwd=tmp_path,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
    )
    assert [r[0] for r in recorded] == ["/morphiq.api.v1.RateCardService/Quote"]
    assert "Quoted CU: 14" in quote_only.stdout
    assert "async-grpc-secret" not in quote_only.stdout + quote_only.stderr

    executed = subprocess.run(
        [sys.executable, str(script), "--execute"],
        cwd=tmp_path,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
    )
    assert [r[0] for r in recorded[1:]] == [
        "/morphiq.api.v1.RateCardService/Quote",
        "/morphiq.api.v1.OptionsService/BatchPrice",
    ]
    assert recorded[2][1]["x-morphiq-max-cu"] == "14"
    assert "Batch Request ID:" in executed.stdout
    assert "async-grpc-secret" not in executed.stdout + executed.stderr


@pytest.mark.parametrize("suspended", [False, True])
def test_account_get_sync_and_async(grpc_server_factory, account_response, suspended):
    method = "/morphiq.api.v1.AccountService/Get"
    if suspended:
        account = account_response["account"]
        account["status"] = "suspended"
        account.pop("budget")
        account.pop("policy")
        account["usage"] = {k: 0 for k in account["usage"]}
        account["usage"]["provisional"] = False

    def handler(_request, _context, _metadata):
        return _grpc.encode_request("AccountServiceGetResponse", account_response)

    url, recorded = grpc_server_factory({method: handler})
    options = {"api_key": "fixture-key", "base_url": url, "protocol": "grpc"}
    with MorphIQ(**options) as client:
        sync = client.account.get()

    async def run():
        async with AsyncMorphIQ(**options) as client:
            return await client.account.get()

    for result in (sync, asyncio.run(run())):
        assert isinstance(result, AccountGetResponse)
        assert result.model_dump(exclude_none=True) == account_response
    assert len(recorded) == 2
    for route, metadata, request in recorded:
        assert route == method and request == b""
        assert metadata["authorization"] == "Bearer fixture-key"
        assert "x-morphiq-max-cu" not in metadata
