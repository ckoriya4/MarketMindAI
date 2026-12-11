
import { useMemo } from "react";
import type { ChartStats } from "./IndicatorCandleChart";

interface StrikeItem {
    call_oi_chg: number | null;
    put_oi_chg: number | null;
}

interface SignalChain {
    strikes: StrikeItem[];
    all_expiry_call_oi_change?: number | null;
    all_expiry_put_oi_change?: number | null;
    all_expiry_call_oi_change_formatted?: string;
    all_expiry_put_oi_change_formatted?: string;
    all_expiry_contracts_total?: number;
    all_expiry_call_contracts_total?: number;
    all_expiry_put_contracts_total?: number;
    all_expiry_call_baselines_ready?: number;
    all_expiry_put_baselines_ready?: number;
    all_expiry_baselines_ready?: number;
    all_expiry_baselines_complete?: boolean;
    all_expiry_oi_change_status?: string;
}

interface Props {
    stats: ChartStats | null;
    chain: SignalChain | null;
    stocks: string[][];
    stockMetadata: Record<
        string,
        { change_pct?: number | null; sector?: string }
    >;
}

type FilterStatus = "PASS" | "FAIL" | "WAITING";
type Signal = "CALL BUY" | "PUT BUY" | "WATCH CALL" | "WATCH PUT" | "HOLD";

interface Filter {
    name: string;
    detail: string;
    callStatus: FilterStatus;
    putStatus: FilterStatus;
}

export default function CrossoverSignalPanel({
    stats,
    chain,
    stocks,
    stockMetadata
}: Props) {
    const result = useMemo(() => {
        const getNumber = (value: unknown): number | null =>
            typeof value === "number" && Number.isFinite(value)
                ? value
                : null;

        const getChange = (row: string[]) => {
            const symbol = String(row[0] ?? "").toUpperCase();
            const metadataValue = stockMetadata[symbol]?.change_pct;

            if (
                typeof metadataValue === "number" &&
                Number.isFinite(metadataValue)
            ) {
                return metadataValue;
            }

            const parsed = Number(
                String(row[2] ?? "").replace(/[%+,]/g, "").trim()
            );

            return Number.isFinite(parsed) ? parsed : null;
        };

        const validChanges = stocks
            .map(row => ({
                symbol: String(row[0] ?? "")
                    .toUpperCase()
                    .replace(/[^A-Z]/g, ""),
                change: getChange(row)
            }))
            .filter(
                (row): row is {
                    symbol: string;
                    change: number;
                } =>
                    row.symbol.length > 0 &&
                    row.change !== null
            );

        const advances = validChanges.filter(
            row => row.change > 0
        ).length;

        const declines = validChanges.filter(
            row => row.change < 0
        ).length;

        const netBreadth = advances - declines;

        // 1. Top-weighted stocks: all three must agree directionally.
        const leaders = [
            "HDFCBANK",
            "RELIANCE",
            "ICICIBANK"
        ];

        const leaderRows = leaders.map(symbol =>
            validChanges.find(
                row => row.symbol.includes(symbol)
            )
        );

        const leadersAvailable = leaderRows.every(Boolean);

        const callLeaderStatus: FilterStatus = !leadersAvailable
            ? "WAITING"
            : leaderRows.every(row => row!.change > 0)
                ? "PASS"
                : "FAIL";

        const putLeaderStatus: FilterStatus = !leadersAvailable
            ? "WAITING"
            : leaderRows.every(row => row!.change < 0)
                ? "PASS"
                : "FAIL";

        // 2. Advance/decline uses NET breadth, not raw advances/declines.
        const breadthAvailable = validChanges.length >= 35;

        const callBreadthStatus: FilterStatus = !breadthAvailable
            ? "WAITING"
            : netBreadth >= 35
                ? "PASS"
                : "FAIL";

        const putBreadthStatus: FilterStatus = !breadthAvailable
            ? "WAITING"
            : netBreadth <= -35
                ? "PASS"
                : "FAIL";

        // 3. MFI: 50 is neutral; above is CALL bias, below is PUT bias.
        const mfiValue = getNumber(stats?.mfi14);

        const mfiSignal = typeof stats?.mfi_signal === "string"
            ? stats.mfi_signal.toUpperCase()
            : null;

        const callMfiStatus: FilterStatus = mfiValue === null
            ? "WAITING"
            : mfiValue > 50
                ? "PASS"
                : "FAIL";

        const putMfiStatus: FilterStatus = mfiValue === null
            ? "WAITING"
            : mfiValue < 50
                ? "PASS"
                : "FAIL";

        let mfiDetail = "Waiting for actual MFI data";

        if (mfiValue !== null) {
            const zone = mfiValue > 50
                ? "CALL bias"
                : mfiValue < 50
                    ? "PUT bias"
                    : "Neutral";

            mfiDetail =
                `MFI ${mfiValue.toFixed(2)} · ${zone} · CALL > 50 · PUT < 50`;

            if (mfiSignal && mfiSignal !== "UNAVAILABLE") {
                mfiDetail += ` · ${mfiSignal}`;
            }
        }

        // 4. PVT trend: direction and position versus its signal line.
        const pvtValue = getNumber(stats?.pvt);
        const pvtPrevious = getNumber(stats?.pvt_previous);
        const pvtSignalLine = getNumber(stats?.pvt_signal_line);

        const pvtAvailable =
            pvtValue !== null &&
            pvtPrevious !== null &&
            pvtSignalLine !== null;

        const callPvtStatus: FilterStatus = !pvtAvailable
            ? "WAITING"
            : pvtValue! > pvtPrevious! &&
                pvtValue! > pvtSignalLine!
                ? "PASS"
                : "FAIL";

        const putPvtStatus: FilterStatus = !pvtAvailable
            ? "WAITING"
            : pvtValue! < pvtPrevious! &&
                pvtValue! < pvtSignalLine!
                ? "PASS"
                : "FAIL";

        const pvtDetail = pvtAvailable
            ? `PVT ${pvtValue!.toFixed(2)} · Previous ${pvtPrevious!.toFixed(2)} · EMA9 ${pvtSignalLine!.toFixed(2)} · ${pvtValue! > pvtPrevious! ? "rising" : pvtValue! < pvtPrevious! ? "falling" : "flat"}`
            : "Waiting for current/previous PVT and PVT signal-line data";

        // 5. VWAP position. Repeated VWAP crosses are not inferred here.
        const ltp = getNumber(stats?.ltp);
        const vwap = getNumber(stats?.vwap);

        const vwapAvailable =
            ltp !== null &&
            vwap !== null;

        const callVwapStatus: FilterStatus = !vwapAvailable
            ? "WAITING"
            : ltp! > vwap!
                ? "PASS"
                : "FAIL";

        const putVwapStatus: FilterStatus = !vwapAvailable
            ? "WAITING"
            : ltp! < vwap!
                ? "PASS"
                : "FAIL";

        const vwapDetail = vwapAvailable
            ? `Price ${ltp!.toFixed(2)} · VWAP ${vwap!.toFixed(2)}`
            : "Waiting for actual contract price and VWAP";

        // 6. Separate 15-minute EMA trend.
        const trend15Ema9 = getNumber(stats?.trend15_ema9);
        const trend15Ema21 = getNumber(stats?.trend15_ema21);

        const trend15Available =
            trend15Ema9 !== null &&
            trend15Ema21 !== null;

        const callTrendStatus: FilterStatus = !trend15Available
            ? "WAITING"
            : trend15Ema9! > trend15Ema21!
                ? "PASS"
                : "FAIL";

        const putTrendStatus: FilterStatus = !trend15Available
            ? "WAITING"
            : trend15Ema9! < trend15Ema21!
                ? "PASS"
                : "FAIL";

        const filters: Filter[] = [
            {
                name: "Top-weighted stocks",
                detail: leadersAvailable
                    ? "HDFC Bank, Reliance and ICICI Bank · All three must agree"
                    : "Waiting for HDFC Bank, Reliance and ICICI Bank quotes",
                callStatus: callLeaderStatus,
                putStatus: putLeaderStatus
            },
            {
                name: "Advance / Decline",
                detail: `${advances} advances · ${declines} declines · Net ${netBreadth >= 0 ? "+" : ""}${netBreadth} · Required net ±35`,
                callStatus: callBreadthStatus,
                putStatus: putBreadthStatus
            },
            {
                name: "Money Flow Index",
                detail: mfiDetail,
                callStatus: callMfiStatus,
                putStatus: putMfiStatus
            },
            {
                name: "Price Volume Trend",
                detail: pvtDetail,
                callStatus: callPvtStatus,
                putStatus: putPvtStatus
            },
            {
                name: "VWAP",
                detail: vwapDetail,
                callStatus: callVwapStatus,
                putStatus: putVwapStatus
            },
            {
                name: "15-minute trend",
                detail: trend15Available
                    ? `15m EMA9 ${trend15Ema9!.toFixed(2)} · EMA21 ${trend15Ema21!.toFixed(2)}`
                    : "Waiting for separate 15-minute trend confirmation",
                callStatus: callTrendStatus,
                putStatus: putTrendStatus
            }
        ];

        const count = (
            direction: "call" | "put",
            status: FilterStatus
        ) =>
            filters.filter(filter =>
                (
                    direction === "call"
                        ? filter.callStatus
                        : filter.putStatus
                ) === status
            ).length;

        const callPassed = count("call", "PASS");
        const putPassed = count("put", "PASS");

        const callWaiting = count("call", "WAITING");
        const putWaiting = count("put", "WAITING");

        const callFailed = count("call", "FAIL");
        const putFailed = count("put", "FAIL");

        // WMA8/MA8 cross is a separate trigger, not a seventh score filter.
        const crossoverDirection = stats?.crossover_direction ?? "NONE";

        const quoteTime = getNumber(stats?.quote_time);

        const quoteFresh =
            stats?.quote_status === "fresh" &&
            quoteTime !== null &&
            Date.now() / 1000 - quoteTime <= 90;

        const closedCandle =
            stats?.last_candle_closed === true;

        const timeframe15 =
            String(stats?.chart_timeframe ?? "").toLowerCase() === "15m";

        const crossoverConfirmed =
            stats?.crossover_confirmed === true &&
            quoteFresh &&
            closedCandle &&
            timeframe15 &&
            (
                crossoverDirection === "BULLISH" ||
                crossoverDirection === "BEARISH"
            );

        const indiaClock = new Intl.DateTimeFormat("en-GB", {
            timeZone: "Asia/Kolkata",
            hour: "2-digit",
            minute: "2-digit",
            hour12: false
        }).format(new Date());

        const [indiaHour, indiaMinute] = indiaClock
            .split(":")
            .map(Number);

        const indiaMinutes =
            indiaHour * 60 + indiaMinute;

        const afterThreePm =
            indiaMinutes >= 15 * 60;

        const afterMarketClose =
            indiaMinutes >= 15 * 60 + 30;

        const callCorePass =
            callLeaderStatus === "PASS" &&
            callPvtStatus === "PASS";

        const putCorePass =
            putLeaderStatus === "PASS" &&
            putPvtStatus === "PASS";

        const callEntryReady =
            callPassed >= 5 &&
            callWaiting === 0 &&
            callCorePass &&
            crossoverConfirmed &&
            crossoverDirection === "BULLISH" &&
            !afterMarketClose;

        const putEntryReady =
            putPassed >= 5 &&
            putWaiting === 0 &&
            putCorePass &&
            crossoverConfirmed &&
            crossoverDirection === "BEARISH" &&
            !afterMarketClose;

        let signal: Signal = "HOLD";

        if (callEntryReady && !putEntryReady) {
            signal = "CALL BUY";
        } else if (putEntryReady && !callEntryReady) {
            signal = "PUT BUY";
        } else if (
            callPassed >= 3 &&
            callPassed <= 4 &&
            callPassed > putPassed
        ) {
            signal = "WATCH CALL";
        } else if (
            putPassed >= 3 &&
            putPassed <= 4 &&
            putPassed > callPassed
        ) {
            signal = "WATCH PUT";
        } else if (
            callPassed >= 5 &&
            callPassed > putPassed &&
            !callEntryReady
        ) {
            signal = "WATCH CALL";
        } else if (
            putPassed >= 5 &&
            putPassed > callPassed &&
            !putEntryReady
        ) {
            signal = "WATCH PUT";
        }

        const displayPassed =
            signal.includes("PUT")
                ? putPassed
                : callPassed;

        const displayWaiting =
            signal.includes("PUT")
                ? putWaiting
                : callWaiting;

        const displayFailed =
            signal.includes("PUT")
                ? putFailed
                : callFailed;

        // Full-expiry OI values are supplied by the backend.
        // Do not sum visible strikes here.
        const callOiChange = getNumber(
            chain?.all_expiry_call_oi_change
        );

        const putOiChange = getNumber(
            chain?.all_expiry_put_oi_change
        );

        const oiAvailable =
            callOiChange !== null &&
            putOiChange !== null;

        const oiStatus =
            chain?.all_expiry_oi_change_status ??
            "loading / unavailable";

        const oiBaselinesReady =
            chain?.all_expiry_baselines_ready ?? 0;

        const oiContractsTotal =
            chain?.all_expiry_contracts_total ?? 0;

        const dataQuality = !stats
            ? "Waiting for chart data"
            : !quoteFresh
                ? "Kite quote stale / timestamp unavailable"
                : !closedCandle
                    ? "Latest candle is still forming"
                    : !timeframe15
                        ? "Select the 15-minute chart"
                        : crossoverDirection === "NONE"
                            ? "No fresh MA8/WMA8 crossover on latest closed candle"
                            : crossoverConfirmed
                                ? `${crossoverDirection} MA8/WMA8 crossover confirmed on closed 15m candle`
                                : "Crossover confirmation unavailable";

        return {
            filters,
            advances,
            declines,
            netBreadth,
            callPassed,
            putPassed,
            callWaiting,
            putWaiting,
            callFailed,
            putFailed,
            displayPassed,
            displayWaiting,
            displayFailed,
            signal,
            crossoverDirection,
            crossoverConfirmed,
            dataQuality,
            afterThreePm,
            afterMarketClose,
            callOiChange,
            putOiChange,
            oiAvailable,
            oiStatus,
            oiBaselinesReady,
            oiContractsTotal
        };
    }, [stats, chain, stocks, stockMetadata]);

    const signalColor =
        result.signal === "CALL BUY"
            ? "#00d6a3"
            : result.signal === "PUT BUY"
                ? "#ff4566"
                : result.signal === "WATCH CALL"
                    ? "#54b8ff"
                    : result.signal === "WATCH PUT"
                        ? "#d69cff"
                        : "#f5b82e";

    const strength =
        result.signal === "CALL BUY" ||
            result.signal === "PUT BUY"
            ? result.displayPassed === 6
                ? "VERY STRONG"
                : "STRONG"
            : result.signal.startsWith("WATCH")
                ? "WATCH ONLY · NO ENTRY"
                : "NO TRADE";

    return (
        <section className="panel crossover-signal-panel">
            <div className="panel-title">
                <span>
                    <i className="live-dot" />
                    NIFTY 50 WMA 8 / MA 8 CROSSOVER SIGNAL
                </span>
            </div>

            <div className="crossover-signal-main">
                <div
                    className="crossover-direction"
                    style={{ borderColor: signalColor }}
                >
                    <small>TRADE SIGNAL</small>
                    <strong style={{ color: signalColor }}>
                        {result.signal}
                    </strong>
                    <span>{strength}</span>
                </div>

                <div className="crossover-score">
                    <small>FILTER SCORE</small>
                    <strong>
                        {result.callPassed}/6 CALL · {result.putPassed}/6 PUT
                    </strong>
                    <span>
                        {result.displayWaiting} selected-side filters waiting
                    </span>
                </div>
            </div>

            <div className="crossover-filter-list">
                {result.filters.map((filter, index) => {
                    const status: FilterStatus =
                        filter.callStatus === "PASS" ||
                            filter.putStatus === "PASS"
                            ? "PASS"
                            : filter.callStatus === "WAITING" ||
                                filter.putStatus === "WAITING"
                                ? "WAITING"
                                : "FAIL";

                    const detail =
                        `${filter.detail} · CALL: ${filter.callStatus} · PUT: ${filter.putStatus}`;

                    return (
                        <div
                            className="crossover-filter-row"
                            key={filter.name}
                        >
                            <span className="crossover-filter-number">
                                {index + 1}
                            </span>

                            <div className="crossover-filter-info">
                                <strong>{filter.name}</strong>
                                <small>{detail}</small>
                            </div>

                            <b
                                className={
                                    `crossover-filter-status ${status.toLowerCase()}`
                                }
                            >
                                {status}
                            </b>
                        </div>
                    );
                })}
            </div>

            <div className="crossover-market-context">
                <div>
                    <span>ADVANCES</span>
                    <strong className="positive">
                        {result.advances}
                    </strong>
                </div>

                <div>
                    <span>DECLINES</span>
                    <strong className="negative">
                        {result.declines}
                    </strong>
                </div>

                <div>
                    <span>CALL OI CHANGE · FULL EXPIRY</span>
                    <strong>
                        {result.callOiChange !== null
                            ? result.callOiChange.toLocaleString("en-IN")
                            : "—"}
                    </strong>
                </div>

                <div>
                    <span>PUT OI CHANGE · FULL EXPIRY</span>
                    <strong>
                        {result.putOiChange !== null
                            ? result.putOiChange.toLocaleString("en-IN")
                            : "—"}
                    </strong>
                </div>
            </div>

            <div className="crossover-signal-footer">
                <strong>{result.dataQuality}</strong>
                <br />

                6/6: Very Strong · 5/6: Strong only when top-weighted stocks and PVT pass · 3–4/6: Watch only · 0–2/6: No trade.
                <br />

                Entry requires a fresh closed-candle 15m MA8/WMA8 cross, at least 5/6 directional filters, and Top-weighted stocks + PVT PASS.

                {result.afterThreePm
                    ? " After 3:00 PM IST, the 5/6 minimum remains mandatory."
                    : ""}

                {result.afterMarketClose
                    ? " Market session has ended; new entries are blocked."
                    : ""}

                <br />

                OI totals are context only; aggregate OI change is not treated as confirmed writing/unwinding.

                <br />

                <strong>
                    Full-expiry OI baseline:
                </strong>{" "}
                {result.oiStatus === "ready"
                    ? "Ready"
                    : "Loading / unavailable"}{" "}
                · {result.oiBaselinesReady}/{result.oiContractsTotal} contracts ready.

                {result.displayFailed > 0
                    ? ` · ${result.displayFailed} selected-side filters failed.`
                    : ""}
            </div>
        </section>
    );
}
