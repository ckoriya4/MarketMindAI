
import { useCallback, useEffect, useRef, useState } from "react";
import {
    createChart,
    ColorType,
    CandlestickSeries,
    HistogramSeries
} from "lightweight-charts";
import type {
    IChartApi,
    ISeriesApi,
    Time,
    UTCTimestamp
} from "lightweight-charts";
import { apiUrl } from "./config/api";
import "./OptionChainLiveChart.css";

type OptionType = "CE" | "PE";

type Candle = {
    time: string | number;
    open: number;
    high: number;
    low: number;
    close: number;
    volume?: number;
};

type ChartCandle = {
    time: UTCTimestamp;
    open: number;
    high: number;
    low: number;
    close: number;
};

type TargetLine = {
    id: number;
    price: number;
};

const TIMEFRAMES = ["1m", "3m", "5m", "15m", "30m", "1H"];

interface Props {
    symbol: string;
    expiry: string;
    atmStrike: number | null;
    availableStrikes: number[];
}

function toEpoch(value: string | number): number {
    if (typeof value === "number") {
        return value > 1e12
            ? Math.floor(value / 1000)
            : Math.floor(value);
    }

    const parsed = Date.parse(value);

    if (Number.isFinite(parsed)) {
        return Math.floor(parsed / 1000);
    }

    const numeric = Number(value);

    if (Number.isFinite(numeric)) {
        return numeric > 1e12
            ? Math.floor(numeric / 1000)
            : Math.floor(numeric);
    }

    return 0;
}

function formatActualTime(epoch: number): string {
    if (!epoch) return "—";

    return new Intl.DateTimeFormat("en-IN", {
        timeZone: "Asia/Kolkata",
        day: "2-digit",
        month: "short",
        hour: "2-digit",
        minute: "2-digit",
        hour12: false
    }).format(new Date(epoch * 1000));
}

export default function OptionChainLiveChart({
    symbol,
    expiry,
    atmStrike,
    availableStrikes
}: Props) {
    const containerRef = useRef<HTMLDivElement>(null);
    const chartRef = useRef<IChartApi | null>(null);

    const candleSeriesRef =
        useRef<ISeriesApi<"Candlestick"> | null>(null);

    const volumeSeriesRef =
        useRef<ISeriesApi<"Histogram"> | null>(null);

    const displayToActualRef =
        useRef<Map<number, number>>(new Map());

    const targetPriceLinesRef =
        useRef<Map<number, any>>(new Map());

    const nextTargetIdRef = useRef(1);
    const drawModeRef = useRef(false);

    const [timeframe, setTimeframe] = useState("5m");
    const [optionType, setOptionType] = useState<OptionType>("CE");
    const [strike, setStrike] = useState<number | null>(atmStrike);

    const [ltp, setLtp] = useState<number | null>(null);
    const [change, setChange] = useState<number | null>(null);

    const [status, setStatus] = useState(
        "Waiting for Kite data..."
    );

    const [lastUpdate, setLastUpdate] = useState("");
    const [loading, setLoading] = useState(false);

    const [drawMode, setDrawMode] = useState(false);
    const [targetLines, setTargetLines] = useState<TargetLine[]>([]);

    useEffect(() => {
        drawModeRef.current = drawMode;
    }, [drawMode]);

    // Keep selected strike valid.
    useEffect(() => {
        if (!availableStrikes.length) {
            setStrike(null);
            return;
        }

        setStrike(current => {
            if (
                current !== null &&
                availableStrikes.includes(current)
            ) {
                return current;
            }

            if (
                atmStrike !== null &&
                availableStrikes.includes(atmStrike)
            ) {
                return atmStrike;
            }

            return availableStrikes[0];
        });
    }, [availableStrikes, atmStrike]);

    const formatDisplayTime = useCallback((time: Time): string => {
        if (typeof time !== "number") return "";

        const actualTime =
            displayToActualRef.current.get(Number(time));

        return actualTime
            ? formatActualTime(actualTime)
            : "";
    }, []);

    // Remove one manual target line.
    const removeTargetLine = useCallback((id: number) => {
        const series = candleSeriesRef.current;
        const line = targetPriceLinesRef.current.get(id);

        if (series && line) {
            series.removePriceLine(line);
        }

        targetPriceLinesRef.current.delete(id);

        setTargetLines(current =>
            current.filter(item => item.id !== id)
        );
    }, []);

    // Remove all manual target lines.
    const clearTargetLines = useCallback(() => {
        const series = candleSeriesRef.current;

        if (series) {
            targetPriceLinesRef.current.forEach(line => {
                series.removePriceLine(line);
            });
        }

        targetPriceLinesRef.current.clear();

        setTargetLines([]);
        setDrawMode(false);
    }, []);

    // Create chart once.
    useEffect(() => {
        const container = containerRef.current;

        if (!container) return;

        const chart = createChart(container, {
            width: container.clientWidth,
            height: 310,

            layout: {
                background: {
                    type: ColorType.Solid,
                    color: "#071522"
                },
                textColor: "#8da6bd",
                fontSize: 11
            },

            grid: {
                vertLines: {
                    color: "rgba(90,120,145,0.10)"
                },
                horzLines: {
                    color: "rgba(90,120,145,0.10)"
                }
            },

            rightPriceScale: {
                borderColor: "#20384e",
                scaleMargins: {
                    top: 0.10,
                    bottom: 0.25
                }
            },

            // Horizontal scrolling and zoom controls.
            handleScroll: {
                mouseWheel: true,
                pressedMouseMove: true,
                horzTouchDrag: true,
                vertTouchDrag: false
            },

            handleScale: {
                axisPressedMouseMove: true,
                mouseWheel: true,
                pinch: true
            },

            timeScale: {
                borderColor: "#20384e",
                timeVisible: true,
                secondsVisible: false,

                rightOffset: 3,
                barSpacing: 9,
                minBarSpacing: 3,

                shiftVisibleRangeOnNewBar: true,
                rightBarStaysOnScroll: true,

                tickMarkFormatter: (time: Time) =>
                    formatDisplayTime(time)
            },

            localization: {
                timeFormatter: (time: Time) =>
                    formatDisplayTime(time)
            },

            crosshair: {
                vertLine: {
                    color: "#52718c",
                    width: 1,
                    style: 2
                },
                horzLine: {
                    color: "#52718c",
                    width: 1,
                    style: 2
                }
            }
        });

        const candles = chart.addSeries(CandlestickSeries, {
            upColor: "#00e6a5",
            downColor: "#ff5575",
            borderUpColor: "#00e6a5",
            borderDownColor: "#ff5575",
            wickUpColor: "#00e6a5",
            wickDownColor: "#ff5575",
            priceLineVisible: false
        });

        const volume = chart.addSeries(HistogramSeries, {
            priceFormat: {
                type: "volume"
            },
            priceScaleId: ""
        });

        volume.priceScale().applyOptions({
            scaleMargins: {
                top: 0.82,
                bottom: 0
            }
        });

        chartRef.current = chart;
        candleSeriesRef.current = candles;
        volumeSeriesRef.current = volume;

        // Click chart to draw manual horizontal target.
        const handleChartClick = (param: any) => {
            if (!drawModeRef.current) return;
            if (!param.point) return;

            const price = candles.coordinateToPrice(param.point.y);

            if (price === null || !Number.isFinite(price)) {
                return;
            }

            const id = nextTargetIdRef.current++;

            const line = candles.createPriceLine({
                price,
                color: "#f5c451",
                lineWidth: 2,
                lineStyle: 2,
                axisLabelVisible: true,
                title: `TARGET ${id}`
            });

            targetPriceLinesRef.current.set(id, line);

            setTargetLines(current => [
                ...current,
                {
                    id,
                    price
                }
            ]);

            setDrawMode(false);
        };

        chart.subscribeClick(handleChartClick);

        // Responsive chart width.
        const resizeObserver = new ResizeObserver(entries => {
            const width = entries[0]?.contentRect.width;

            if (width && chartRef.current) {
                chartRef.current.applyOptions({ width });
            }
        });

        resizeObserver.observe(container);

        return () => {
            resizeObserver.disconnect();
            chart.unsubscribeClick(handleChartClick);
            chart.remove();

            chartRef.current = null;
            candleSeriesRef.current = null;
            volumeSeriesRef.current = null;

            targetPriceLinesRef.current.clear();
        };
    }, [formatDisplayTime]);

    // Clear target lines when contract changes.
    useEffect(() => {
        clearTargetLines();
    }, [
        symbol,
        expiry,
        strike,
        optionType,
        clearTargetLines
    ]);

    // Fetch actual Kite candles and quote.
    useEffect(() => {
        if (!expiry || strike === null || !symbol) {
            setStatus(
                "Select an expiry and strike to load Kite data."
            );
            return;
        }

        let active = true;

        let timer: ReturnType<typeof setTimeout> | undefined;
        let controller: AbortController | undefined;

        const fetchCandles = async () => {
            const requestController = new AbortController();
            controller = requestController;

            try {
                setLoading(true);

                const url = new URL(
                    apiUrl("/api/chart/option-candles")
                );

                url.searchParams.set("symbol", symbol);
                url.searchParams.set("expiry", expiry);
                url.searchParams.set("strike", String(strike));
                url.searchParams.set("option_type", optionType);
                url.searchParams.set("timeframe", timeframe);
                url.searchParams.set("count", "1000");
                url.searchParams.set("session", "true");

                const response = await fetch(url.toString(), {
                    signal: requestController.signal
                });

                const data = await response.json();

                if (!response.ok) {
                    throw new Error(
                        typeof data.detail === "string"
                            ? data.detail
                            : `Kite chart request failed (${response.status})`
                    );
                }

                if (
                    data.source !== "kite" ||
                    !Array.isArray(data.candles)
                ) {
                    throw new Error(
                        "Actual Kite option candle data is unavailable."
                    );
                }

                if (!active) return;

                const validCandles: (Candle & {
                    epoch: number;
                })[] = data.candles
                    .map((candle: Candle) => ({
                        ...candle,
                        epoch: toEpoch(candle.time)
                    }))
                    .filter((candle: Candle & {
                        epoch: number;
                    }) =>
                        candle.epoch > 0 &&
                        [
                            candle.open,
                            candle.high,
                            candle.low,
                            candle.close
                        ].every(value =>
                            typeof value === "number" &&
                            Number.isFinite(value)
                        )
                    )
                    .sort((
                        a: { epoch: number },
                        b: { epoch: number }
                    ) => a.epoch - b.epoch);

                if (!validCandles.length) {
                    throw new Error(
                        "Kite returned no valid candles for this contract."
                    );
                }

                // Compress X-axis gaps only.
                // Original Kite OHLCV values are unchanged.
                const displayToActual = new Map<number, number>();

                const baseTime = Date.UTC(2020, 0, 1) / 1000;

                const candleData: ChartCandle[] = [];

                const volumeData: {
                    time: UTCTimestamp;
                    value: number;
                    color: string;
                }[] = [];

                validCandles.forEach((candle, index) => {
                    const displayTime = Math.floor(
                        baseTime + index * 60
                    );

                    const actualTime = candle.epoch;

                    displayToActual.set(
                        displayTime,
                        actualTime
                    );

                    candleData.push({
                        time: displayTime as UTCTimestamp,
                        open: candle.open,
                        high: candle.high,
                        low: candle.low,
                        close: candle.close
                    });

                    volumeData.push({
                        time: displayTime as UTCTimestamp,
                        value:
                            typeof candle.volume === "number" &&
                                Number.isFinite(candle.volume)
                                ? candle.volume
                                : 0,

                        color:
                            candle.close >= candle.open
                                ? "rgba(0,230,165,0.35)"
                                : "rgba(255,85,117,0.35)"
                    });
                });

                displayToActualRef.current = displayToActual;

                candleSeriesRef.current?.setData(candleData);
                volumeSeriesRef.current?.setData(volumeData);

                // Actual live quote, separate from OHLC candles.
                const liveLtp =
                    typeof data.indicators?.ltp === "number" &&
                        Number.isFinite(data.indicators.ltp)
                        ? data.indicators.ltp
                        : null;

                setLtp(liveLtp);

                setChange(
                    typeof data.indicators?.change === "number"
                        ? data.indicators.change
                        : null
                );

                // Update live LTP price line.
                const series = candleSeriesRef.current;

                if (series) {
                    const existing = (series as any).__livePriceLine;

                    if (existing) {
                        series.removePriceLine(existing);
                        (series as any).__livePriceLine = undefined;
                    }

                    if (liveLtp !== null) {
                        const priceLine = series.createPriceLine({
                            price: liveLtp,
                            color: "#f5c451",
                            lineWidth: 1,
                            lineStyle: 2,
                            axisLabelVisible: true,
                            title: "LIVE LTP"
                        });

                        (series as any).__livePriceLine = priceLine;
                    }
                }

                setLastUpdate(
                    new Date().toLocaleTimeString("en-IN", {
                        timeZone: "Asia/Kolkata"
                    })
                );

                setStatus(
                    `Kite live · ${validCandles.length} actual candles · ${symbol} ${strike} ${optionType}`
                );
            } catch (error) {
                if (
                    active &&
                    !(error instanceof Error &&
                        error.name === "AbortError")
                ) {
                    const message =
                        error instanceof Error
                            ? error.message
                            : "Kite option chart unavailable";

                    setStatus(message);
                }
            } finally {
                if (active) {
                    setLoading(false);
                    timer = setTimeout(fetchCandles, 3000);
                }
            }
        };

        void fetchCandles();

        return () => {
            active = false;
            clearTimeout(timer);
            controller?.abort();
        };
    }, [
        symbol,
        expiry,
        strike,
        optionType,
        timeframe
    ]);

    return (
        <section className="panel option-live-chart">

            <div className="option-live-chart-heading">
                <div>
                    <strong>LIVE OPTION CONTRACT CHART</strong>
                    <span>
                        Actual Kite OHLCV · No simulated candles
                    </span>
                </div>

                <span className="option-live-indicator">
                    <i />
                    LIVE
                </span>
            </div>

            <div className="option-live-controls">

                <div className="option-live-control-group">
                    <span>OPTION</span>

                    <button
                        type="button"
                        className={
                            optionType === "CE"
                                ? "ce active"
                                : "ce"
                        }
                        onClick={() => setOptionType("CE")}
                    >
                        CE
                    </button>

                    <button
                        type="button"
                        className={
                            optionType === "PE"
                                ? "pe active"
                                : "pe"
                        }
                        onClick={() => setOptionType("PE")}
                    >
                        PE
                    </button>
                </div>

                <label>
                    <span>STRIKE</span>

                    <select
                        value={strike ?? ""}
                        onChange={event =>
                            setStrike(
                                event.target.value
                                    ? Number(event.target.value)
                                    : null
                            )
                        }
                    >
                        {availableStrikes.map(value => (
                            <option key={value} value={value}>
                                {value}
                            </option>
                        ))}
                    </select>
                </label>

                <div className="option-live-control-group timeframe-buttons">
                    <span>TIMEFRAME</span>

                    {TIMEFRAMES.map(value => (
                        <button
                            key={value}
                            type="button"
                            className={
                                timeframe === value ? "active" : ""
                            }
                            onClick={() => setTimeframe(value)}
                        >
                            {value}
                        </button>
                    ))}
                </div>

            </div>

            {/* Manual target drawing controls */}
            <div className="option-target-toolbar">

                <div className="option-target-actions">

                    <button
                        type="button"
                        className={
                            drawMode
                                ? "target-draw-btn drawing"
                                : "target-draw-btn"
                        }
                        onClick={() =>
                            setDrawMode(current => !current)
                        }
                        disabled={strike === null}
                    >
                        {drawMode
                            ? "CANCEL DRAWING"
                            : "+ DRAW TARGET"}
                    </button>

                    {targetLines.length > 0 && (
                        <button
                            type="button"
                            className="target-clear-btn"
                            onClick={clearTargetLines}
                        >
                            CLEAR ALL
                        </button>
                    )}

                </div>

                <span className="option-target-hint">
                    {drawMode
                        ? "Click anywhere on the chart to place your target line."
                        : "Draw manual price levels for your targets."}
                </span>

            </div>

            <div
                className={
                    drawMode
                        ? "option-live-chart-container target-draw-active"
                        : "option-live-chart-container"
                }
                ref={containerRef}
            />

            {/* Target levels list */}
            {targetLines.length > 0 && (
                <div className="option-target-list">

                    <strong>YOUR TARGET LEVELS</strong>

                    <div className="option-target-items">

                        {targetLines.map(item => (
                            <div
                                className="option-target-item"
                                key={item.id}
                            >
                                <span>
                                    <i />
                                    TARGET {item.id}
                                </span>

                                <strong>
                                    {item.price.toFixed(2)}
                                </strong>

                                <button
                                    type="button"
                                    onClick={() =>
                                        removeTargetLine(item.id)
                                    }
                                    title="Remove target line"
                                >
                                    ×
                                </button>
                            </div>
                        ))}

                    </div>
                </div>
            )}

            <div className="option-live-chart-meta">

                <strong>
                    {symbol} {expiry} · {strike ?? "—"} {optionType} · {timeframe}
                </strong>

                <div>
                    <span
                        className={
                            change === null
                                ? ""
                                : change >= 0
                                    ? "positive"
                                    : "negative"
                        }
                    >
                        LTP: {ltp === null ? "—" : ltp.toFixed(2)}
                    </span>

                    <small>
                        {lastUpdate
                            ? `Updated ${lastUpdate} IST`
                            : "Waiting for quote"}
                    </small>
                </div>

            </div>

            <div className="option-live-chart-status" role="status">
                <span>{status}</span>

                <span>
                    {loading ? "Updating..." : "Refresh: 3 sec"}
                </span>
            </div>

        </section>
    );
}
