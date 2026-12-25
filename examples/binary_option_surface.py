"""Treat any binary threshold ladder (Kalshi, Polymarket, CME, OTC) as a digital option chain.

Accepts same-expiry `below` or `above` binary threshold quotes priced in $0–$1,
auto-normalizes `above` quotes via complement bounds (`below_bid = 1 - above_ask`,
`below_ask = 1 - above_bid`), fits a leave-one-out weighted isotonic CDF with
scaled lognormal tails, integrates zero-rate synthetic European puts, and solves
implied volatility + unit-notional Greeks via the live MorphIQ API
(`POST /v1/options:batch-implied-greeks`).

Includes explicit normalizer helpers (`normalize_kalshi_markets` and
`normalize_polymarket_markets`) showing how raw venue payloads map into the
canonical threshold-ladder contract.

Default input is an illustrative synthetic ladder (not market data). Pass
`--snapshot <path>` to analyze any normalized binary ladder JSON. Default API
behavior quotes planned chunks without executing; pass `--execute` to run
`client.options.implied_greeks_workflow(...)`. Descriptive surface diagnostic
only — ignores fees, queue priority, fill probability, and capital costs, and is
not investment advice.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from statistics import NormalDist
from typing import Any

from morphiq_sdk import (
    BatchFailure,
    BatchSuccess,
    Market,
    ModelSelection,
    MorphIQ,
    MorphIQError,
    Option,
    OptionsBatchImpliedGreeksRequest,
    OptionsImpliedGreeksRequest,
    RateLimitError,
)

SECONDS_PER_YEAR = 365.25 * 24.0 * 60.0 * 60.0
PROBABILITY_FLOOR = 1.0e-6
LIQUIDITY_SPREAD_FLOOR = 0.01
MIN_TRAINING_POINTS = 3
_STD_NORMAL = NormalDist()

# Illustrative synthetic threshold ladder (invented quotes, not market data).
# Includes one mild raw monotonicity inversion around 5990/5995 to demonstrate
# weighted isotonic pooling (PAVA).
SYNTHETIC_SNAPSHOT: dict[str, Any] = {
    "schema_version": "1",
    "captured_at": "2027-02-01T15:00:00Z",
    "default_focal_ticker": "SYNTH-BELOW-6000",
    "event": {
        "venue": "synthetic",
        "event_ticker": "SYNTH-INDEX-27FEB01",
        "series_ticker": "SYNTH",
        "title": "Illustrative synthetic binary threshold ladder (not market data)",
        "underlying": "Synthetic Index",
        "settlement_time": "2027-02-01T21:00:00Z",
        "settlement_source": "Illustrative synthetic fixture",
    },
    "markets": [
        {
            "ticker": "SYNTH-BELOW-5960",
            "title": "Synthetic index below 5960",
            "kind": "below",
            "strike": "5960",
            "yes_bid_dollars": "0.0200",
            "yes_ask_dollars": "0.0400",
            "volume_fp": "120.00",
            "open_interest_fp": "95.00",
        },
        {
            "ticker": "SYNTH-BELOW-5970",
            "title": "Synthetic index below 5970",
            "kind": "below",
            "strike": "5970",
            "yes_bid_dollars": "0.0700",
            "yes_ask_dollars": "0.0900",
            "volume_fp": "210.00",
            "open_interest_fp": "160.00",
        },
        {
            "ticker": "SYNTH-BELOW-5980",
            "title": "Synthetic index below 5980",
            "kind": "below",
            "strike": "5980",
            "yes_bid_dollars": "0.1600",
            "yes_ask_dollars": "0.1800",
            "volume_fp": "340.00",
            "open_interest_fp": "280.00",
        },
        {
            "ticker": "SYNTH-BELOW-5990",
            "title": "Synthetic index below 5990",
            "kind": "below",
            "strike": "5990",
            "yes_bid_dollars": "0.3300",
            "yes_ask_dollars": "0.3500",
            "volume_fp": "480.00",
            "open_interest_fp": "410.00",
        },
        {
            "ticker": "SYNTH-BELOW-5995",
            "title": "Synthetic index below 5995",
            "kind": "below",
            "strike": "5995",
            "yes_bid_dollars": "0.3100",
            "yes_ask_dollars": "0.3500",
            "volume_fp": "90.00",
            "open_interest_fp": "70.00",
        },
        {
            "ticker": "SYNTH-BELOW-6000",
            "title": "Synthetic index below 6000",
            "kind": "below",
            "strike": "6000",
            "yes_bid_dollars": "0.4900",
            "yes_ask_dollars": "0.5100",
            "volume_fp": "920.00",
            "open_interest_fp": "740.00",
        },
        {
            "ticker": "SYNTH-BELOW-6010",
            "title": "Synthetic index below 6010",
            "kind": "below",
            "strike": "6010",
            "yes_bid_dollars": "0.6600",
            "yes_ask_dollars": "0.6800",
            "volume_fp": "510.00",
            "open_interest_fp": "430.00",
        },
        {
            "ticker": "SYNTH-BELOW-6020",
            "title": "Synthetic index below 6020",
            "kind": "below",
            "strike": "6020",
            "yes_bid_dollars": "0.8100",
            "yes_ask_dollars": "0.8300",
            "volume_fp": "310.00",
            "open_interest_fp": "260.00",
        },
        {
            "ticker": "SYNTH-BELOW-6030",
            "title": "Synthetic index below 6030",
            "kind": "below",
            "strike": "6030",
            "yes_bid_dollars": "0.9000",
            "yes_ask_dollars": "0.9200",
            "volume_fp": "190.00",
            "open_interest_fp": "155.00",
        },
        {
            "ticker": "SYNTH-BELOW-6040",
            "title": "Synthetic index below 6040",
            "kind": "below",
            "strike": "6040",
            "yes_bid_dollars": "0.9500",
            "yes_ask_dollars": "0.9700",
            "volume_fp": "110.00",
            "open_interest_fp": "85.00",
        },
    ],
}


def _format_fixed(value: float | str, digits: int = 4) -> str:
    if isinstance(value, str):
        return value.strip()
    return f"{float(value):.{digits}f}"


def normalize_kalshi_markets(
    raw_markets: list[dict[str, Any]],
    *,
    event_ticker: str,
    series_ticker: str,
    title: str,
    underlying: str,
    captured_at: str,
    settlement_time: str,
    settlement_source: str,
    default_focal_ticker: str | None = None,
) -> dict[str, Any]:
    """Normalize raw Kalshi Trade API v2 `markets` records into a canonical ladder.

    Kalshi's raw API returns `strike_type` (`greater` / `less` / `between`),
    `floor_strike` / `cap_strike`, and `yes_bid_dollars` / `yes_ask_dollars`.
    Range (`between`) contracts are excluded; `greater` contracts map to
    `kind="above"` and `less` contracts map to `kind="below"`.
    """
    normalized: list[dict[str, Any]] = []
    for raw in raw_markets:
        strike_type = str(raw.get("strike_type", "")).strip().lower()
        if strike_type == "greater" and raw.get("floor_strike") is not None:
            kind = "above"
            strike = str(raw["floor_strike"]).strip()
        elif strike_type == "less" and raw.get("cap_strike") is not None:
            kind = "below"
            strike = str(raw["cap_strike"]).strip()
        else:
            continue
        record: dict[str, Any] = {
            "ticker": str(raw["ticker"]).strip(),
            "title": str(raw.get("title") or raw["ticker"]).strip(),
            "kind": kind,
            "strike": strike,
            "yes_bid_dollars": _format_fixed(raw["yes_bid_dollars"]),
            "yes_ask_dollars": _format_fixed(raw["yes_ask_dollars"]),
        }
        if raw.get("volume_fp") is not None:
            record["volume_fp"] = str(raw["volume_fp"]).strip()
        if raw.get("open_interest_fp") is not None:
            record["open_interest_fp"] = str(raw["open_interest_fp"]).strip()
        normalized.append(record)

    normalized.sort(key=lambda m: float(m["strike"]))
    if not normalized:
        raise ValueError("no threshold (`greater` or `less`) Kalshi markets found")

    focal = default_focal_ticker or normalized[len(normalized) // 2]["ticker"]
    return {
        "schema_version": "1",
        "captured_at": captured_at,
        "default_focal_ticker": focal,
        "event": {
            "venue": "kalshi",
            "event_ticker": event_ticker,
            "series_ticker": series_ticker,
            "title": title,
            "underlying": underlying,
            "settlement_time": settlement_time,
            "settlement_source": settlement_source,
        },
        "markets": normalized,
    }


def normalize_polymarket_markets(
    raw_markets: list[dict[str, Any]],
    *,
    event_slug: str,
    series_slug: str,
    title: str,
    underlying: str,
    captured_at: str,
    settlement_time: str,
    settlement_source: str,
    default_focal_ticker: str | None = None,
) -> dict[str, Any]:
    """Normalize Polymarket Gamma/CLOB binary threshold quotes into a canonical ladder.

    Each input record supplies `slug` (or `id`), `question`, `strike`, `kind`
    (`"above"` or `"below"`), `bestBid`, `bestAsk`, and optional `volume` /
    `liquidity` fields priced in USDC per $1 binary outcome token.
    """
    normalized: list[dict[str, Any]] = []
    for raw in raw_markets:
        kind = str(raw.get("kind", "above")).strip().lower()
        if kind not in ("above", "below"):
            continue
        ticker = str(raw.get("slug") or raw["id"]).strip()
        record: dict[str, Any] = {
            "ticker": ticker,
            "title": str(raw.get("question") or ticker).strip(),
            "kind": kind,
            "strike": str(raw["strike"]).strip(),
            "yes_bid_dollars": _format_fixed(raw["bestBid"]),
            "yes_ask_dollars": _format_fixed(raw["bestAsk"]),
        }
        if raw.get("volume") is not None:
            record["volume_fp"] = _format_fixed(raw["volume"], digits=2)
        if raw.get("liquidity") is not None:
            record["open_interest_fp"] = _format_fixed(raw["liquidity"], digits=2)
        normalized.append(record)

    normalized.sort(key=lambda m: float(m["strike"]))
    if not normalized:
        raise ValueError("no threshold (`above` or `below`) Polymarket markets found")

    focal = default_focal_ticker or normalized[len(normalized) // 2]["ticker"]
    return {
        "schema_version": "1",
        "captured_at": captured_at,
        "default_focal_ticker": focal,
        "event": {
            "venue": "polymarket",
            "event_ticker": event_slug,
            "series_ticker": series_slug,
            "title": title,
            "underlying": underlying,
            "settlement_time": settlement_time,
            "settlement_source": settlement_source,
        },
        "markets": normalized,
    }


@dataclass(frozen=True)
class ParsedMarket:
    ticker: str
    title: str
    strike: float
    bid: float
    ask: float
    mid: float
    weight: float
    original_kind: str


@dataclass(frozen=True)
class LognormalTailFit:
    log_location: float
    total_volatility: float
    tail_forward: float
    annualized_volatility: float
    r_squared: float

    def cdf(self, strike: float) -> float:
        z = (math.log(strike) - self.log_location) / self.total_volatility
        return max(0.0, min(1.0, _STD_NORMAL.cdf(z)))

    def put_price(self, strike: float) -> float:
        z = (math.log(strike) - self.log_location) / self.total_volatility
        return strike * _STD_NORMAL.cdf(z) - self.tail_forward * _STD_NORMAL.cdf(
            z - self.total_volatility
        )

    def call_price(self, strike: float) -> float:
        z = (math.log(strike) - self.log_location) / self.total_volatility
        return self.tail_forward * _STD_NORMAL.cdf(
            self.total_volatility - z
        ) - strike * _STD_NORMAL.cdf(-z)


@dataclass(frozen=True)
class EmpiricalCdf:
    strikes: tuple[float, ...]
    probabilities: tuple[float, ...]
    tail: LognormalTailFit
    left_tail_scale: float
    right_tail_scale: float
    forward: float

    @classmethod
    def build(
        cls,
        markets: list[ParsedMarket],
        probabilities: list[float],
        tail: LognormalTailFit,
    ) -> EmpiricalCdf:
        strikes = tuple(m.strike for m in markets)
        probs = tuple(probabilities)
        first_strike, last_strike = strikes[0], strikes[-1]
        first_prob, last_prob = probs[0], probs[-1]
        tail_first = tail.cdf(first_strike)
        tail_last = tail.cdf(last_strike)

        if first_prob == 0.0:
            left_scale = 0.0
        elif tail_first > 0.0:
            left_scale = first_prob / tail_first
        else:
            raise ValueError("left lognormal tail underflowed at the first strike")

        if last_prob == 1.0:
            right_scale = 0.0
        elif tail_last < 1.0:
            right_scale = (1.0 - last_prob) / (1.0 - tail_last)
        else:
            raise ValueError("right lognormal tail underflowed at the last strike")

        forward = first_strike - left_scale * tail.put_price(first_strike)
        for i in range(len(strikes) - 1):
            width = strikes[i + 1] - strikes[i]
            forward += width * (1.0 - 0.5 * (probs[i] + probs[i + 1]))
        forward += right_scale * tail.call_price(last_strike)
        if not math.isfinite(forward) or forward <= 0.0:
            raise ValueError("integrated CDF does not produce a finite positive forward")

        return cls(
            strikes=strikes,
            probabilities=probs,
            tail=tail,
            left_tail_scale=left_scale,
            right_tail_scale=right_scale,
            forward=forward,
        )

    def cdf(self, strike: float) -> float:
        first_strike, last_strike = self.strikes[0], self.strikes[-1]
        if strike < first_strike:
            return max(0.0, min(1.0, self.left_tail_scale * self.tail.cdf(strike)))
        if strike == first_strike:
            return self.probabilities[0]
        if strike > last_strike:
            return max(0.0, min(1.0, 1.0 - self.right_tail_scale * (1.0 - self.tail.cdf(strike))))
        if strike == last_strike:
            return self.probabilities[-1]
        for i in range(len(self.strikes) - 1):
            if strike <= self.strikes[i + 1]:
                frac = (strike - self.strikes[i]) / (self.strikes[i + 1] - self.strikes[i])
                return self.probabilities[i] + frac * (
                    self.probabilities[i + 1] - self.probabilities[i]
                )
        return self.probabilities[-1]

    def put_price(self, strike: float) -> float:
        """Zero-rate identity P(K) = integral_0^K F(x) dx."""
        first_strike = self.strikes[0]
        if strike <= first_strike:
            return max(0.0, self.left_tail_scale * self.tail.put_price(strike))

        area = self.left_tail_scale * self.tail.put_price(first_strike)
        for i in range(len(self.strikes) - 1):
            k0, k1 = self.strikes[i], self.strikes[i + 1]
            p0, p1 = self.probabilities[i], self.probabilities[i + 1]
            seg_end = min(strike, k1)
            if seg_end > k0:
                width = seg_end - k0
                slope = (p1 - p0) / (k1 - k0)
                area += p0 * width + 0.5 * slope * width * width
            if strike <= k1:
                return max(0.0, area)

        last_strike = self.strikes[-1]
        width = strike - last_strike
        tail_area = self.tail.put_price(strike) - self.tail.put_price(last_strike)
        area += width - self.right_tail_scale * (width - tail_area)
        return max(area, max(0.0, strike - self.forward))


@dataclass(frozen=True)
class LocalSurfaceFit:
    venue: str | None
    event_ticker: str
    event_title: str
    underlying: str
    captured_at: str
    settlement_time: str
    time_to_expiry_years: float
    focal: ParsedMarket
    fitted_focal_probability: float
    edge_cents: float
    signal: str
    monotonicity_violations: int
    normalized_above_count: int
    empirical_cdf: EmpiricalCdf
    markets: tuple[ParsedMarket, ...]
    synthetic_put_prices: tuple[tuple[float, float], ...]
    left_tail_mass: float
    right_tail_mass: float
    diagnostics: tuple[str, ...]


def _parse_rfc3339(field: str, raw: str) -> datetime:
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"{field} is not a valid RFC 3339 timestamp: {raw!r}") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{field} must include a timezone offset: {raw!r}")
    return parsed


def _parse_decimal(field: str, raw: str, *, max_fraction: int | None = None) -> float:
    text = str(raw).strip()
    parts = text.split(".")
    if len(parts) > 2:
        raise ValueError(f"{field} must be an unsigned fixed-point decimal string: {raw!r}")
    integer = parts[0]
    fraction = parts[1] if len(parts) == 2 else None
    if not integer or not integer.isdigit() or (integer != "0" and integer.startswith("0")):
        raise ValueError(f"{field} must be a canonical unsigned decimal string: {raw!r}")
    if fraction is not None and (
        not fraction
        or not fraction.isdigit()
        or (max_fraction is not None and len(fraction) > max_fraction)
    ):
        raise ValueError(f"{field} has invalid fractional precision: {raw!r}")
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f"{field} must be finite")
    return value


def _parse_probability(field: str, raw: str) -> float:
    value = _parse_decimal(field, raw, max_fraction=4)
    if not (0.0 <= value <= 1.0):
        raise ValueError(f"{field} must lie in [0, 1], got {value}")
    return value


def weighted_isotonic(markets: list[ParsedMarket]) -> list[float]:
    """Weighted pool-adjacent-violators (PAVA) for a non-decreasing CDF."""
    max_weight = max(m.weight for m in markets)
    blocks: list[list[float | int]] = []
    for index, market in enumerate(markets):
        weight = market.weight / max_weight
        blocks.append([index, index + 1, weight, weight * market.mid])
        while len(blocks) >= 2:
            left, right = blocks[-2], blocks[-1]
            if (left[3] / left[2]) <= (right[3] / right[2]):
                break
            blocks.pop()
            blocks.pop()
            blocks.append([left[0], right[1], left[2] + right[2], left[3] + right[3]])

    fitted = [0.0] * len(markets)
    for start, end, weight, weighted_prob in blocks:
        mean = max(0.0, min(1.0, float(weighted_prob) / float(weight)))
        for idx in range(int(start), int(end)):
            fitted[idx] = mean
    return fitted


def fit_lognormal_tail(
    markets: list[ParsedMarket], probabilities: list[float], time_to_expiry: float
) -> LognormalTailFit:
    max_weight = max(m.weight for m in markets)
    weights = [m.weight / max_weight for m in markets]
    sum_w = sum(weights)
    log_k = [math.log(m.strike) for m in markets]
    probits = [
        _STD_NORMAL.inv_cdf(max(PROBABILITY_FLOOR, min(1.0 - PROBABILITY_FLOOR, p)))
        for p in probabilities
    ]
    mean_x = sum(x * w for x, w in zip(log_k, weights, strict=True)) / sum_w
    mean_z = sum(z * w for z, w in zip(probits, weights, strict=True)) / sum_w
    var_x = sum(w * (x - mean_x) ** 2 for x, w in zip(log_k, weights, strict=True))
    if not math.isfinite(var_x) or var_x <= 1e-15:
        raise ValueError("training strikes have insufficient dispersion")
    cov = sum(
        w * (x - mean_x) * (z - mean_z) for x, z, w in zip(log_k, probits, weights, strict=True)
    )
    slope = cov / var_x
    if not math.isfinite(slope) or slope <= 0.0:
        raise ValueError("fitted CDF has no positive log-strike slope")
    intercept = mean_z - slope * mean_x
    total_vol = 1.0 / slope
    log_location = -intercept / slope
    tail_forward = math.exp(log_location + 0.5 * total_vol * total_vol)
    ann_vol = total_vol / math.sqrt(time_to_expiry)

    provisional = LognormalTailFit(log_location, total_vol, tail_forward, ann_vol, 0.0)
    mean_p = sum(p * w for p, w in zip(probabilities, weights, strict=True)) / sum_w
    resid = sum(
        w * (p - provisional.cdf(m.strike)) ** 2
        for m, p, w in zip(markets, probabilities, weights, strict=True)
    )
    total = sum(w * (p - mean_p) ** 2 for p, w in zip(probabilities, weights, strict=True))
    r_squared = (1.0 if resid <= 1e-15 else 0.0) if total <= 1e-15 else 1.0 - resid / total
    return LognormalTailFit(log_location, total_vol, tail_forward, ann_vol, r_squared)


def fit_binary_surface(
    snapshot: dict[str, Any], *, focal_ticker: str | None = None
) -> LocalSurfaceFit:
    """Validate a binary threshold ladder (`below` or `above`) and fit the CDF + puts."""
    version = str(snapshot.get("schema_version", "")).strip()
    if version != "1":
        raise ValueError(f"unsupported schema_version: {version!r}")

    event = snapshot["event"]
    venue = str(event["venue"]).strip() if event.get("venue") else None
    captured_at = _parse_rfc3339("captured_at", snapshot["captured_at"])
    settlement_time = _parse_rfc3339("event.settlement_time", event["settlement_time"])
    duration_seconds = (settlement_time - captured_at).total_seconds()
    if duration_seconds <= 0.0:
        raise ValueError("event.settlement_time must be after captured_at")
    time_to_expiry = duration_seconds / SECONDS_PER_YEAR

    parsed: list[ParsedMarket] = []
    seen_tickers: set[str] = set()
    normalized_above_count = 0
    for raw in snapshot["markets"]:
        ticker = str(raw["ticker"]).strip()
        if not ticker or ticker in seen_tickers:
            raise ValueError(f"missing or duplicate ticker: {ticker!r}")
        seen_tickers.add(ticker)
        kind = str(raw.get("kind", "")).strip().lower()
        if kind not in ("below", "above"):
            raise ValueError(f"market {ticker!r} must have kind='below' or kind='above'")
        strike = _parse_decimal(f"markets[{ticker}].strike", raw["strike"])
        if strike <= 0.0:
            raise ValueError(f"markets[{ticker}].strike must be positive")
        raw_bid = _parse_probability(f"markets[{ticker}].yes_bid_dollars", raw["yes_bid_dollars"])
        raw_ask = _parse_probability(f"markets[{ticker}].yes_ask_dollars", raw["yes_ask_dollars"])
        if raw_bid > raw_ask:
            raise ValueError(f"market {ticker!r} has crossed YES quotes ({raw_bid} > {raw_ask})")

        if kind == "above":
            normalized_above_count += 1
            bid = max(0.0, min(1.0, 1.0 - raw_ask))
            ask = max(0.0, min(1.0, 1.0 - raw_bid))
        else:
            bid = raw_bid
            ask = raw_ask

        volume = (
            _parse_decimal(f"markets[{ticker}].volume_fp", raw["volume_fp"])
            if raw.get("volume_fp") is not None
            else 0.0
        )
        oi = (
            _parse_decimal(f"markets[{ticker}].open_interest_fp", raw["open_interest_fp"])
            if raw.get("open_interest_fp") is not None
            else 0.0
        )
        spread = max(ask - bid, LIQUIDITY_SPREAD_FLOOR)
        weight = (1.0 + math.log1p(volume) + math.log1p(oi)) / (spread * spread)
        parsed.append(
            ParsedMarket(
                ticker=ticker,
                title=str(raw["title"]).strip(),
                strike=strike,
                bid=bid,
                ask=ask,
                mid=0.5 * (bid + ask),
                weight=weight,
                original_kind=kind,
            )
        )

    parsed.sort(key=lambda m: m.strike)
    for left, right in zip(parsed, parsed[1:], strict=False):
        if left.strike == right.strike:
            raise ValueError(f"duplicate strike {left.strike} on {left.ticker} and {right.ticker}")

    chosen_focal = (focal_ticker or snapshot.get("default_focal_ticker") or "").strip()
    focal_matches = [m for m in parsed if m.ticker == chosen_focal]
    if not focal_matches:
        raise ValueError(f"focal ticker {chosen_focal!r} not found in snapshot")
    focal = focal_matches[0]

    training = [m for m in parsed if m.ticker != chosen_focal]
    if len(training) < MIN_TRAINING_POINTS:
        raise ValueError(
            f"at least {MIN_TRAINING_POINTS} non-focal markets required; got {len(training)}"
        )

    violations = sum(1 for a, b in zip(training, training[1:], strict=False) if a.mid > b.mid)
    iso_probs = weighted_isotonic(training)
    tail_fit = fit_lognormal_tail(training, iso_probs, time_to_expiry)
    empirical_cdf = EmpiricalCdf.build(training, iso_probs, tail_fit)

    fitted_focal_prob = empirical_cdf.cdf(focal.strike)
    edge_cents = 100.0 * (fitted_focal_prob - focal.mid)
    if fitted_focal_prob > focal.ask:
        signal = "buy_yes"
    elif fitted_focal_prob < focal.bid:
        signal = "sell_yes"
    else:
        signal = "fair"

    synthetic_puts = tuple((m.strike, empirical_cdf.put_price(m.strike)) for m in parsed)
    left_tail_mass = empirical_cdf.cdf(parsed[0].strike)
    right_tail_mass = 1.0 - empirical_cdf.cdf(parsed[-1].strike)

    diagnostics = [
        "Focal market excluded from both isotonic regression and tail calibration (leave-one-out).",
        "Zero continuously compounded risk-free rate and zero dividend yield are assumed.",
        f"Weighted isotonic regression pooled {violations} raw monotonicity violation(s).",
        (
            f"Ladder spans {100.0 * (1.0 - left_tail_mass - right_tail_mass):.2f}% of fitted "
            f"probability mass ({100.0 * left_tail_mass:.2f}% left tail, "
            f"{100.0 * right_tail_mass:.2f}% right tail)."
        ),
        "Descriptive consistency diagnostic only; ignores fees, queue position, and fill risk.",
    ]
    if normalized_above_count > 0:
        diagnostics.insert(
            1,
            f"Normalized {normalized_above_count} above-threshold contract(s) to "
            "P(underlying < strike) via complement quotes (below_bid = 1 - above_ask, "
            "below_ask = 1 - above_bid).",
        )
    if focal.strike < training[0].strike or focal.strike > training[-1].strike:
        diagnostics.append(
            "Focal strike lies outside the leave-one-out strike range (tail extrapolation)."
        )

    return LocalSurfaceFit(
        venue=venue,
        event_ticker=str(event["event_ticker"]),
        event_title=str(event["title"]),
        underlying=str(event["underlying"]),
        captured_at=str(snapshot["captured_at"]),
        settlement_time=str(event["settlement_time"]),
        time_to_expiry_years=time_to_expiry,
        focal=focal,
        fitted_focal_probability=fitted_focal_prob,
        edge_cents=edge_cents,
        signal=signal,
        monotonicity_violations=violations,
        normalized_above_count=normalized_above_count,
        empirical_cdf=empirical_cdf,
        markets=tuple(parsed),
        synthetic_put_prices=synthetic_puts,
        left_tail_mass=left_tail_mass,
        right_tail_mass=right_tail_mass,
        diagnostics=tuple(diagnostics),
    )


def build_implied_greeks_requests(fit: LocalSurfaceFit) -> list[OptionsImpliedGreeksRequest]:
    """Build explicit BSM European put requests for `options.batch_implied_greeks`."""
    market = Market(
        spot=fit.empirical_cdf.forward,
        risk_free_rate=0.0,
        dividend_yield=0.0,
    )
    model = ModelSelection(id="black_scholes_merton")
    return [
        OptionsImpliedGreeksRequest(
            option=Option(
                type="put",
                exercise_style="european",
                strike=strike,
                time_to_expiry_years=fit.time_to_expiry_years,
            ),
            market=market,
            market_price=put_price,
            model=model,
        )
        for strike, put_price in fit.synthetic_put_prices
    ]


def print_local_summary(fit: LocalSurfaceFit) -> None:
    venue_tag = f" [{fit.venue}]" if fit.venue else ""
    print(f"Event{venue_tag}: {fit.event_ticker} — {fit.event_title}")
    print(f"Underlying: {fit.underlying}")
    print(f"Captured: {fit.captured_at} | Settlement: {fit.settlement_time}")
    print(f"Time to expiry: {fit.time_to_expiry_years * 365.25 * 24.0:.2f} hours")
    print(
        f"Fitted forward: {fit.empirical_cdf.forward:.4f} | "
        f"Tail-fit annualized vol: {100.0 * fit.empirical_cdf.tail.annualized_volatility:.2f}% "
        f"(R^2={fit.empirical_cdf.tail.r_squared:.4f})"
    )
    print(
        f"Focal {fit.focal.ticker} (K={fit.focal.strike:g}, below-normalized): "
        f"bid={100.0 * fit.focal.bid:.1f}c ask={100.0 * fit.focal.ask:.1f}c "
        f"mid={100.0 * fit.focal.mid:.1f}c | "
        f"LOO fit={100.0 * fit.fitted_focal_probability:.2f}% | "
        f"edge={fit.edge_cents:+.2f}c ({fit.signal})"
    )
    print("Diagnostics:")
    for note in fit.diagnostics:
        print(f"  - {note}")


def run_api_workflow(
    fit: LocalSurfaceFit,
    *,
    chunk_size: int,
    execute: bool,
    api_key: str | None = None,
) -> int:
    requests = build_implied_greeks_requests(fit)
    # Choose a chunk size allowed for your account; 10 is illustrative, not a plan limit.
    chunks = [
        OptionsBatchImpliedGreeksRequest(items=requests[start : start + chunk_size])
        for start in range(0, len(requests), chunk_size)
    ]
    resolved_key = api_key or os.environ.get("MORPHIQ_API_KEY")
    if not resolved_key:
        from getpass import getpass

        resolved_key = getpass("MorphIQ API key: ")

    with MorphIQ(api_key=resolved_key) as client:
        quoted_total = 0
        for idx, chunk in enumerate(chunks):
            quote = client.rate_card.quote(chunk)
            chunk_cu = quote.quote.total_cu
            quoted_total += chunk_cu
            print(
                f"Quote chunk {idx + 1}/{len(chunks)} ({len(chunk.items)} puts): "
                f"quoted_cu={chunk_cu} "
                f"(request_id={quote.metadata.request_id})"
            )
        print(
            "Planned batch requests:",
            len(chunks),
            "| Total quoted CU:",
            quoted_total,
            "(a quote is not a charge)",
        )
        if not execute:
            print("Quote only; pass --execute to solve IV and Greeks on the live API.")
            return 0

        workflow = client.options.implied_greeks_workflow(requests, chunk_size=chunk_size)
        try:
            workflow.run()
        except RateLimitError as error:
            print("Stopped on HTTP 429. Retry-After:", error.retry_after, file=sys.stderr)
        except MorphIQError as error:
            print("Stopped:", error, file=sys.stderr)
        finally:
            print(
                "\nstrike      put_price    IV (%)     delta       gamma         vega       status"
            )
            for attempt in workflow.attempts:
                if attempt.response is None:
                    print(
                        f"Chunk [{attempt.start}, {attempt.stop}): no validated response "
                        f"(request_id={attempt.request_id}); do not replay automatically."
                    )
                    continue
                for item in attempt.response.results:
                    idx = attempt.start + item.index
                    strike, put_price = fit.synthetic_put_prices[idx]
                    if isinstance(item, BatchSuccess):
                        res = item.result
                        iv_str = (
                            f"{100.0 * res.implied_volatility.implied_volatility:8.2f}%"
                            if res.implied_volatility is not None
                            else "     n/a"
                        )
                        g = res.greeks
                        d_str = f"{g.delta:10.5f}" if g.delta is not None else "       n/a"
                        gm_str = f"{g.gamma:11.6f}" if g.gamma is not None else "        n/a"
                        v_str = f"{g.vega:10.4f}" if g.vega is not None else "       n/a"
                        print(
                            f"{strike:10.2f}  {put_price:10.4f}  {iv_str}  "
                            f"{d_str}  {gm_str}  {v_str}  ok"
                        )
                    elif isinstance(item, BatchFailure):
                        print(
                            f"{strike:10.2f}  {put_price:10.4f}       n/a         n/a  "
                            f"        n/a         n/a  refused:{item.error.code}"
                        )
                    else:
                        print(f"{strike:10.2f}  {put_price:10.4f}  unrecognized:{item.status}")
                for engine in attempt.response.metadata.engines or []:
                    print(
                        f"Engine provenance [{attempt.start}:{attempt.stop}]: "
                        f"{engine.name} {engine.version} ({engine.revision}) "
                        f"request_id={attempt.request_id}"
                    )
            total = workflow.total_charged_cu
            print("\nWorkflow state:", workflow.state)
            print(
                "Commercial CU charged:",
                total if total is not None else "not reported or incomplete",
            )
            print("Unattempted input ranges:", workflow.unattempted_ranges)
        return 0 if workflow.state == "completed" else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--snapshot",
        type=Path,
        help="Optional path to a normalized binary threshold-ladder JSON (defaults to synthetic).",
    )
    parser.add_argument(
        "--focal-ticker",
        help="Override the held-out focal contract ticker.",
    )
    parser.add_argument(
        "--chunk-size",
        type=int,
        default=10,
        help="Contracts per batch request (illustrative default: 10; choose for your account).",
    )
    parser.add_argument(
        "--local-only",
        action="store_true",
        help="Print the local isotonic CDF fit and synthetic puts without contacting the API.",
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Execute the quoted batch implied-Greeks workflow against the live MorphIQ API.",
    )
    args = parser.parse_args(argv)
    if args.chunk_size <= 0:
        parser.error("--chunk-size must be positive")
    if args.local_only and args.execute:
        parser.error("--local-only cannot be combined with --execute")

    if args.snapshot is not None:
        snapshot = json.loads(args.snapshot.read_text(encoding="utf-8"))
    else:
        print("Using built-in illustrative synthetic ladder (not market data).")
        snapshot = SYNTHETIC_SNAPSHOT

    fit = fit_binary_surface(snapshot, focal_ticker=args.focal_ticker)
    print_local_summary(fit)
    if args.local_only:
        print("\nstrike      synthetic_put_price   fitted_cdf")
        for strike, put_price in fit.synthetic_put_prices:
            print(f"{strike:10.2f}  {put_price:19.6f}   {fit.empirical_cdf.cdf(strike):10.6f}")
        return 0

    return run_api_workflow(fit, chunk_size=args.chunk_size, execute=args.execute)


if __name__ == "__main__":
    raise SystemExit(main())
