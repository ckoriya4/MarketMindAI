
"""Unified 8-parameter confluence engine.

Uses actual Kite data only.
Does not modify the existing trade_setups engine.
Missing data is excluded, never fabricated.

Initial implementation:
1. Spot price action / breakout                 20%
2. Spot + option VWAP                            15%
3. Change in OI                                  20%
4. Index heavyweight confirmation                15%
5. Moving average crossover                      10%
6. RSI + MFI momentum                             10%
7. Volume + IV spike                               5%
8. Risk-reward ratio                               5%

Important:
- Option premium VWAP is unavailable until actual intraday
  option-volume history is implemented.
- Official index-weighted heavyweight confirmation is
  unavailable until verified constituent weights exist.
- Historical IV spike is unavailable without historical IV.
- Missing parameters are excluded from the denominator.
- Scores are confluence agreement, NOT profit probability.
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
# SWAGGER RESPONSE MODELS
# ---------------------------------------------------------

class ParameterExplanation(BaseModel):
    name: str
    weight: float
    passed: bool | None
    detail: str
    evidence: Any | None = None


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


def parameter(name, passed, detail, evidence=None):
    return {
        "name": name,
        "weight": PARAMETERS[name],
        "passed": passed,
        "detail": detail,
        "evidence": evidence,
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
# CONFLUENCE SCORING
# ---------------------------------------------------------

def score_parameters(action, checks, market_ready):
    known_weight = sum(
        item["weight"]
        for item in checks
        if item["passed"] is not None
    )

    earned_weight = sum(
        item["weight"]
        for item in checks
        if item["passed"] is True
    )

    missing = [
        item["name"]
        for item in checks
        if item["passed"] is None
    ]

    base_score = (
        round(earned_weight / known_weight * 100, 2)
        if known_weight > 0
        else None
    )

    score = base_score if market_ready else None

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
        "base_score": base_score if market_ready else None,
        "matched_weight": round(earned_weight, 2),
        "known_weight": round(known_weight, 2),
        "missing_weight": round(100 - known_weight, 2),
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
    """Do not invent a target; no target means unavailable."""

    if not execution.get("valid"):
        return None, "Execution structure unavailable"

    return (
        None,
        "No verified target price or reward estimate is available. "
        "Risk-reward score excluded.",
    )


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
    bullish = action in ("CALL BUY", "PUT SELL")
    direction = 1 if bullish else -1

    last = candles[-1]
    prior = candles[-6:-1]

    close = last.get("close")
    high = last.get("high")

    ema9 = indicators.get("ema9")
    ema21 = indicators.get("ema21")
    ema50 = indicators.get("ema50")

    wma8 = indicators.get("wma8")
    ma8 = indicators.get("ma8")

    rsi = indicators.get("rsi14")
    mfi = indicators.get("mfi14")

    vwap = indicators.get("vwap")

    volume = last.get("volume")

    previous_volumes = [
        candle.get("volume")
        for candle in candles[-21:-1]
    ]

    # 1. Spot price action / breakout.
    if (
        numeric(close)
        and numeric(high)
        and len(prior) == 5
        and all(numeric(candle.get("high")) for candle in prior)
        and all(numeric(candle.get("low")) for candle in prior)
    ):
        if bullish:
            breakout = close > max(
                candle["high"] for candle in prior
            )
        else:
            breakout = close < min(
                candle["low"] for candle in prior
            )

        price_detail = (
            "Completed 15-minute NIFTY futures close compared "
            "with previous five completed bars"
        )

    else:
        breakout = None
        price_detail = "Completed candle structure unavailable"

    # 2. Spot + option VWAP.
    # Do not award points for futures VWAP alone.
    # Both actual spot VWAP and actual option premium VWAP
    # must be implemented before this parameter is scored.
    vwap_pass = None

    vwap_detail = (
        "Excluded: actual spot VWAP and option premium VWAP "
        "confirmation are not both available. "
        f"NIFTY futures VWAP currently reported={vwap}."
    )

    # 3. Direct-sum OI.
    if oi is None:
        oi_pass = None
        oi_detail = "Fresh direct-sum OI unavailable"

    else:
        oi_pass = oi["direction"] == direction

        oi_detail = (
            f"Put change={oi['put_change']}; "
            f"Call change={oi['call_change']}"
        )

    # 4. Index heavyweight confirmation.
    heavyweight_pass = None

    heavyweight_detail = (
        "Official constituent weights and synchronized "
        "heavyweight price contributions are not configured"
    )

    # 5. Moving average crossover.
    if all(
        numeric(value)
        for value in (ema9, ema21, ema50, close)
    ):
        ma_pass = (
            ema9 > ema21 and close > ema50
            if bullish
            else ema9 < ema21 and close < ema50
        )

        ma_detail = (
            "EMA9 / EMA21 direction confirmed against EMA50"
        )

    elif (
        numeric(wma8)
        and numeric(ma8)
        and numeric(close)
    ):
        ma_pass = (
            wma8 > ma8 and close > wma8
            if bullish
            else wma8 < ma8 and close < wma8
        )

        ma_detail = (
            "WMA8 / MA8 alignment; EMA confirmation unavailable"
        )

    else:
        ma_pass = None
        ma_detail = "Moving average values unavailable"

    # 6. RSI + MFI momentum.
    if numeric(rsi) and numeric(mfi):
        momentum_pass = (
            50 < rsi < 70 and mfi > 50
            if bullish
            else 30 < rsi < 50 and mfi < 50
        )

        momentum_detail = (
            f"RSI14={rsi:.2f}; MFI14={mfi:.2f}"
        )

    else:
        momentum_pass = None
        momentum_detail = (
            "RSI14 or actual-volume MFI14 unavailable"
        )

    # 7. Volume + IV spike.
    # Volume spike alone is not enough to score this parameter.
    # Historical IV comparison must also be available.
    if (
        numeric(volume)
        and len(previous_volumes) >= 10
        and all(numeric(value) for value in previous_volumes)
    ):
        average_volume = (
            sum(previous_volumes) / len(previous_volumes)
        )

        volume_spike = (
            volume > average_volume * 1.5
            if average_volume > 0
            else None
        )

        volume_detail = (
            f"Latest volume={volume}; "
            f"20-bar average={average_volume:.2f}; "
            f"volume spike={volume_spike}. "
            "Excluded because historical IV spike confirmation "
            "is unavailable."
        )

    else:
        volume_detail = (
            "Actual historical volume comparison unavailable; "
            "historical IV spike unavailable."
        )

    volume_pass = None

    # 8. Risk-reward.
    rr_pass, rr_detail = risk_reward_parameter(execution)

    return [
        parameter(
            "Spot price action / breakout",
            breakout,
            price_detail,
        ),
        parameter(
            "Spot + option VWAP",
            vwap_pass,
            vwap_detail,
        ),
        parameter(
            "Change in OI",
            oi_pass,
            oi_detail,
        ),
        parameter(
            "Index heavyweight confirmation",
            heavyweight_pass,
            heavyweight_detail,
        ),
        parameter(
            "Moving average crossover",
            ma_pass,
            ma_detail,
        ),
        parameter(
            "RSI + MFI momentum",
            momentum_pass,
            momentum_detail,
        ),
        parameter(
            "Volume + IV spike",
            volume_pass,
            volume_detail,
        ),
        parameter(
            "Risk-reward ratio",
            rr_pass,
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
    """Return all four actions with eight parameter explanations."""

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

                result = score_parameters(
                    action,
                    checks,
                    market_ready,
                )

                result["execution"] = execution
                result["oi_error"] = oi_error

                cards.append(result)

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
                    "Eight-parameter confluence score. Missing "
                    "parameters are excluded from the denominator. "
                    "Spot and option premium VWAP, official heavyweight "
                    "contribution, historical IV spike, and verified "
                    "target-based risk-reward are not yet available "
                    "and therefore receive no points. A score is "
                    "not a probability of profit. This endpoint is "
                    "separate from the existing trade-setups and "
                    "Excel recorder."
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
