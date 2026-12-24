
"""Unified 8-parameter confluence engine.

Uses actual Kite data only.
Missing data is excluded, never fabricated.
Scores are graded from 0 to each parameter's maximum weight.

Parameter scoring:
1. Spot price action / breakout                 20
2. Spot + option VWAP                            15
3. Change in OI                                  20
4. Index heavyweight confirmation                15
5. Moving average crossover                      10
6. RSI + MFI momentum                             10
7. Volume + IV spike                               5
8. Risk-reward ratio                               5

Scores are confluence agreement, NOT profit probability.
A score based on stale data is only the last available
actual-data snapshot. It is never a live trade signal.
"""

import math
import time
from datetime import datetime
from threading import Lock
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from . import oi_signal as shared
from .option_chain import get_dynamic_option_chain
from .chart_service import get_chart_data
from .chart_indicators import enrich


router = APIRouter()
_lock = Lock()
_cache = {}

ACTIONS = ("CALL BUY", "PUT BUY", "CALL SELL", "PUT SELL")

PARAMETERS = {
    "Spot price action / breakout": 20.0,
    "Spot + option VWAP": 15.0,
    "Change in OI": 20.0,
    "Index heavyweight confirmation": 15.0,
    "Moving average crossover": 10.0,
    "RSI + MFI momentum": 10.0,
    "Volume + IV spike": 5.0,
    "Risk-reward ratio": 5.0,
}

TOTAL_WEIGHT = 100.0
TIMEFRAME = "15m"
CANDLE_SECONDS = 900


# ---------------------------------------------------------
# RESPONSE MODELS
# ---------------------------------------------------------

class ParameterExplanation(BaseModel):
    name: str
    weight: float
    passed: bool | None
    detail: str
    evidence: Any | None = None
    actual_score: float | None = None
    max_score: float
    score_pct: float | None = None


class ActionCard(BaseModel):
    action: str
    score: float | None
    base_score: float | None
    matched_weight: float
    known_weight: float
    missing_weight: float
    coverage_pct: float
    excluded_parameters: list[str]
    partial: bool
    checks: list[ParameterExplanation]
    status: str
    trade_ready: bool
    profit_probability: float | None
    execution: dict[str, Any]
    oi_error: str | None = None


class UnifiedConfluenceResponse(BaseModel):
    source: str
    status: str
    symbol: str
    indicator_instrument: str
    timeframe: str
    expiry: str
    atm_strike: float
    spot: float | None
    quote_time: float | None
    fetched_at: int
    cards: list[ActionCard]
    parameter_weights: dict[str, float]
    note: str


# ---------------------------------------------------------
# COMMON HELPERS
# ---------------------------------------------------------

def numeric(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def clamp(value, low=0.0, high=1.0):
    return max(low, min(high, value))


def parameter(name, actual_score, detail, evidence=None):
    """Build a graded parameter result.

    actual_score=None means unavailable.
    Numeric scores are clamped to the parameter maximum.
    """

    maximum = PARAMETERS[name]

    if actual_score is not None:
        actual_score = round(
            clamp(float(actual_score), 0.0, maximum),
            2,
        )

        score_pct = round(
            actual_score / maximum * 100,
            2,
        )

        passed = actual_score >= maximum

    else:
        score_pct = None
        passed = None

    return {
        "name": name,
        "weight": maximum,
        "passed": passed,
        "detail": detail,
        "evidence": evidence,
        "actual_score": actual_score,
        "max_score": maximum,
        "score_pct": score_pct,
    }


def completed_candles(candles, now_epoch):
    result = []

    for candle in candles:
        candle_time = candle.get("time")

        if not numeric(candle_time):
            continue

        if candle_time + CANDLE_SECONDS <= now_epoch:
            result.append(candle)

    return sorted(result, key=lambda item: item["time"])


# ---------------------------------------------------------
# GRADED CONFLUENCE SCORING
# ---------------------------------------------------------

def score_parameters(action, checks, market_ready):
    """Calculate available parameter points and total percentage.

    Total score is calculated from actual available parameters.

    IMPORTANT:
    A stale market can still return the last available actual-data
    score for display. It can NEVER make trade_ready True.
    """

    known_weight = sum(
        item["max_score"]
        for item in checks
        if item["actual_score"] is not None
    )

    earned_weight = sum(
        item["actual_score"]
        for item in checks
        if item["actual_score"] is not None
    )

    missing = [
        item["name"]
        for item in checks
        if item["actual_score"] is None
    ]

    # Total percentage from available actual parameters.
    base_score = (
        round(earned_weight / known_weight * 100, 2)
        if known_weight > 0
        else None
    )

    # Show the available-data score even when market is stale.
    # It is a snapshot only, not a live trading signal.
    score = base_score

    # Stale market must never be trade-ready.
    ready = (
        market_ready
        and score is not None
        and score >= 78
        and known_weight >= 60
    )

    if ready:
        status = "STRONG CONFLUENCE — REVIEW"

    elif not market_ready:
        status = "NO TRADE — STALE DATA"

    elif known_weight < 60:
        status = "INSUFFICIENT DATA"

    elif score is not None and score >= 65:
        status = "WATCH ONLY"

    else:
        status = "NO TRADE"

    return {
        "action": action,
        "score": score,
        "base_score": base_score,
        "matched_weight": round(earned_weight, 2),
        "known_weight": round(known_weight, 2),
        "missing_weight": round(
            max(0.0, TOTAL_WEIGHT - known_weight),
            2,
        ),
        "coverage_pct": round(known_weight, 2),
        "excluded_parameters": missing,
        "partial": bool(missing),
        "checks": checks,
        "status": status,
        "trade_ready": ready,
        "profit_probability": None,
    }


# ---------------------------------------------------------
# OPEN INTEREST CONTEXT
# ---------------------------------------------------------

def get_oi_context(data, now_epoch):
    """Calculate latest same-basket direct-sum OI direction."""

    if data.get("weights") != [1, 1, 1]:
        raise ValueError("Direct-sum OI recorder required")

    points = data.get("points") or []

    if not points:
        raise ValueError("OI history unavailable")

    latest = points[-1]

    if not numeric(latest.get("time")):
        raise ValueError("Invalid OI timestamp")

    if not 0 <= now_epoch - latest["time"] <= 30:
        raise ValueError("OI data is stale")

    if not numeric(latest.get("put_change")):
        raise ValueError("Put OI change unavailable")

    if not numeric(latest.get("call_change")):
        raise ValueError("Call OI change unavailable")

    put_change = latest["put_change"]
    call_change = latest["call_change"]

    direction = (
        1 if put_change > call_change
        else -1 if call_change > put_change
        else 0
    )

    return {
        "put_change": put_change,
        "call_change": call_change,
        "direction": direction,
        "segment": latest.get("segment"),
        "time": latest["time"],
    }


# ---------------------------------------------------------
# ACTUAL KITE OPTION EXECUTION
# ---------------------------------------------------------

def get_execution(action, atm, step, contracts, quotes):
    """Reuse actual Kite bid/ask execution and defined-risk structures."""

    option_type = "CE" if action.startswith("CALL") else "PE"
    is_sell = action.endswith("SELL")
    strike_direction = 1 if option_type == "CE" else -1

    strikes = (
        [
            atm + strike_direction * step,
            atm + strike_direction * 2 * step,
        ]
        if is_sell
        else [atm]
    )

    legs = []
    net_credit = 0.0
    lot_size = None
    valid = True
    spreads = []

    for index, strike in enumerate(strikes):
        contract = contracts.get((float(strike), option_type))

        if not contract:
            return {
                "valid": False,
                "max_loss": None,
                "reason": "Listed option contract unavailable",
                "legs": [],
            }

        side = "SELL" if is_sell and index == 0 else "BUY"

        symbol = "NFO:" + contract["tradingsymbol"]
        quote = quotes.get(symbol, {})
        depth = quote.get("depth", {})

        bids = depth.get("buy") or []
        asks = depth.get("sell") or []

        bid = bids[0].get("price") if bids else None
        ask = asks[0].get("price") if asks else None

        if not (
            numeric(bid)
            and numeric(ask)
            and 0 < bid <= ask
        ):
            valid = False
            price = None
            spread = None

        else:
            price = bid if side == "SELL" else ask

            midpoint = (bid + ask) / 2

            spread = (
                (ask - bid) / midpoint * 100
                if midpoint > 0
                else None
            )

            net_credit += price if side == "SELL" else -price

        spreads.append(spread)

        current_lot = contract.get("lot_size")

        if (
            not numeric(current_lot)
            or current_lot <= 0
            or (
                lot_size is not None
                and lot_size != current_lot
            )
        ):
            valid = False

        lot_size = (
            current_lot
            if lot_size is None
            else lot_size
        )

        legs.append({
            "side": side,
            "type": option_type,
            "strike": strike,
            "symbol": contract["tradingsymbol"],
            "instrument_token": contract.get("instrument_token"),
            "price": price,
            "ltp": quote.get("last_price"),
        })

    if is_sell and not 0 < net_credit < step:
        valid = False

    if valid and lot_size:
        max_loss = (
            round((step - net_credit) * lot_size, 2)
            if is_sell
            else round(-net_credit * lot_size, 2)
        )
    else:
        max_loss = None

    return {
        "valid": valid,
        "legs": legs,
        "lot_size": lot_size,
        "max_loss": max_loss,
        "premium_credit": (
            round(net_credit, 2)
            if is_sell and valid
            else None
        ),
        "spread_pct": (
            max(spreads)
            if spreads and all(numeric(value) for value in spreads)
            else None
        ),
        "max_loss_basis": (
            "One-lot full premium at risk for buys; "
            "defined-width hedge loss for sells. "
            "Excludes charges and slippage."
        ),
    }


# ---------------------------------------------------------
# RISK-REWARD
# ---------------------------------------------------------

def risk_reward_parameter(execution):
    """No verified target means unavailable."""

    if not execution.get("valid"):
        return None, "Execution structure unavailable"

    return (
        None,
        "No verified target price or reward estimate is available. "
        "Risk-reward score excluded.",
    )


# ---------------------------------------------------------
# PARAMETER 1: SPOT PRICE ACTION / BREAKOUT (20)
# ---------------------------------------------------------

def spot_action_score(action, candles):
    bullish = action in ("CALL BUY", "PUT SELL")

    last = candles[-1]
    prior = candles[-6:-1]

    close = last.get("close")

    if (
        not numeric(close)
        or len(prior) != 5
        or not all(
            numeric(candle.get("high"))
            and numeric(candle.get("low"))
            for candle in prior
        )
    ):
        return None, "Completed candle structure unavailable", None

    range_high = max(candle["high"] for candle in prior)
    range_low = min(candle["low"] for candle in prior)

    total_range = range_high - range_low

    if total_range <= 0:
        return None, "Previous candle range is invalid", None

    # Position inside/beyond the previous five-candle range.
    if bullish:
        directional_position = (close - range_low) / total_range
    else:
        directional_position = (range_high - close) / total_range

    # 0 points at the adverse edge, 10 at midpoint,
    # 20 at the favorable edge or beyond.
    points = clamp(directional_position) * 20.0

    breakout = (
        close > range_high
        if bullish
        else close < range_low
    )

    detail = (
        f"Close={close}; previous range low={range_low}; "
        f"previous range high={range_high}; "
        f"breakout={breakout}; graded score={points:.2f}/20"
    )

    evidence = {
        "close": close,
        "range_low": range_low,
        "range_high": range_high,
        "breakout": breakout,
    }

    return points, detail, evidence


# ---------------------------------------------------------
# PARAMETER 3: CHANGE IN OI (20)
# ---------------------------------------------------------

def oi_action_score(action, oi):
    if oi is None:
        return None, "Fresh direct-sum OI unavailable", None

    bullish = action in ("CALL BUY", "PUT SELL")

    put_change = oi["put_change"]
    call_change = oi["call_change"]

    total_magnitude = abs(put_change) + abs(call_change)

    if total_magnitude <= 0:
        return 0.0, "Call and Put OI changes are both zero", {
            "put_change": put_change,
            "call_change": call_change,
        }

    # Positive means bullish OI direction.
    directional_difference = put_change - call_change

    if not bullish:
        directional_difference *= -1

    strength = clamp(
        directional_difference / total_magnitude
    )

    points = strength * 20.0

    detail = (
        f"Put change={put_change}; Call change={call_change}; "
        f"directional strength={strength:.4f}; "
        f"score={points:.2f}/20"
    )

    evidence = {
        "put_change": put_change,
        "call_change": call_change,
        "directional_strength": round(strength, 4),
    }

    return points, detail, evidence


# ---------------------------------------------------------
# PARAMETER 5: MOVING AVERAGE (10)
# ---------------------------------------------------------

def moving_average_score(action, indicators, close):
    bullish = action in ("CALL BUY", "PUT SELL")

    ema9 = indicators.get("ema9")
    ema21 = indicators.get("ema21")
    ema50 = indicators.get("ema50")

    wma8 = indicators.get("wma8")
    ma8 = indicators.get("ma8")

    def aligned(left, right):
        if not numeric(left) or not numeric(right):
            return None

        return left > right if bullish else left < right

    if all(
        numeric(value)
        for value in (ema9, ema21, ema50, close)
    ):
        checks = [
            aligned(ema9, ema21),
            aligned(close, ema50),
            aligned(ema9, ema50),
        ]

        points = sum(
            weight
            for passed, weight in zip(checks, (4.0, 3.0, 3.0))
            if passed
        )

        detail = (
            f"EMA9={ema9}; EMA21={ema21}; EMA50={ema50}; "
            f"close={close}; score={points:.2f}/10"
        )

        evidence = {
            "ema9": ema9,
            "ema21": ema21,
            "ema50": ema50,
            "close": close,
        }

        return points, detail, evidence

    if (
        numeric(wma8)
        and numeric(ma8)
        and numeric(close)
    ):
        checks = [
            aligned(wma8, ma8),
            aligned(close, wma8),
        ]

        points = sum(
            5.0 for passed in checks if passed
        )

        detail = (
            f"WMA8={wma8}; MA8={ma8}; close={close}; "
            f"EMA values unavailable; score={points:.2f}/10"
        )

        evidence = {
            "wma8": wma8,
            "ma8": ma8,
            "close": close,
        }

        return points, detail, evidence

    return None, "Moving average values unavailable", None


# ---------------------------------------------------------
# PARAMETER 6: RSI + MFI (10)
# ---------------------------------------------------------

def momentum_score(action, indicators):
    bullish = action in ("CALL BUY", "PUT SELL")

    rsi = indicators.get("rsi14")
    mfi = indicators.get("mfi14")

    if not numeric(rsi) or not numeric(mfi):
        return None, "RSI14 or actual-volume MFI14 unavailable", None

    # Normalize RSI and MFI into directional strengths.
    if bullish:
        rsi_strength = clamp((rsi - 50.0) / 20.0)
        mfi_strength = clamp((mfi - 50.0) / 50.0)
    else:
        rsi_strength = clamp((50.0 - rsi) / 20.0)
        mfi_strength = clamp((50.0 - mfi) / 50.0)

    points = (
        (rsi_strength + mfi_strength) / 2.0
    ) * 10.0

    detail = (
        f"RSI14={rsi:.2f}; MFI14={mfi:.2f}; "
        f"RSI strength={rsi_strength:.2f}; "
        f"MFI strength={mfi_strength:.2f}; "
        f"score={points:.2f}/10"
    )

    evidence = {
        "rsi14": rsi,
        "mfi14": mfi,
        "rsi_strength": round(rsi_strength, 4),
        "mfi_strength": round(mfi_strength, 4),
    }

    return points, detail, evidence


# ---------------------------------------------------------
# EIGHT PARAMETER CHECKS
# ---------------------------------------------------------

def build_checks(
    action,
    candles,
    indicators,
    oi,
    chain,
    execution,
):
    close = candles[-1].get("close")

    # 1. Spot price action / breakout.
    spot_points, spot_detail, spot_evidence = (
        spot_action_score(action, candles)
    )

    # 2. Spot + option VWAP.
    # Both actual spot VWAP and option premium VWAP are required.
    vwap_points = None

    vwap_detail = (
        "N/A: actual spot VWAP and option premium VWAP "
        "confirmation are not both available."
    )

    # 3. Change in OI.
    oi_points, oi_detail, oi_evidence = (
        oi_action_score(action, oi)
    )

    # 4. Index heavyweight confirmation.
    heavyweight_points = None

    heavyweight_detail = (
        "N/A: official constituent weights and synchronized "
        "heavyweight price contributions are not configured."
    )

    # 5. Moving average crossover.
    ma_points, ma_detail, ma_evidence = (
        moving_average_score(action, indicators, close)
    )

    # 6. RSI + MFI momentum.
    momentum_points, momentum_detail, momentum_evidence = (
        momentum_score(action, indicators)
    )

    # 7. Volume + IV spike.
    # Volume alone cannot score this combined parameter.
    volume_points = None

    volume = candles[-1].get("volume")

    previous_volumes = [
        candle.get("volume")
        for candle in candles[-21:-1]
    ]

    if (
        numeric(volume)
        and len(previous_volumes) >= 10
        and all(numeric(value) for value in previous_volumes)
    ):
        average_volume = sum(previous_volumes) / len(previous_volumes)

        volume_detail = (
            f"Latest volume={volume}; "
            f"20-bar average={average_volume:.2f}; "
            "N/A because historical IV spike confirmation "
            "is unavailable."
        )
    else:
        volume_detail = (
            "N/A: actual historical volume comparison and "
            "historical IV confirmation are required."
        )

    # 8. Risk-reward.
    rr_points, rr_detail = risk_reward_parameter(execution)

    return [
        parameter(
            "Spot price action / breakout",
            spot_points,
            spot_detail,
            spot_evidence,
        ),
        parameter(
            "Spot + option VWAP",
            vwap_points,
            vwap_detail,
        ),
        parameter(
            "Change in OI",
            oi_points,
            oi_detail,
            oi_evidence,
        ),
        parameter(
            "Index heavyweight confirmation",
            heavyweight_points,
            heavyweight_detail,
        ),
        parameter(
            "Moving average crossover",
            ma_points,
            ma_detail,
            ma_evidence,
        ),
        parameter(
            "RSI + MFI momentum",
            momentum_points,
            momentum_detail,
            momentum_evidence,
        ),
        parameter(
            "Volume + IV spike",
            volume_points,
            volume_detail,
        ),
        parameter(
            "Risk-reward ratio",
            rr_points,
            rr_detail,
        ),
    ]


# ---------------------------------------------------------
# API ENDPOINT
# ---------------------------------------------------------

@router.get(
    "/api/signals/unified-confluence",
    response_model=UnifiedConfluenceResponse,
)
def unified_confluence(
    expiry: str | None = Query(None),
):
    """Return four actions with eight graded parameters."""

    with _lock:
        cache_key = expiry
        cached = _cache.get(cache_key)

        if (
            cached
            and time.monotonic() - cached[0] < 5
        ):
            return cached[1]

        try:
            now = datetime.now(shared.IST)
            epoch = now.timestamp()

            # ---------------------------------------------
            # ACTUAL KITE OPTION CHAIN
            # ---------------------------------------------

            chain = get_dynamic_option_chain(
                "NIFTY",
                expiry,
                3,
            )

            # ---------------------------------------------
            # ACTUAL KITE FUTURES CHART
            # ---------------------------------------------

            chart = get_chart_data(
                symbol="NIFTY_FUT",
                timeframe=TIMEFRAME,
                count=500,
                session=False,
            )

            if (
                chart.get("source") != "kite"
                or chart.get("symbol") != "NIFTY_FUT"
            ):
                raise HTTPException(
                    503,
                    "Actual Kite NIFTY futures candles required.",
                )

            candles = completed_candles(
                chart.get("candles", []),
                epoch,
            )

            if len(candles) < 55:
                raise HTTPException(
                    503,
                    "Insufficient completed 15-minute candles.",
                )

            # ---------------------------------------------
            # INDICATORS
            # ---------------------------------------------

            computed = enrich(
                {
                    "candles": candles,
                    "timeframe": TIMEFRAME,
                    "indicators": {},
                },
                volume_supported=True,
            )

            indicators = computed["indicators"]
            last = candles[-1]

            # ---------------------------------------------
            # MARKET FRESHNESS
            # ---------------------------------------------

            spot_time = chain.get("spot_quote_at")

            chart_age = (
                epoch - (last["time"] + CANDLE_SECONDS)
            )

            market_ready = (
                chain.get("status") == "fresh"
                and numeric(spot_time)
                and -5 <= epoch - spot_time <= 90
                and 0 <= chart_age <= CANDLE_SECONDS
                and datetime.fromtimestamp(
                    last["time"],
                    shared.IST,
                ).date() == now.date()
            )

            # ---------------------------------------------
            # OI RECORDER
            # ---------------------------------------------

            oi = None
            oi_error = None

            try:
                from .session_recorder import recorder

                oi_data = recorder.read(
                    "NIFTY",
                    chain["selected_expiry"],
                    3,
                    0,
                )

                oi_time = oi_data.get("quote_time")

                if (
                    oi_data.get("status") != "fresh"
                    or not numeric(oi_time)
                    or not -5 <= epoch - oi_time <= 30
                ):
                    raise ValueError("OI recorder is stale")

                oi = get_oi_context(
                    oi_data,
                    epoch,
                )

            except Exception as exc:
                oi_error = str(exc)

            # ---------------------------------------------
            # OPTION CONTRACTS
            # ---------------------------------------------

            atm = float(chain["atm_strike"])
            rows = chain["strikes"]

            ladder = sorted({
                float(row["strike"])
                for row in rows
                if numeric(row.get("strike"))
            })

            gaps = [
                right - left
                for left, right in zip(
                    ladder,
                    ladder[1:],
                )
                if right > left
            ]

            if not gaps:
                raise HTTPException(
                    503,
                    "Listed option strike interval unavailable.",
                )

            step = min(gaps)

            selected_expiry = datetime.strptime(
                chain["selected_expiry"],
                "%d-%b-%Y",
            ).date()

            kite = shared.kite_client()

            with shared.lock:
                listed = shared.instruments(
                    kite,
                    now.date(),
                )

            contracts = {
                (
                    float(item["strike"]),
                    item["instrument_type"],
                ): item
                for item in listed
                if (
                    item.get("name") == "NIFTY"
                    and item.get("instrument_type") in ("CE", "PE")
                    and shared.expiry_date(item["expiry"])
                    == selected_expiry
                )
            }

            wanted = {
                (atm, "CE"),
                (atm, "PE"),
                (atm + step, "CE"),
                (atm + 2 * step, "CE"),
                (atm - step, "PE"),
                (atm - 2 * step, "PE"),
            }

            missing_contracts = [
                key
                for key in wanted
                if key not in contracts
            ]

            quote_symbols = [
                "NFO:" + contracts[key]["tradingsymbol"]
                for key in wanted
                if key in contracts
            ]

            raw_quotes = (
                kite.quote(quote_symbols)
                if quote_symbols
                else {}
            )

            if (
                missing_contracts
                or len(raw_quotes) != len(wanted)
            ):
                market_ready = False

            # ---------------------------------------------
            # OPTION QUOTE FRESHNESS
            # ---------------------------------------------

            for quote in raw_quotes.values():
                try:
                    quote_time = shared.provider_time(
                        quote.get("timestamp")
                    )

                    if (
                        not numeric(quote_time)
                        or not -5 <= epoch - quote_time <= 90
                    ):
                        market_ready = False

                except Exception:
                    market_ready = False

            # ---------------------------------------------
            # BUILD FOUR ACTION CARDS
            # ---------------------------------------------

            cards = []

            for action in ACTIONS:
                execution = get_execution(
                    action,
                    atm,
                    step,
                    contracts,
                    raw_quotes,
                )

                checks = build_checks(
                    action,
                    candles,
                    indicators,
                    oi,
                    chain,
                    execution,
                )

                card_result = score_parameters(
                    action,
                    checks,
                    market_ready,
                )

                card_result["execution"] = execution
                card_result["oi_error"] = oi_error

                cards.append(card_result)

            # ---------------------------------------------
            # API RESPONSE
            # ---------------------------------------------

            result = {
                "source": "kite",
                "status": (
                    "fresh"
                    if market_ready
                    else "stale"
                ),
                "symbol": "NIFTY",
                "indicator_instrument": "NIFTY_FUT",
                "timeframe": TIMEFRAME,
                "expiry": chain["selected_expiry"],
                "atm_strike": atm,
                "spot": chain.get(
                    "spot",
                    chain.get("spot_price"),
                ),
                "quote_time": spot_time,
                "fetched_at": int(epoch),
                "cards": cards,
                "parameter_weights": PARAMETERS,
                "note": (
                    "Graded eight-parameter confluence score. "
                    "Each available parameter returns actual_score, "
                    "max_score and score_pct. Missing parameters "
                    "are excluded from the denominator. A stale "
                    "market may display the last available actual "
                    "Kite data snapshot, but trade_ready remains "
                    "false. Spot and option VWAP, official heavyweight "
                    "contribution, historical IV spike, and verified "
                    "target-based risk-reward remain unavailable until "
                    "their actual data sources are implemented. "
                    "A confluence score is not a probability of profit. "
                    "This endpoint is separate from the existing "
                    "trade-setups and recorder."
                ),
            }

            _cache[cache_key] = (
                time.monotonic(),
                result,
            )

            return result

        except HTTPException:
            raise

        except Exception:
            raise HTTPException(
                503,
                "Unified confluence inputs unavailable. Check Kite "
                "authentication, live option chain, futures candles, "
                "and OI recorder.",
            ) from None
