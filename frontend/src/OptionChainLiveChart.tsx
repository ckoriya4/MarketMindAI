import { useCallback, useEffect, useRef, useState } from "react";
import type { ChangeEvent } from "react";
import {
    createChart,
    ColorType,
    CandlestickSeries,
    HistogramSeries,
} from "lightweight-charts";
import type {
    IChartApi,
    ISeriesApi,
    Time,
    UTCTimestamp,
} from "lightweight-charts";
import { apiUrl } from "./config/api";
import "./OptionChainLiveChart.css";

type LineGroup = 1 | 2;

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
    group: LineGroup;
};

type ChartApiResponse = {
    source?: string;
    candles?: Candle[];
    instrument?: string;
    instrument_token?: number;
    indicators?: {
        ltp?: number;
        change?: number;
    };
    quote_status?: string;
    detail?: string;
};

const TIMEFRAMES = ["1m", "3m", "5m", "15m", "30m", "1H"] as const;
const LINE_GROUP_COLORS: Record<LineGroup, string> = {
    1: "#2196f3",
    2: "#ffb74d",
};

const POLL_MS = 3000;

interface Props {
    // Kept for compatibility with the existing Option Chain parent.
    // The chart itself is now always the NIFTY 50 Index.
    symbol: string;
    expiry: string;
    atmStrike: number | null;
    availableStrikes: number[];
}

function toEpoch(value: string | number): number {
    if (typeof value === "number") {
        return value > 1e12 ? Math.floor(value / 1000) : Math.floor(value);
    }

    const parsed = Date.parse(value);
    if (Number.isFinite(parsed)) return Math.floor(parsed / 1000);

    const numeric = Number(value);
    if (Number.isFinite(numeric)) {
        return numeric > 1e12 ? Math.floor(numeric / 1000) : Math.floor(numeric);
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
        hour12: false,
    }).format(new Date(epoch * 1000));
}

function validNumber(value: unknown): value is number {
    return typeof value === "number" && Number.isFinite(value);
}

export default function OptionChainLiveChart(props: Props) {
    // The props remain accepted so existing parent JSX does not break.
    // They are deliberately not used: this component now charts NIFTY 50 only.
    void props;

    const containerRef = useRef<HTMLDivElement>(null);
    const chartRef = useRef<IChartApi | null>(null);
    const candleSeriesRef = useRef<ISeriesApi<"Candlestick"> | null>(null);
    const volumeSeriesRef = useRef<ISeriesApi<"Histogram"> | null>(null);
    const displayToActualRef = useRef<Map<number, number>>(new Map());
    const targetPriceLinesRef = useRef<Map<number, any>>(new Map());
    const livePriceLineRef = useRef<any>(null);
    const nextTargetIdRef = useRef(1);
    const targetLinesRef = useRef<TargetLine[]>([]);
    const totalBarsRef = useRef(0);
    const visibleBarsRef = useRef(80);
    const groupVisibilityRef = useRef({ group1: true, group2: true });
    const hasInitialFitRef = useRef(false);

    const [group1Visible, setGroup1Visible] = useState(true);
    const [group2Visible, setGroup2Visible] = useState(true);
    const [timeframe, setTimeframe] = useState<(typeof TIMEFRAMES)[number]>("5m");
    const [ltp, setLtp] = useState<number | null>(null);
    const [change, setChange] = useState<number | null>(null);
    const [status, setStatus] = useState("Waiting for Kite NIFTY 50 data...");
    const [lastUpdate, setLastUpdate] = useState("");
    const [loading, setLoading] = useState(false);
    const [targetLines, setTargetLines] = useState<TargetLine[]>([]);
    const [scrollPosition, setScrollPosition] = useState(0);
    const [scrollMax, setScrollMax] = useState(0);

    const formatDisplayTime = useCallback((time: Time): string => {
        if (typeof time !== "number") return "";
        const actualTime = displayToActualRef.current.get(Number(time));
        return actualTime ? formatActualTime(actualTime) : "";
    }, []);

    const isGroupVisible = useCallback((group: LineGroup) => {
        return group === 1
            ? groupVisibilityRef.current.group1
            : groupVisibilityRef.current.group2;
    }, []);

    const rebuildTargetLines = useCallback(() => {
        const series = candleSeriesRef.current;
        if (!series) return;

        targetPriceLinesRef.current.forEach((line) => {
            series.removePriceLine(line);
        });
        targetPriceLinesRef.current.clear();

        targetLinesRef.current.forEach((item) => {
            if (!isGroupVisible(item.group)) return;

            const line = series.createPriceLine({
                price: item.price,
                color: LINE_GROUP_COLORS[item.group],
                lineWidth: 2,
                lineStyle: 0,
                axisLabelVisible: true,
                title: `LINE ${item.id}`,
            });
            targetPriceLinesRef.current.set(item.id, line);
        });
    }, [isGroupVisible]);

    const removeTargetLine = useCallback((id: number) => {
        const series = candleSeriesRef.current;
        const line = targetPriceLinesRef.current.get(id);

        if (series && line) series.removePriceLine(line);
        targetPriceLinesRef.current.delete(id);

        const updated = targetLinesRef.current.filter((item) => item.id !== id);
        targetLinesRef.current = updated;
        setTargetLines(updated);
    }, []);

    const toggleGroup1 = useCallback(() => {
        setGroup1Visible((current) => {
            const next = !current;
            groupVisibilityRef.current.group1 = next;
            return next;
        });
    }, []);

    const toggleGroup2 = useCallback(() => {
        setGroup2Visible((current) => {
            const next = !current;
            groupVisibilityRef.current.group2 = next;
            return next;
        });
    }, []);

    useEffect(() => {
        rebuildTargetLines();
    }, [group1Visible, group2Visible, rebuildTargetLines]);

    // Create the chart only once. Polling and timeframe changes do not recreate it.
    useEffect(() => {
        const container = containerRef.current;
        if (!container) return;

        const chart = createChart(container, {
            width: container.clientWidth,
            height: 310,
            layout: {
                background: { type: ColorType.Solid, color: "#071522" },
                textColor: "#8da6bd",
                fontSize: 11,
            },
            grid: {
                vertLines: { color: "rgba(90,120,145,0.10)" },
                horzLines: { color: "rgba(90,120,145,0.10)" },
            },
            rightPriceScale: {
                borderColor: "#20384e",
                scaleMargins: { top: 0.10, bottom: 0.25 },
            },
            handleScroll: {
                mouseWheel: false,
                pressedMouseMove: true,
                horzTouchDrag: true,
                vertTouchDrag: false,
            },
            handleScale: {
                axisPressedMouseMove: true,
                mouseWheel: true,
                pinch: true,
            },
            timeScale: {
                borderColor: "#20384e",
                timeVisible: true,
                secondsVisible: false,
                rightOffset: 5,
                barSpacing: 9,
                minBarSpacing: 3,
                shiftVisibleRangeOnNewBar: false,
                rightBarStaysOnScroll: false,
                tickMarkFormatter: (time: Time) => formatDisplayTime(time),
            },
            localization: {
                timeFormatter: (time: Time) => formatDisplayTime(time),
            },
            crosshair: {
                vertLine: { color: "#52718c", width: 1, style: 2 },
                horzLine: { color: "#52718c", width: 1, style: 2 },
            },
        });

        const candles = chart.addSeries(CandlestickSeries, {
            upColor: "#00e6a5",
            downColor: "#ff5575",
            borderUpColor: "#00e6a5",
            borderDownColor: "#ff5575",
            wickUpColor: "#00e6a5",
            wickDownColor: "#ff5575",
            priceLineVisible: false,
        });

        const volume = chart.addSeries(HistogramSeries, {
            priceFormat: { type: "volume" },
            priceScaleId: "",
        });

        volume.priceScale().applyOptions({
            scaleMargins: { top: 0.82, bottom: 0 },
        });

        chartRef.current = chart;
        candleSeriesRef.current = candles;
        volumeSeriesRef.current = volume;

        const handleChartClick = (param: any) => {
            if (!param.point) return;
            const price = candles.coordinateToPrice(param.point.y);
            if (price === null || !Number.isFinite(price)) return;

            const currentLines = targetLinesRef.current;
            if (currentLines.length >= 4) {
                setStatus("Maximum 4 manual lines allowed. Remove a line to draw another.");
                return;
            }

            const group1Count = currentLines.filter((item) => item.group === 1).length;
            const group2Count = currentLines.filter((item) => item.group === 2).length;

            let group: LineGroup;
            if (group1Count < 2) group = 1;
            else if (group2Count < 2) group = 2;
            else return;

            const id = nextTargetIdRef.current++;
            const item: TargetLine = { id, price, group };

            if (isGroupVisible(group)) {
                const line = candles.createPriceLine({
                    price,
                    color: LINE_GROUP_COLORS[group],
                    lineWidth: 2,
                    lineStyle: 0,
                    axisLabelVisible: true,
                    title: `LINE ${id}`,
                });
                targetPriceLinesRef.current.set(id, line);
            }

            const updated = [...currentLines, item];
            targetLinesRef.current = updated;
            setTargetLines(updated);
            setStatus(`LINE ${id} added to GROUP ${group}. Price: ${price.toFixed(2)}`);
        };

        const handleNativeDoubleClick = (event: MouseEvent) => {
            const rect = container.getBoundingClientRect();
            const y = event.clientY - rect.top;
            const clickedPrice = candles.coordinateToPrice(y);
            if (clickedPrice === null) return;

            const tolerance = Math.max(Math.abs(clickedPrice) * 0.002, 0.5);
            const closest = targetLinesRef.current
                .map((item) => ({
                    ...item,
                    distance: Math.abs(item.price - clickedPrice),
                }))
                .filter((item) => item.distance <= tolerance)
                .sort((a, b) => a.distance - b.distance)[0];

            if (closest) removeTargetLine(closest.id);
        };

        chart.subscribeClick(handleChartClick);
        container.addEventListener("dblclick", handleNativeDoubleClick);

        const handleVisibleRangeChange = () => {
            const range = chart.timeScale().getVisibleLogicalRange();
            if (!range) return;

            const visibleBars = Math.max(1, range.to - range.from);
            visibleBarsRef.current = visibleBars;

            const max = Math.max(0, totalBarsRef.current - visibleBars);
            setScrollMax(Math.ceil(max));
            setScrollPosition(Math.max(0, Math.min(max, range.from)));
        };

        chart.timeScale().subscribeVisibleLogicalRangeChange(handleVisibleRangeChange);

        const resizeObserver = new ResizeObserver((entries) => {
            const width = entries[0]?.contentRect.width;
            if (width && chartRef.current) chartRef.current.applyOptions({ width });
        });
        resizeObserver.observe(container);

        return () => {
            resizeObserver.disconnect();
            chart.unsubscribeClick(handleChartClick);
            chart.timeScale().unsubscribeVisibleLogicalRangeChange(handleVisibleRangeChange);
            container.removeEventListener("dblclick", handleNativeDoubleClick);
            chart.remove();

            chartRef.current = null;
            candleSeriesRef.current = null;
            volumeSeriesRef.current = null;
            targetPriceLinesRef.current.clear();
            livePriceLineRef.current = null;
            hasInitialFitRef.current = false;
        };
    }, [formatDisplayTime, isGroupVisible, removeTargetLine]);

    const handleHorizontalScroll = (event: ChangeEvent<HTMLInputElement>) => {
        const chart = chartRef.current;
        if (!chart) return;

        const nextPosition = Number(event.target.value);
        const visibleBars = visibleBarsRef.current;
        chart.timeScale().setVisibleLogicalRange({
            from: nextPosition,
            to: nextPosition + visibleBars,
        });
        setScrollPosition(nextPosition);
    };

    // NIFTY Index chart: candles and quote come from the existing get_chart_data API.
    useEffect(() => {
        let active = true;
        let timer: ReturnType<typeof setTimeout> | undefined;
        let controller: AbortController | undefined;

        const fetchCandles = async () => {
            const requestController = new AbortController();
            controller = requestController;

            try {
                setLoading(true);

                const url = new URL(apiUrl("/api/chart/candles"));
                url.searchParams.set("symbol", "NIFTY");
                url.searchParams.set("timeframe", timeframe);
                url.searchParams.set("count", "1000");
                url.searchParams.set("session", "true");

                const response = await fetch(url.toString(), {
                    signal: requestController.signal,
                    cache: "no-store",
                });

                const data = (await response.json()) as ChartApiResponse;

                if (!response.ok) {
                    throw new Error(
                        typeof data.detail === "string"
                            ? data.detail
                            : `Kite Index chart request failed (${response.status})`,
                    );
                }

                if (data.source !== "kite" || !Array.isArray(data.candles)) {
                    throw new Error("Actual Kite NIFTY 50 Index candles are unavailable.");
                }

                if (!active) return;

                const validCandles = data.candles
                    .map((candle) => ({ ...candle, epoch: toEpoch(candle.time) }))
                    .filter((candle) =>
                        candle.epoch > 0 &&
                        [candle.open, candle.high, candle.low, candle.close].every(validNumber),
                    )
                    .sort((a, b) => a.epoch - b.epoch);

                if (!validCandles.length) {
                    throw new Error("Kite returned no valid NIFTY 50 Index candles.");
                }

                // Keep actual OHLCV unchanged. Synthetic display timestamps only
                // compress non-trading gaps on the X-axis.
                const displayToActual = new Map<number, number>();
                const baseTime = Math.floor(Date.UTC(2020, 0, 1) / 1000);
                const candleData: ChartCandle[] = [];
                const volumeData: { time: UTCTimestamp; value: number; color: string }[] = [];

                validCandles.forEach((candle, index) => {
                    const displayTime = (baseTime + index * 60) as UTCTimestamp;
                    displayToActual.set(Number(displayTime), candle.epoch);

                    candleData.push({
                        time: displayTime,
                        open: candle.open,
                        high: candle.high,
                        low: candle.low,
                        close: candle.close,
                    });

                    volumeData.push({
                        time: displayTime,
                        value: validNumber(candle.volume) ? candle.volume : 0,
                        color: candle.close >= candle.open
                            ? "rgba(0,230,165,0.35)"
                            : "rgba(255,85,117,0.35)",
                    });
                });

                const chart = chartRef.current;
                const oldRange = chart?.timeScale().getVisibleLogicalRange() ?? null;
                const oldTotal = totalBarsRef.current;
                const oldWasAtRight = oldRange
                    ? oldRange.to >= oldTotal - 2
                    : true;

                displayToActualRef.current = displayToActual;
                totalBarsRef.current = candleData.length;

                candleSeriesRef.current?.setData(candleData);
                volumeSeriesRef.current?.setData(volumeData);

                if (chart) {
                    if (!hasInitialFitRef.current) {
                        chart.timeScale().fitContent();
                        hasInitialFitRef.current = true;
                    } else if (oldRange) {
                        const addedBars = Math.max(0, candleData.length - oldTotal);
                        const shift = oldWasAtRight ? addedBars : 0;
                        chart.timeScale().setVisibleLogicalRange({
                            from: oldRange.from + shift,
                            to: oldRange.to + shift,
                        });
                    }
                }

                rebuildTargetLines();

                const liveLtp = validNumber(data.indicators?.ltp)
                    ? data.indicators.ltp
                    : null;
                setLtp(liveLtp);
                setChange(validNumber(data.indicators?.change) ? data.indicators.change : null);

                const series = candleSeriesRef.current;
                if (series) {
                    if (livePriceLineRef.current) {
                        series.removePriceLine(livePriceLineRef.current);
                        livePriceLineRef.current = null;
                    }

                    if (liveLtp !== null) {
                        livePriceLineRef.current = series.createPriceLine({
                            price: liveLtp,
                            color: "#f5c451",
                            lineWidth: 1,
                            lineStyle: 2,
                            axisLabelVisible: true,
                            title: "LIVE NIFTY LTP",
                        });
                    }
                }

                setLastUpdate(new Date().toLocaleTimeString("en-IN", {
                    timeZone: "Asia/Kolkata",
                }));

                setStatus(
                    `Kite live · ${validCandles.length} actual NIFTY 50 candles · ${timeframe}`,
                );
            } catch (error) {
                if (
                    active &&
                    !(error instanceof Error && error.name === "AbortError")
                ) {
                    setStatus(
                        error instanceof Error
                            ? error.message
                            : "Kite NIFTY 50 Index chart unavailable",
                    );
                }
            } finally {
                if (active) {
                    setLoading(false);
                    timer = setTimeout(fetchCandles, POLL_MS);
                }
            }
        };

        void fetchCandles();

        return () => {
            active = false;
            if (timer) clearTimeout(timer);
            controller?.abort();
        };
    }, [timeframe, rebuildTargetLines]);

    const group1Count = targetLines.filter((item) => item.group === 1).length;
    const group2Count = targetLines.filter((item) => item.group === 2).length;

    return (
        <section className="panel option-live-chart">
            <div className="option-live-chart-heading">
                <div>
                    <strong>LIVE NIFTY 50 INDEX CHART</strong>
                    <span>Actual Kite Index OHLCV · No option or simulated candles</span>
                </div>
                <span className="option-live-indicator">
                    <i />
                    LIVE
                </span>
            </div>

            <div className="option-live-controls">
                <div className="option-live-control-group timeframe-buttons">
                    <span>TIMEFRAME</span>
                    {TIMEFRAMES.map((value) => (
                        <button
                            key={value}
                            type="button"
                            className={timeframe === value ? "active" : ""}
                            onClick={() => setTimeframe(value)}
                        >
                            {value}
                        </button>
                    ))}
                </div>
            </div>

            <div className="option-live-chart-meta">
                <strong>NIFTY 50 INDEX · NSE · {timeframe}</strong>
                <div>
                    <span className={
                        change === null ? "" : change >= 0 ? "positive" : "negative"
                    }>
                        LTP: {ltp === null ? "—" : ltp.toFixed(2)}
                    </span>
                    <small>
                        {lastUpdate ? `Updated ${lastUpdate} IST` : "Waiting for quote"}
                    </small>
                </div>
            </div>

            <div className="option-live-chart-container" ref={containerRef} />

            {targetLines.length > 0 && (
                <div className="option-line-groups">
                    <div className="option-line-groups-heading">
                        <strong>HORIZONTAL LINE GROUPS</strong>
                        <span>{targetLines.length}/4 LINES</span>
                    </div>

                    <div className="option-line-group-controls">
                        <button
                            type="button"
                            className={`option-line-group-btn group-one ${group1Visible ? "visible" : "hidden"}`}
                            onClick={toggleGroup1}
                        >
                            <i />
                            <span>
                                <strong>GROUP 1</strong>
                                <small>LINE 1 &amp; LINE 2 · {group1Count}/2</small>
                            </span>
                            <b>{group1Visible ? "ON" : "OFF"}</b>
                        </button>

                        <button
                            type="button"
                            className={`option-line-group-btn group-two ${group2Visible ? "visible" : "hidden"}`}
                            onClick={toggleGroup2}
                        >
                            <i />
                            <span>
                                <strong>GROUP 2</strong>
                                <small>LINE 3 &amp; LINE 4 · {group2Count}/2</small>
                            </span>
                            <b>{group2Visible ? "ON" : "OFF"}</b>
                        </button>
                    </div>

                    <div className="option-target-items">
                        {targetLines.map((item) => (
                            <div className="option-target-item" key={item.id}>
                                <span>
                                    <i style={{ backgroundColor: LINE_GROUP_COLORS[item.group] }} />
                                    LINE {item.id}
                                    <small>GROUP {item.group}</small>
                                </span>
                                <strong style={{ color: LINE_GROUP_COLORS[item.group] }}>
                                    {item.price.toFixed(2)}
                                </strong>
                                <button
                                    type="button"
                                    onClick={() => removeTargetLine(item.id)}
                                    title="Remove line"
                                >
                                    ×
                                </button>
                            </div>
                        ))}
                    </div>

                    <small className="option-line-help">
                        Click chart to draw a line · Double-click near a line to remove it.
                    </small>
                </div>
            )}

            <div className="option-chart-scrollbar">
                <span>OLDER</span>
                <input
                    type="range"
                    min={0}
                    max={Math.max(scrollMax, 0)}
                    step={1}
                    value={Math.min(scrollPosition, scrollMax)}
                    onChange={handleHorizontalScroll}
                    disabled={scrollMax <= 0}
                    aria-label="Scroll chart horizontally"
                />
                <span>NEWER</span>
            </div>

            <div className="option-live-chart-status" role="status">
                <span>{status}</span>
                <span>{loading ? "Updating..." : "Refresh: 3 sec"}</span>
            </div>
        </section>
    );
}
