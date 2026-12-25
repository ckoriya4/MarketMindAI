import { useEffect, useRef, useState } from "react";
import {
  createChart,
  ColorType,
  CandlestickSeries,
  LineSeries,
  HistogramSeries,
  LineStyle
} from "lightweight-charts";

import type {
  Time,
  UTCTimestamp,
  LogicalRange,
  ISeriesApi
} from "lightweight-charts";

import { apiUrl } from "./config/api";
import { attachChartScrollbar } from "./chartScrollbar.js";
import "./IndicatorCandleChart.css";

export interface ChartStats {
  ltp: number;
  change: number | null;
  change_pct: number | null;
  ema9: number | null;
  ema21: number | null;
  vwap: number | null;
  rsi14: number | null;
  mfi14?: number | null;
  pvt?: number | null;
  pvt_previous?: number | null;
  pvt_signal_line?: number | null;
  pvt_signal_line_previous?: number | null;
  ma8_previous?: number | null;
  wma8_previous?: number | null;
  crossover_direction?: "BULLISH" | "BEARISH" | "NONE";
  crossover_confirmed?: boolean;
  quote_status?: string;
  quote_time?: number | null;
  last_candle_closed?: boolean;
  chart_timeframe?: string;
  trend15_ema9?: number | null;
  trend15_ema21?: number | null;
  macd: string;
  ma8: number | null;
  wma8: number | null;
  [key: string]: number | string | boolean | null | undefined;
}

interface Point {
  time: number;
  value: number;
  color?: string;
}

interface Candle {
  time: number;
  open: number;
  high: number;
  low: number;
  close: number;
  volume?: number;
}

interface ChartPayload {
  source?: string;
  candles?: Candle[];
  indicators?: Record<string, any>;
  [key: string]: any;
}

interface IndicatorCandleChartProps {
  symbol?: string;
  timeframe: string;
  expiry?: string;
  atmStrike?: number | null;
  availableStrikes?: number[];
  selectedStrike?: number | null;
  onStrikeChange?: (strike: number) => void;
  optionType?: "CE" | "PE";
  onOptionTypeChange?: (type: "CE" | "PE") => void;
  onIndicatorsUpdate: (ind: ChartStats | null) => void;
  onStatusUpdate: (message: string) => void;
}

const overlays = [
  "MA8",
  "WMA8",
  "EMA9",
  "EMA21",
  "EMA50",
  "EMA200",
  "Bollinger",
  "VWAP",
  "RSI",
  "MACD",
  "ATR",
  "MFI",
  "PVT",
  "Volume"
];

const fields: Record<string, string> = {
  MA8: "ma8",
  WMA8: "wma8",
  EMA9: "ema9",
  EMA21: "ema21",
  EMA50: "ema50",
  EMA200: "ema200",
  VWAP: "vwap",
  RSI: "rsi14",
  ATR: "atr14",
  MFI: "mfi14",
  PVT: "pvt",
  Volume: "volume"
};

const colors: Record<string, string> = {
  ma8: "#085740ff",
  wma8: "#b50842ff",
  ema9: "#00a6ff",
  ema21: "#f5b82e",
  ema50: "#da7dff",
  ema200: "#f58052",
  vwap: "#4a0cceff",
  bb_upper: "#3ada9dff",
  bb_middle: "#7db2d0ff",
  bb_lower: "#d1346eff",
  rsi14: "#9013f0ff",
  atr14: "#3e8ef0ff",
  macd_line: "#0e16fdff",
  macd_signal: "#f5a110ff",
  mfi14: "#e6a23c",
  pvt: "#19b7df",
  volume: "#19e6d2ff"
};

const normalizeTimeframe = (value: string) => {
  const normalized = value.toLowerCase();

  if (normalized === "1hour" || normalized === "1h") return "1H";
  if (normalized === "1d") return "1D";
  if (normalized === "1w" || normalized === "w") return "W";

  return normalized;
};

const getNumber = (value: unknown): number | null => {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return null;
  }

  return value;
};

const getIndicatorValueAtTime = (
  points: unknown,
  candleTime: number
): number | null => {
  if (!Array.isArray(points)) return null;

  const matchingPoint = [...points].reverse().find(
    (point): point is Point =>
      point !== null &&
      typeof point === "object" &&
      Number(point.time) === candleTime &&
      typeof point.value === "number" &&
      Number.isFinite(point.value)
  );

  return matchingPoint ? matchingPoint.value : null;
};

const getLastTwoValues = (
  points: unknown
): { previous: number | null; current: number | null } => {
  if (!Array.isArray(points)) {
    return { previous: null, current: null };
  }

  const validPoints = points.filter(
    (point): point is { time: number; value: number } =>
      point !== null &&
      typeof point === "object" &&
      typeof (point as Point).time === "number" &&
      typeof (point as Point).value === "number" &&
      Number.isFinite((point as Point).value)
  );

  if (validPoints.length < 2) {
    return {
      previous: null,
      current: validPoints.length === 1 ? validPoints[0].value : null
    };
  }

  return {
    previous: validPoints[validPoints.length - 2].value,
    current: validPoints[validPoints.length - 1].value
  };
};

const normalizeCandles = (items: unknown): Candle[] => {
  if (!Array.isArray(items)) return [];

  const byTime = new Map<number, Candle>();

  for (const item of items) {
    if (!item || typeof item !== "object") continue;

    const time = Number(item.time);
    const open = Number(item.open);
    const high = Number(item.high);
    const low = Number(item.low);
    const close = Number(item.close);

    if (
      !Number.isFinite(time) ||
      !Number.isFinite(open) ||
      !Number.isFinite(high) ||
      !Number.isFinite(low) ||
      !Number.isFinite(close)
    ) {
      continue;
    }

    byTime.set(time, {
      time,
      open,
      high,
      low,
      close,
      volume: Number.isFinite(Number(item.volume))
        ? Number(item.volume)
        : undefined
    });
  }

  return [...byTime.values()].sort((a, b) => a.time - b.time);
};

const mergeCandles = (
  existing: Candle[],
  incoming: Candle[]
): Candle[] => {
  return normalizeCandles([...existing, ...incoming]);
};

const mergePoints = (existing: unknown, incoming: unknown): Point[] => {
  const byTime = new Map<number, Point>();

  const add = (items: unknown) => {
    if (!Array.isArray(items)) return;

    for (const item of items) {
      if (!item || typeof item !== "object") continue;

      const time = Number(item.time);
      const value = Number(item.value);

      if (!Number.isFinite(time) || !Number.isFinite(value)) continue;

      byTime.set(time, {
        time,
        value,
        ...(typeof item.color === "string" ? { color: item.color } : {})
      });
    }
  };

  add(existing);
  add(incoming);

  return [...byTime.values()].sort((a, b) => a.time - b.time);
};

const mergePayload = (
  existing: ChartPayload | null,
  incoming: ChartPayload
): ChartPayload => {
  if (!existing) {
    return {
      ...incoming,
      candles: normalizeCandles(incoming.candles)
    };
  }

  const merged: ChartPayload = {
    ...existing,
    ...incoming,
    candles: mergeCandles(
      existing.candles || [],
      incoming.candles || []
    )
  };

  const keys = new Set([
    ...Object.keys(existing),
    ...Object.keys(incoming)
  ]);

  for (const key of keys) {
    if (
      key === "candles" ||
      key === "indicators" ||
      key === "option_contract"
    ) {
      continue;
    }

    const oldValue = existing[key];
    const newValue = incoming[key];

    if (Array.isArray(oldValue) || Array.isArray(newValue)) {
      merged[key] = mergePoints(oldValue, newValue);
    }
  }

  merged.indicators = {
    ...(existing.indicators || {}),
    ...(incoming.indicators || {})
  };

  return merged;
};

export default function IndicatorCandleChart({
  symbol = "NIFTY",
  timeframe,
  expiry = "",
  atmStrike = null,
  availableStrikes = [],
  selectedStrike = null,
  onStrikeChange,
  optionType = "CE",
  onOptionTypeChange,
  onIndicatorsUpdate,
  onStatusUpdate
}: IndicatorCandleChartProps) {
  const host = useRef<HTMLDivElement>(null);
  const scrollHost = useRef<HTMLDivElement>(null);
  const range = useRef<LogicalRange | null>(null);
  const chartKey = useRef("");

  // Global application theme
  const [theme, setTheme] = useState<"dark" | "light">(() => {
    return document.documentElement.dataset.theme === "light"
      ? "light"
      : "dark";
  });

  // Listen for global theme changes
  useEffect(() => {
    const root = document.documentElement;

    const observer = new MutationObserver(() => {
      setTheme(
        root.dataset.theme === "light" ? "light" : "dark"
      );
    });

    observer.observe(root, {
      attributes: true,
      attributeFilter: ["data-theme"]
    });

    return () => observer.disconnect();
  }, []);

  const isLight = theme === "light";

  const marketSymbol = symbol.toUpperCase();

  const [instrument, setInstrument] = useState(
    marketSymbol === "NIFTY" ? "NIFTY_FUT" : marketSymbol
  );

  const effectiveInstrument =
    instrument === "NIFTY_FUT" && marketSymbol === "NIFTY"
      ? "NIFTY_FUT"
      : marketSymbol;

  const [selectedTimeframe, setSelectedTimeframe] = useState(
    normalizeTimeframe(timeframe || "15m")
  );

  const [enabled, setEnabled] = useState([
    "MA8",
    "WMA8",
    "MACD",
    "VWAP",
    "Volume",
    "MFI",
    "PVT"
  ]);

  const [feed, setFeed] = useState<{
    status: string;
    quoteTime: number | null;
    key: string;
    warmup: number;
    closed: boolean;
  } | null>(null);

  const [now, setNow] = useState(Date.now());
  const [stats, setStats] = useState<ChartStats | null>(null);

  const panes = enabled.filter(s =>
    ["RSI", "MACD", "ATR", "MFI", "PVT", "Volume"].includes(s)
  ).length;

  const validStrikes = availableStrikes
    .filter((strike): strike is number =>
      typeof strike === "number" && Number.isFinite(strike)
    )
    .sort((a, b) => a - b);

  const chartStrike =
    selectedStrike ??
    (atmStrike != null && validStrikes.includes(atmStrike)
      ? atmStrike
      : null);

  const isOptionChart = chartStrike !== null;

  useEffect(() => {
    setInstrument(
      marketSymbol === "NIFTY" ? "NIFTY_FUT" : marketSymbol
    );

    range.current = null;
  }, [marketSymbol]);

  useEffect(() => {
    setSelectedTimeframe(normalizeTimeframe(timeframe || "15m"));
  }, [timeframe]);

  useEffect(() => {
    const id = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(id);
  }, []);

  useEffect(() => {
    range.current = null;
    setStats(null);
    setFeed(null);
    onIndicatorsUpdate(null);
  }, [
    marketSymbol,
    expiry,
    chartStrike,
    optionType,
    onIndicatorsUpdate
  ]);

  useEffect(() => {
    if (!host.current || !scrollHost.current) return;

    const key = [
      effectiveInstrument,
      selectedTimeframe,
      expiry,
      chartStrike ?? "",
      optionType
    ].join(":");

    if (chartKey.current !== key) {
      range.current = null;
      chartKey.current = key;
    }

    const chart = createChart(host.current, {
      autoSize: true,

      layout: {
        background: {
          type: ColorType.Solid,
          color: isLight ? "#ffffff" : "#06121e"
        },
        textColor: isLight ? "#475569" : "#9cb0c6",
        fontSize: 10
      },

      grid: {
        vertLines: {
          color: isLight ? "#e8edf3" : "#12283a"
        },
        horzLines: {
          color: isLight ? "#e8edf3" : "#12283a"
        }
      },

      rightPriceScale: {
        borderColor: isLight ? "#cbd5e1" : "#1b3447",
        textColor: isLight ? "#475569" : "#9cb0c6"
      },

      timeScale: {
        timeVisible: true,
        borderColor: isLight ? "#cbd5e1" : "#1b3447",
        ticksVisible: true,

        tickMarkFormatter: (t: Time) =>
          new Date(Number(t) * 1000).toLocaleTimeString(
            "en-IN",
            {
              timeZone: "Asia/Kolkata",
              hour: "2-digit",
              minute: "2-digit",
              hour12: false
            }
          )
      },

      localization: {
        timeFormatter: (t: Time) =>
          new Date(Number(t) * 1000).toLocaleString(
            "en-IN",
            { timeZone: "Asia/Kolkata" }
          )
      }
    });

    const candles = chart.addSeries(CandlestickSeries, {
      upColor: "#00d6a3",
      downColor: "#ff4566",
      wickUpColor: "#00d6a3",
      wickDownColor: "#ff4566",
      borderVisible: false,
      priceLineVisible: false
    });

    let quoteLine:
      ReturnType<typeof candles.createPriceLine> | undefined;

    const lines: Record<string, ISeriesApi<"Line">> = {};

    const addLine = (lineKey: string, pane = 0) => {
      const series = chart.addSeries(
        LineSeries,
        {
          title: lineKey.toUpperCase(),
          color: colors[lineKey] || "#aabbcc",
          lineWidth: 1,
          priceLineVisible: false,
          lastValueVisible: true
        },
        pane
      );

      lines[lineKey] = series;
      return series;
    };

    for (const name of ["MA8", "WMA8"]) {
      if (enabled.includes(name)) addLine(fields[name]);
    }

    for (const name of [
      "EMA9",
      "EMA21",
      "EMA50",
      "EMA200",
      "VWAP"
    ]) {
      if (enabled.includes(name)) addLine(fields[name]);
    }

    if (enabled.includes("Bollinger")) {
      for (const lineKey of ["bb_upper", "bb_middle", "bb_lower"]) {
        addLine(lineKey);
      }
    }

    let pane = 1;

    if (enabled.includes("RSI")) {
      const rsi = addLine("rsi14", pane++);

      for (const level of [30, 50, 70]) {
        rsi.createPriceLine({
          price: level,
          color: level === 50 ? "#566778" : "#9970bb",
          lineWidth: 1,
          lineStyle: LineStyle.Dashed,
          axisLabelVisible: true,
          title: String(level)
        });
      }

      rsi.applyOptions({
        autoscaleInfoProvider: () => ({
          priceRange: { minValue: 0, maxValue: 100 }
        })
      });
    }

    let macdHistogram: ISeriesApi<"Histogram"> | undefined;

    if (enabled.includes("MACD")) {
      addLine("macd_line", pane);
      addLine("macd_signal", pane);

      macdHistogram = chart.addSeries(
        HistogramSeries,
        {
          title: "MACD histogram",
          priceLineVisible: false
        },
        pane++
      );
    }

    if (enabled.includes("ATR")) addLine("atr14", pane++);

    if (enabled.includes("MFI")) {
      const mfi = addLine("mfi14", pane++);

      for (const level of [20, 50, 80]) {
        mfi.createPriceLine({
          price: level,
          color: level === 50 ? "#566778" : "#b58a42",
          lineWidth: 1,
          lineStyle: LineStyle.Dashed,
          axisLabelVisible: true,
          title: String(level)
        });
      }

      mfi.applyOptions({
        autoscaleInfoProvider: () => ({
          priceRange: { minValue: 0, maxValue: 100 }
        })
      });
    }

    if (enabled.includes("PVT")) addLine("pvt", pane++);

    const volume = enabled.includes("Volume")
      ? chart.addSeries(
        HistogramSeries,
        {
          title: "Volume",
          priceFormat: { type: "volume" },
          priceLineVisible: false,
          lastValueVisible: true
        },
        pane++
      )
      : undefined;

    chart.panes().forEach((p, i) => {
      p.setHeight(i === 0 ? 280 : 110);
    });

    const scroll = attachChartScrollbar(chart, scrollHost.current);

    let active = true;
    let loaded = false;
    let historyLoading = false;
    let historyExhausted = false;

    let timer: ReturnType<typeof setTimeout> | undefined;
    let controller: AbortController | undefined;

    let accumulatedData: ChartPayload | null = null;
    let oldestLoadedTime: number | null = null;
    let lastHistoryRequestTime = 0;

    const HISTORY_TRIGGER_DISTANCE = 12;
    const HISTORY_REQUEST_GAP = 1000;

    setStats(null);
    setFeed(null);
    onIndicatorsUpdate(null);

    const contractLabel = isOptionChart
      ? `${marketSymbol} ${expiry} ${chartStrike} ${optionType}`
      : effectiveInstrument;

    onStatusUpdate(
      `Loading ${contractLabel} Kite candles and indicators…`
    );

    const buildParams = (
      before?: number,
      session = false
    ) => {
      const params = new URLSearchParams({
        symbol: isOptionChart ? marketSymbol : effectiveInstrument,
        timeframe: selectedTimeframe,
        count: "1000",
        session: session ? "true" : "false"
      });

      if (isOptionChart) {
        params.set("expiry", expiry);
        params.set("strike", String(chartStrike));
        params.set("option_type", optionType);
      }

      if (before !== undefined) {
        params.set("before", String(before));
      }

      return params;
    };

    const endpoint = isOptionChart
      ? "/api/chart/option-candles"
      : "/api/chart/candles";

    const validateResponse = (data: ChartPayload) => {
      if (
        data.source !== "kite" ||
        !Array.isArray(data.candles) ||
        data.candles.length === 0
      ) {
        throw new Error("Actual Kite candles required");
      }

      if (
        data.symbol &&
        String(data.symbol).toUpperCase() !==
        (isOptionChart
          ? marketSymbol
          : effectiveInstrument).toUpperCase()
      ) {
        throw new Error(
          `Received ${data.symbol} data while ${contractLabel} is selected.`
        );
      }

      if (isOptionChart) {
        const returnedStrike = Number(
          data.option_contract?.strike ?? data.selected_strike
        );

        const returnedType = String(
          data.option_contract?.option_type ??
          data.selected_option_type ??
          ""
        ).toUpperCase();

        if (
          returnedStrike !== chartStrike ||
          returnedType !== optionType
        ) {
          throw new Error(
            `Backend returned a different option contract. Expected ${chartStrike} ${optionType}.`
          );
        }
      }
    };

    const withSession = (points: unknown): Point[] => {
      if (!Array.isArray(points)) return [];

      return points
        .filter(
          (p): p is Point =>
            !!p &&
            typeof p === "object" &&
            Number.isFinite(Number(p.time)) &&
            Number.isFinite(Number(p.value))
        )
        .map(p => ({
          ...p,
          time: Number(p.time)
        }));
    };

    const renderAccumulatedData = (
      preserveRange: boolean,
      prependCount = 0
    ) => {
      if (!accumulatedData) return;

      const bars = normalizeCandles(accumulatedData.candles);

      if (!bars.length) return;

      const oldRange = preserveRange
        ? chart.timeScale().getVisibleLogicalRange()
        : null;

      candles.setData(
        bars.map(c => ({
          ...c,
          time: c.time as UTCTimestamp
        }))
      );

      for (const [lineKey, series] of Object.entries(lines)) {
        series.setData(
          withSession(accumulatedData?.[lineKey]).map(p => ({
            ...p,
            time: p.time as UTCTimestamp
          }))
        );
      }

      macdHistogram?.setData(
        withSession(accumulatedData.macd_histogram).map(p => ({
          ...p,
          time: p.time as UTCTimestamp,
          color: p.value >= 0 ? "#00b895" : "#ff4566"
        }))
      );

      volume?.setData(
        withSession(accumulatedData.volume).map(p => ({
          ...p,
          time: p.time as UTCTimestamp,
          color: p.color || "#26a69a"
        }))
      );

      scroll.setExtent(bars.length);

      if (!loaded) {
        if (range.current) {
          chart.timeScale().setVisibleLogicalRange(range.current);
        } else {
          scroll.showWindow(bars.length - 1, 60);
        }

        loaded = true;
      } else if (oldRange) {
        const shift = Math.max(0, prependCount);

        chart.timeScale().setVisibleLogicalRange({
          from: oldRange.from + shift,
          to: oldRange.to + shift
        });
      }

      oldestLoadedTime = bars[0].time;
    };

    const fetchHistory = async () => {
      if (
        !active ||
        historyLoading ||
        historyExhausted ||
        oldestLoadedTime === null
      ) {
        return;
      }

      const nowMs = Date.now();

      if (nowMs - lastHistoryRequestTime < HISTORY_REQUEST_GAP) {
        return;
      }

      historyLoading = true;
      lastHistoryRequestTime = nowMs;

      const beforeTime = oldestLoadedTime - 1;
      const historyController = new AbortController();

      const historyTimeout = setTimeout(
        () => historyController.abort(),
        20000
      );

      try {
        const params = buildParams(beforeTime, false);

        const response = await fetch(
          apiUrl(`${endpoint}?${params.toString()}`),
          { signal: historyController.signal }
        );

        const data: ChartPayload = await response.json();

        if (!response.ok) {
          throw new Error(
            typeof data.detail === "string"
              ? data.detail
              : "Historical candles unavailable"
          );
        }

        validateResponse(data);

        if (!active) return;

        const incomingCandles = normalizeCandles(data.candles);
        const previousOldest = oldestLoadedTime;

        const olderCandles = incomingCandles.filter(
          candle => candle.time < (previousOldest ?? Infinity)
        );

        if (!olderCandles.length) {
          historyExhausted = true;
          return;
        }

        const oldTotal = normalizeCandles(
          accumulatedData?.candles
        ).length;

        accumulatedData = mergePayload(accumulatedData, data);

        const newTotal = normalizeCandles(
          accumulatedData?.candles
        ).length;

        const addedCount = Math.max(0, newTotal - oldTotal);

        renderAccumulatedData(true, addedCount);

        onStatusUpdate(
          `Kite history loaded · ${newTotal} bars · ${olderCandles.length} older bars added · scroll left for more`
        );

      } catch (error) {
        if (
          active &&
          !(error instanceof Error && error.name === "AbortError")
        ) {
          console.warn("Historical chart loading:", error);
        }
      } finally {
        clearTimeout(historyTimeout);
        historyLoading = false;
      }
    };

    const onVisibleRangeChanged = (visibleRange: LogicalRange | null) => {
      if (!visibleRange || !loaded) return;

      range.current = visibleRange;

      if (visibleRange.from <= HISTORY_TRIGGER_DISTANCE) {
        void fetchHistory();
      }
    };

    chart.timeScale().subscribeVisibleLogicalRangeChange(
      onVisibleRangeChanged
    );

    const load = async () => {
      controller = new AbortController();
      const currentController = controller;

      const timeout = setTimeout(
        () => currentController.abort(),
        15000
      );

      try {
        const params = buildParams(undefined, true);

        const response = await fetch(
          apiUrl(`${endpoint}?${params.toString()}`),
          { signal: currentController.signal }
        );

        const data: ChartPayload = await response.json();

        if (!response.ok) {
          throw new Error(
            typeof data.detail === "string"
              ? data.detail
              : "Chart unavailable"
          );
        }

        validateResponse(data);

        if (!active) return;

        const quoteStatus = data.quote_status || data.status;

        setFeed({
          status: quoteStatus,
          quoteTime: data.quote_time ?? null,
          key: data.quote_key || data.instrument,
          warmup: data.warmup_bars || 0,
          closed: !!data.last_candle_closed
        });

        if (typeof data.indicators?.ltp === "number") {
          const options = {
            price: data.indicators.ltp,
            title:
              quoteStatus === "fresh"
                ? "Kite LTP"
                : "STALE / UNVERIFIED LTP",
            color:
              quoteStatus === "fresh"
                ? "#00d6a3"
                : "#8fa1b2",
            axisLabelVisible: true
          };

          if (quoteLine) {
            quoteLine.applyOptions(options);
          } else {
            quoteLine = candles.createPriceLine(options);
          }
        }

        accumulatedData = mergePayload(accumulatedData, data);

        renderAccumulatedData(loaded);

        const bars = normalizeCandles(accumulatedData.candles);

        const pvtPoints = getLastTwoValues(accumulatedData.pvt);
        const pvtSignalPoints = getLastTwoValues(
          accumulatedData.pvt_signal_line
        );

        const pvtPrevious =
          getNumber(data.indicators?.pvt_previous) ??
          pvtPoints.previous;

        const pvtSignalLinePrevious =
          getNumber(data.indicators?.pvt_signal_line_previous) ??
          pvtSignalPoints.previous;

        let trend15Ema9: number | null = null;
        let trend15Ema21: number | null = null;

        if (selectedTimeframe.toLowerCase() === "15m") {
          trend15Ema9 = getNumber(data.indicators?.ema9);
          trend15Ema21 = getNumber(data.indicators?.ema21);
        } else {
          try {
            const trendParams = buildParams(undefined, true);
            trendParams.set("timeframe", "15m");

            const trendResponse = await fetch(
              apiUrl(`${endpoint}?${trendParams.toString()}`),
              { signal: currentController.signal }
            );

            if (trendResponse.ok) {
              const trendData: ChartPayload =
                await trendResponse.json();

              const validTrendResponse =
                trendData.source === "kite" &&
                Array.isArray(trendData.candles) &&
                trendData.candles.length > 0;

              const sameUnderlying =
                !trendData.symbol ||
                String(trendData.symbol).toUpperCase() ===
                (isOptionChart
                  ? marketSymbol
                  : effectiveInstrument).toUpperCase();

              let sameOptionContract = true;

              if (isOptionChart) {
                const trendStrike = Number(
                  trendData.option_contract?.strike ??
                  trendData.selected_strike
                );

                const trendType = String(
                  trendData.option_contract?.option_type ??
                  trendData.selected_option_type ??
                  ""
                ).toUpperCase();

                sameOptionContract =
                  trendStrike === chartStrike &&
                  trendType === optionType;
              }

              if (
                validTrendResponse &&
                sameUnderlying &&
                sameOptionContract
              ) {
                trend15Ema9 = getNumber(
                  trendData.indicators?.ema9
                );

                trend15Ema21 = getNumber(
                  trendData.indicators?.ema21
                );
              }
            }
          } catch (trendError) {
            if (
              trendError instanceof Error &&
              trendError.name === "AbortError"
            ) {
              throw trendError;
            }

            trend15Ema9 = null;
            trend15Ema21 = null;
          }
        }

        if (!active) return;

        const latestCandleTime = Number(
          bars[bars.length - 1]?.time
        );

        const chartMa8 = getIndicatorValueAtTime(
          accumulatedData.ma8,
          latestCandleTime
        );

        const chartWma8 = getIndicatorValueAtTime(
          accumulatedData.wma8,
          latestCandleTime
        );

        const previousCandleTime = Number(
          bars[bars.length - 2]?.time
        );

        const previousChartMa8 = Number.isFinite(previousCandleTime)
          ? getIndicatorValueAtTime(
            accumulatedData.ma8,
            previousCandleTime
          )
          : null;

        const previousChartWma8 = Number.isFinite(previousCandleTime)
          ? getIndicatorValueAtTime(
            accumulatedData.wma8,
            previousCandleTime
          )
          : null;

        let crossoverDirection: "BULLISH" | "BEARISH" | "NONE" = "NONE";

        if (
          previousChartMa8 !== null &&
          previousChartWma8 !== null &&
          chartMa8 !== null &&
          chartWma8 !== null
        ) {
          if (
            previousChartWma8 <= previousChartMa8 &&
            chartWma8 > chartMa8
          ) {
            crossoverDirection = "BULLISH";
          } else if (
            previousChartWma8 >= previousChartMa8 &&
            chartWma8 < chartMa8
          ) {
            crossoverDirection = "BEARISH";
          }
        }

        const quoteTime = getNumber(data.quote_time);

        const quoteIsFresh =
          quoteStatus === "fresh" &&
          quoteTime !== null &&
          Date.now() / 1000 - quoteTime <= 90;

        const lastCandleClosed = data.last_candle_closed === true;
        const isFifteenMinuteChart =
          selectedTimeframe.toLowerCase() === "15m";

        const crossoverConfirmed =
          quoteIsFresh &&
          lastCandleClosed &&
          isFifteenMinuteChart &&
          crossoverDirection !== "NONE";

        const value: ChartStats = {
          ...(data.indicators || {}),

          ltp: getNumber(data.indicators?.ltp) ?? 0,
          change: getNumber(data.indicators?.change),
          change_pct: getNumber(data.indicators?.change_pct),
          ema9: getNumber(data.indicators?.ema9),
          ema21: getNumber(data.indicators?.ema21),
          vwap: getNumber(data.indicators?.vwap),
          rsi14: getNumber(data.indicators?.rsi14),
          macd: String(data.indicators?.macd ?? "—"),

          ma8: chartMa8,
          wma8: chartWma8,
          ma8_previous: previousChartMa8,
          wma8_previous: previousChartWma8,
          crossover_direction: crossoverDirection,
          crossover_confirmed: crossoverConfirmed,
          quote_status: String(quoteStatus || "unknown"),
          quote_time: quoteTime,
          last_candle_closed: lastCandleClosed,
          chart_timeframe: selectedTimeframe,
          instrument: data.instrument,
          pvt_previous: pvtPrevious,
          pvt_signal_line_previous: pvtSignalLinePrevious,
          pvt_signal_line:
            getNumber(data.indicators?.pvt_signal_line) ??
            pvtSignalPoints.current,
          trend15_ema9: trend15Ema9,
          trend15_ema21: trend15Ema21
        };

        setStats(value);
        onIndicatorsUpdate(value);

        onStatusUpdate(
          `${quoteStatus === "fresh" ? "Kite data" : "STALE Kite data"} · ${quoteStatus} · ${data.instrument} · ${bars.length} bars · last candle ${new Date(
            Number(bars[bars.length - 1].time) * 1000
          ).toLocaleString("en-IN", {
            timeZone: "Asia/Kolkata"
          })} IST · refresh 3s`
        );

      } catch (e) {
        if (active) {
          setStats(null);
          setFeed(null);

          quoteLine?.applyOptions({
            title: "STALE LTP",
            color: "#8fa1b2"
          });

          onIndicatorsUpdate(null);

          onStatusUpdate(
            `UNAVAILABLE / STALE · ${e instanceof Error ? e.message : "Chart failed"
            }`
          );
        }
      } finally {
        clearTimeout(timeout);

        if (active) {
          timer = setTimeout(load, 3000);
        }
      }
    };

    void load();

    return () => {
      active = false;

      range.current = chart.timeScale().getVisibleLogicalRange();

      chart.timeScale().unsubscribeVisibleLogicalRangeChange(
        onVisibleRangeChanged
      );

      clearTimeout(timer);
      controller?.abort();

      scroll.destroy();
      chart.remove();
    };
  }, [
    selectedTimeframe,
    effectiveInstrument,
    enabled,
    expiry,
    chartStrike,
    optionType,
    marketSymbol,
    isOptionChart,
    onIndicatorsUpdate,
    onStatusUpdate,
    theme
  ]);

  const display = (key: string) =>
    typeof stats?.[key] === "number"
      ? (stats[key] as number).toFixed(2)
      : "—";

  const isFresh =
    feed?.status === "fresh" &&
    feed.quoteTime != null &&
    now / 1000 - feed.quoteTime <= 90;

  return (
    <>
      <div className="candle-indicator-controls">
        <select
          aria-label="Chart instrument"
          value={effectiveInstrument}
          onChange={e => {
            range.current = null;
            setInstrument(e.target.value);
          }}
        >
          <option value={marketSymbol}>
            {marketSymbol} · spot
          </option>

          {marketSymbol === "NIFTY" && (
            <option value="NIFTY_FUT">
              NIFTY · front futures
            </option>
          )}
        </select>

        <select
          aria-label="Option strike price"
          value={chartStrike ?? ""}
          onChange={e => {
            const value = Number(e.target.value);

            if (Number.isFinite(value) && onStrikeChange) {
              range.current = null;
              onStrikeChange(value);
            }
          }}
          disabled={!validStrikes.length || !onStrikeChange}
        >
          {validStrikes.length ? (
            validStrikes.map(strike => (
              <option key={strike} value={strike}>
                {strike}
                {strike === atmStrike ? " · ATM" : ""}
              </option>
            ))
          ) : (
            <option value="">
              Waiting for strikes…
            </option>
          )}
        </select>

        <select
          aria-label="Option type"
          value={optionType}
          onChange={e => {
            onOptionTypeChange?.(
              e.target.value as "CE" | "PE"
            );
          }}
        >
          <option value="CE">CE</option>
          <option value="PE">PE</option>
        </select>

        <details>
          <summary>Indicators</summary>

          <div className="candle-indicator-menu">
            {overlays.map(name => (
              <label key={name}>
                <input
                  type="checkbox"
                  checked={enabled.includes(name)}
                  onChange={() =>
                    setEnabled(v =>
                      v.includes(name)
                        ? v.filter(n => n !== name)
                        : [...v, name]
                    )
                  }
                />

                <span
                  style={{
                    color:
                      name === "MA8"
                        ? colors.ma8
                        : name === "WMA8"
                          ? colors.wma8
                          : name === "MFI"
                            ? colors.mfi14
                            : name === "PVT"
                              ? colors.pvt
                              : undefined
                  }}
                >
                  {name}
                </span>
              </label>
            ))}
          </div>
        </details>
      </div>

      <div
        className="oi-caption"
        role="status"
        style={{
          color: isFresh ? "#00d6a3" : "#ffbb55"
        }}
      >
        {feed ? (
          <>
            KITE API · {feed.key} · {selectedTimeframe} ·{" "}
            {isFresh ? "FRESH SNAPSHOT" : "STALE / UNVERIFIED"}

            <br />

            Quote:{" "}
            {feed.quoteTime
              ? new Date(feed.quoteTime * 1000).toLocaleString(
                "en-IN",
                { timeZone: "Asia/Kolkata" }
              )
              : "Timestamp missing"
            } IST · {feed.warmup} warm-up bars · Latest candle{" "}
            {feed.closed ? "closed" : "forming"}
          </>
        ) : (
          "Waiting for verified Kite response…"
        )}
      </div>

      <div
        className="indicator-candle-host"
        ref={host}
        style={{
          height: 300 + panes * 110,
          background: isLight ? "#ffffff" : "#06121e"
        }}
      />

      <div
        className="chart-horizontal-scroll"
        ref={scrollHost}
        tabIndex={0}
        aria-label="Scroll candles and all indicator panes"
      />

      <div className="candle-indicator-values">
        {[
          "ltp",
          "ma8",
          "wma8",
          "ema9",
          "ema21",
          "ema50",
          "ema200",
          "vwap",
          "rsi14",
          "macd_value",
          "macd_signal",
          "macd_histogram",
          "mfi14",
          "pvt",
          "atr14",
          "bb_upper",
          "bb_middle",
          "bb_lower",
          "volume"
        ].map(key => (
          <span key={key}>
            {key.replaceAll("_", " ").toUpperCase()}{" "}
            <b
              style={{
                color: colors[key] || (isLight ? "#334155" : "#d4e0eb")
              }}
            >
              {display(key)}
            </b>
          </span>
        ))}
      </div>
    </>
  );
}