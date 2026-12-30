
import { useCallback, useEffect, useMemo, useState } from "react";
import {
    Activity,
    RefreshCw,
    TrendingUp,
    TrendingDown,
    X,
    Layers3,
    Clock3,
} from "lucide-react";
import { apiUrl } from "./config/api";
import "./PaperTradingPanel.css";

type Market =
    | "NIFTY"
    | "BANKNIFTY"
    | "FINNIFTY"
    | "MIDCPNIFTY"
    | "NIFTYNXT50"
    | "SENSEX"
    | "BANKEX";

type OptionType = "CE" | "PE";

type ContractSide = {
    trading_symbol: string;
    lot_size: number;
};

type Contract = {
    strike: number;
    CE?: ContractSide | null;
    PE?: ContractSide | null;
};

type QuotePreview = {
    success: boolean;
    action: "BUY" | "SELL" | "EXIT";
    trade_id?: string;
    trading_symbol: string;
    price: number;
    price_source: string;
    lot_size: number;
    lots: number;
    quantity: number;
    total_value: number;
    available_quantity: number;
    quote_timestamp?: string;
    entry_price?: number;
    entry_value?: number;
    estimated_pnl?: number;
    remaining_lots?: number;
    remaining_lots_after?: number;
};

type Position = {
    "Trade ID": string;
    Date: string;
    "Entry Time": string;
    "Exit Time"?: string;
    "Trading Symbol": string;
    Exchange: string;
    Strike: number;
    "Option Type": string;
    "Lot Size"?: number | string;
    Lots: number;
    Quantity: number;
    "Remaining Lots"?: number | string;
    "Remaining Quantity"?: number | string;
    "Buy Price"?: number | string;
    "Sell Price"?: number | string;
    "Gross P&L"?: number | string;
    "Realized P&L"?: number | string;
    "Exit Value"?: number | string;
    Status: string;
    "Position Side"?: "BUY" | "SELL";
    entry_price?: number;
    ltp?: number | null;
    current_value?: number | null;
    unrealized_pnl?: number | null;
    price_source?: string;
};

type StatusData = {
    date: string;
    open_positions: Position[];
    today_closed_pnl: number;
    today_open_pnl: number;
    today_total_pnl: number;
    trades: Position[];
};

type Props = {
    token: string;
    selectedMarket: string;
    onMarketChange: (market: string) => void;
};

const MARKETS: Market[] = [
    "NIFTY",
    "BANKNIFTY",
    "FINNIFTY",
    "MIDCPNIFTY",
    "NIFTYNXT50",
    "SENSEX",
    "BANKEX",
];

const money = (value: number | null | undefined) =>
    value == null || !Number.isFinite(Number(value))
        ? "—"
        : new Intl.NumberFormat("en-IN", {
            style: "currency",
            currency: "INR",
            maximumFractionDigits: 2,
        }).format(Number(value));

const number = (value: number | null | undefined) =>
    value == null || !Number.isFinite(Number(value))
        ? "—"
        : Number(value).toLocaleString("en-IN");

const normalizeTradeValue = (value: unknown) =>
    String(value ?? "").trim().toUpperCase();

const entryPrice = (trade: Position) =>
    trade.entry_price != null
        ? Number(trade.entry_price)
        : Number(trade["Buy Price"] || 0);

const remainingLots = (trade: Position) => {
    const value = Number(trade["Remaining Lots"]);

    return Number.isFinite(value) && value >= 0
        ? value
        : Number(trade.Lots || 0);
};

const remainingQuantity = (trade: Position) => {
    const value = Number(trade["Remaining Quantity"]);

    return Number.isFinite(value) && value >= 0
        ? value
        : Number(trade.Quantity || 0);
};

const isOpenBuy = (trade: Position) =>
    normalizeTradeValue(trade.Status) === "OPEN" &&
    normalizeTradeValue(trade["Position Side"] || "BUY") === "BUY";

export default function PaperTradingPanel({
    token,
    selectedMarket,
    onMarketChange,
}: Props) {
    const [expiry, setExpiry] = useState("");
    const [expiries, setExpiries] = useState<string[]>([]);
    const [contracts, setContracts] = useState<Contract[]>([]);
    const [strike, setStrike] = useState("");
    const [optionType, setOptionType] = useState<OptionType>("CE");
    const [lots, setLots] = useState(1);
    const [stopLoss, setStopLoss] = useState("");
    const [target, setTarget] = useState("");
    const [status, setStatus] = useState<StatusData | null>(null);

    const [selectedSide, setSelectedSide] = useState<"BUY" | "SELL">("BUY");
    const [selectedSellTradeId, setSelectedSellTradeId] = useState("");

    const [quotePreview, setQuotePreview] = useState<QuotePreview | null>(null);
    const [quoteLoading, setQuoteLoading] = useState(false);
    const [quoteError, setQuoteError] = useState("");

    const [sellLots, setSellLots] = useState<Record<string, number>>({});
    const [sellQuotes, setSellQuotes] = useState<Record<string, QuotePreview | null>>({});
    const [sellQuoteLoading, setSellQuoteLoading] = useState<Record<string, boolean>>({});

    const [loadingContracts, setLoadingContracts] = useState(false);
    const [loadingStatus, setLoadingStatus] = useState(false);
    const [submitting, setSubmitting] = useState(false);
    const [error, setError] = useState("");
    const [notice, setNotice] = useState("");

    const headers = useMemo(
        () => ({
            "Content-Type": "application/json",
            Authorization: `Bearer ${token}`,
        }),
        [token]
    );

    const selectedContract = useMemo(() => {
        const item = contracts.find((c) => String(c.strike) === strike);
        return item?.[optionType] || null;
    }, [contracts, strike, optionType]);

    const maxLots = 1000;

    const totalQuantity = selectedContract
        ? Number(selectedContract.lot_size) * lots
        : 0;

    const loadContracts = useCallback(async (requestedExpiry = "") => {
        setLoadingContracts(true);
        setError("");
        setQuotePreview(null);

        try {
            const params = new URLSearchParams({ index: selectedMarket });

            if (requestedExpiry) {
                params.set("expiry", requestedExpiry);
            }

            const response = await fetch(
                `${apiUrl("/api/paper-trading/contracts")}?${params.toString()}`,
                { headers }
            );

            const data = await response.json();

            if (!response.ok) {
                throw new Error(data.detail || "Unable to load Kite contracts.");
            }

            const nextExpiries: string[] = data.expiries || [];
            const nextExpiry: string = data.selected_expiry || requestedExpiry || "";
            const nextContracts: Contract[] = data.contracts || [];

            setExpiries(nextExpiries);
            setExpiry(nextExpiry);
            setContracts(nextContracts);

            setStrike((current) => {
                if (nextContracts.some((c) => String(c.strike) === current)) {
                    return current;
                }

                const atm = data.atm_strike;

                const nearest = nextContracts.reduce<Contract | null>((best, item) => {
                    if (!best || atm == null) return best || item;

                    return Math.abs(item.strike - atm) < Math.abs(best.strike - atm)
                        ? item
                        : best;
                }, null);

                return nearest ? String(nearest.strike) : "";
            });
        } catch (err) {
            setContracts([]);
            setExpiries([]);
            setQuotePreview(null);

            setError(
                err instanceof Error
                    ? err.message
                    : "Contract loading failed."
            );
        } finally {
            setLoadingContracts(false);
        }
    }, [headers, selectedMarket]);

    const loadStatus = useCallback(async (showLoader = false) => {
        if (showLoader) setLoadingStatus(true);

        try {
            const response = await fetch(
                apiUrl("/api/paper-trading/status"),
                { headers }
            );

            const data = await response.json();

            if (!response.ok) {
                throw new Error(data.detail || "Unable to load paper status.");
            }

            setStatus(data);
        } catch (err) {
            if (showLoader) {
                setError(
                    err instanceof Error
                        ? err.message
                        : "Status loading failed."
                );
            }
        } finally {
            if (showLoader) setLoadingStatus(false);
        }
    }, [headers]);

    const fetchLivePreview = useCallback(async () => {
        if (!selectedContract || !strike || loadingContracts) {
            setQuotePreview(null);
            return;
        }

        setQuoteLoading(true);
        setQuoteError("");

        try {
            const params = new URLSearchParams({
                action: "BUY",
                exchange: ["SENSEX", "BANKEX"].includes(selectedMarket) ? "BFO" : "NFO",
                trading_symbol: selectedContract.trading_symbol,
                index: selectedMarket,
                lots: String(lots),
            });

            const response = await fetch(
                `${apiUrl("/api/paper-trading/quote")}?${params.toString()}`,
                { headers }
            );

            const data = await response.json();

            if (!response.ok) {
                throw new Error(data.detail || "Live Kite price unavailable.");
            }

            setQuotePreview(data);
        } catch (err) {
            setQuotePreview(null);

            setQuoteError(
                err instanceof Error
                    ? err.message
                    : "Live quote unavailable."
            );
        } finally {
            setQuoteLoading(false);
        }
    }, [headers, selectedContract, selectedMarket, lots, strike, loadingContracts]);

    const fetchSellPreview = useCallback(async (
        trade: Position,
        requestedLots: number
    ) => {
        const id = trade["Trade ID"];

        if (!id || requestedLots < 1 || requestedLots > remainingLots(trade)) {
            setSellQuotes((current) => ({ ...current, [id]: null }));
            return;
        }

        setSellQuoteLoading((current) => ({
            ...current,
            [id]: true
        }));

        try {
            const params = new URLSearchParams({
                action: "SELL",
                trade_id: id,
                lots: String(requestedLots),
            });

            const response = await fetch(
                `${apiUrl("/api/paper-trading/quote")}?${params.toString()}`,
                { headers }
            );

            const data = await response.json();

            if (!response.ok) {
                throw new Error(data.detail || "Unable to get live SELL price.");
            }

            setSellQuotes((current) => ({
                ...current,
                [id]: data
            }));
        } catch (err) {
            setSellQuotes((current) => ({
                ...current,
                [id]: null
            }));

            setError(
                err instanceof Error
                    ? err.message
                    : "Live SELL quote unavailable."
            );
        } finally {
            setSellQuoteLoading((current) => ({
                ...current,
                [id]: false
            }));
        }
    }, [headers]);

    useEffect(() => {
        void loadContracts();
    }, [loadContracts]);

    useEffect(() => {
        void loadStatus(true);

        const timer = window.setInterval(
            () => void loadStatus(false),
            3000
        );

        return () => window.clearInterval(timer);
    }, [loadStatus]);

    useEffect(() => {
        setQuotePreview(null);

        if (!selectedContract || loadingContracts) return;

        void fetchLivePreview();

        const timer = window.setInterval(
            () => void fetchLivePreview(),
            2000
        );

        return () => window.clearInterval(timer);
    }, [fetchLivePreview, selectedContract, loadingContracts]);

    const handleLotsChange = (value: string) => {
        if (value === "") {
            setLots(1);
            return;
        }

        const parsed = Number(value);

        if (!Number.isFinite(parsed)) return;

        setLots(Math.min(maxLots, Math.max(1, Math.floor(parsed))));
    };

    const submitBuy = async () => {
        if (selectedSide !== "BUY") {
            setError("Please select BUY mode to place a paper BUY.");
            return;
        }

        if (!selectedContract) {
            setError("Please select a valid Kite CE/PE contract.");
            return;
        }

        if (!Number.isInteger(lots) || lots < 1 || lots > maxLots) {
            setError(`Lots must be between 1 and ${maxLots}.`);
            return;
        }

        if (!quotePreview || quotePreview.action !== "BUY") {
            setError("Live Kite price is not available. Please wait for the quote.");
            await fetchLivePreview();
            return;
        }

        const confirmed = window.confirm(
            `CONFIRM PAPER BUY\n\n` +
            `Contract: ${selectedContract.trading_symbol}\n` +
            `Live BUY (Best Ask): ${money(quotePreview.price)}\n` +
            `Lot Size: ${quotePreview.lot_size}\nLots: ${lots}\n` +
            `Total Quantity: ${quotePreview.quantity}\n` +
            `Total Amount: ${money(quotePreview.total_value)}\n\n` +
            `Market availability and latest Kite depth will be checked again.\n` +
            `Save this paper BUY to Google Sheets?`
        );

        if (!confirmed) return;

        setSubmitting(true);
        setError("");
        setNotice("");

        try {
            const response = await fetch(
                apiUrl("/api/paper-trading/buy"),
                {
                    method: "POST",
                    headers,
                    body: JSON.stringify({
                        exchange: ["SENSEX", "BANKEX"].includes(selectedMarket) ? "BFO" : "NFO",
                        trading_symbol: selectedContract.trading_symbol,
                        index: selectedMarket,
                        lots,
                        stop_loss: stopLoss ? Number(stopLoss) : null,
                        target: target ? Number(target) : null,
                    }),
                }
            );

            const data = await response.json();

            if (!response.ok) {
                throw new Error(data.detail || "Paper BUY failed.");
            }

            setNotice(
                `Paper BUY saved: ${selectedContract.trading_symbol} · ` +
                `${money(data.entry_price)} · ${number(data.quantity)} Qty · ` +
                `${money(data.total_value)} · ${data.fill_source}`
            );

            setQuotePreview(null);
            await loadStatus(false);
        } catch (err) {
            setError(
                err instanceof Error
                    ? err.message
                    : "Paper BUY failed."
            );
        } finally {
            setSubmitting(false);
        }
    };

    const sellPosition = async (trade: Position) => {
        if (submitting) return;

        const id = trade["Trade ID"];
        const availableLots = remainingLots(trade);
        const requestedLots = Math.floor(
            Number(sellLots[id] ?? availableLots)
        );

        if (!isOpenBuy(trade)) {
            setError(
                `SELL unavailable: Status=${trade.Status}, Side=${trade["Position Side"] || "BUY"}`
            );
            return;
        }

        if (
            !Number.isInteger(requestedLots) ||
            requestedLots < 1 ||
            requestedLots > availableLots
        ) {
            setError(`You can sell 1 to ${availableLots} remaining lots only.`);
            return;
        }

        setError("");
        setNotice("");
        setSubmitting(true);

        try {
            const params = new URLSearchParams({
                action: "SELL",
                trade_id: id,
                lots: String(requestedLots),
            });

            const quoteResponse = await fetch(
                `${apiUrl("/api/paper-trading/quote")}?${params.toString()}`,
                { headers }
            );

            const freshQuote = await quoteResponse.json();

            if (!quoteResponse.ok) {
                throw new Error(
                    freshQuote.detail || "Live SELL quote unavailable."
                );
            }

            if (
                !Number.isFinite(Number(freshQuote.price)) ||
                Number(freshQuote.price) <= 0
            ) {
                throw new Error("Valid Kite SELL bid price is unavailable.");
            }

            const left = availableLots - requestedLots;

            const confirmed = window.confirm(
                `CONFIRM PAPER SELL\n\n` +
                `Contract: ${trade["Trading Symbol"]}\n` +
                `SELL price (Kite Best Bid): ${money(freshQuote.price)}\n` +
                `Entry Price: ${money(freshQuote.entry_price)}\n` +
                `Lots to SELL: ${requestedLots}\n` +
                `Quantity to SELL: ${number(freshQuote.quantity)}\n` +
                `Exit Value: ${money(freshQuote.total_value)}\n` +
                `Expected Realized P&L: ${money(freshQuote.estimated_pnl)}\n` +
                `Remaining Lots after SELL: ${left}\n\n` +
                `Only this exact BUY contract will be reduced.\n` +
                `Save SELL to Google Sheets?`
            );

            if (!confirmed) return;

            const response = await fetch(
                apiUrl("/api/paper-trading/sell"),
                {
                    method: "POST",
                    headers,
                    body: JSON.stringify({
                        trade_id: id,
                        lots: requestedLots,
                        reason: left === 0 ? "FULL SELL" : "PARTIAL SELL",
                    }),
                }
            );

            const data = await response.json();

            if (!response.ok) {
                throw new Error(data.detail || "Paper SELL failed.");
            }

            setNotice(
                `Paper SELL saved · ${trade["Trading Symbol"]} · ` +
                `${data.sold_lots} lots / ${number(data.sold_quantity)} Qty · ` +
                `Exit ${money(data.exit_price)} · Realized P&L ${money(data.realized_pnl)} · ` +
                `Remaining ${data.remaining_lots} lots`
            );

            setSellQuotes((current) => ({
                ...current,
                [id]: null
            }));

            await loadStatus(false);
        } catch (err) {
            setError(
                err instanceof Error
                    ? err.message
                    : "Paper SELL failed."
            );
        } finally {
            setSubmitting(false);
        }
    };

    const exit = async (trade: Position) => {
        const id = trade["Trade ID"];
        const availableLots = remainingLots(trade);

        if (!isOpenBuy(trade) || availableLots < 1) {
            setError("No open BUY lots are available to exit.");
            return;
        }

        setSubmitting(true);
        setError("");
        setNotice("");

        try {
            const params = new URLSearchParams({
                action: "EXIT",
                trade_id: id,
            });

            const quoteResponse = await fetch(
                `${apiUrl("/api/paper-trading/quote")}?${params.toString()}`,
                { headers }
            );

            const quote = await quoteResponse.json();

            if (!quoteResponse.ok) {
                throw new Error(
                    quote.detail || "Unable to get current exit price."
                );
            }

            const confirmed = window.confirm(
                `CONFIRM FULL PAPER EXIT\n\n` +
                `Contract: ${trade["Trading Symbol"]}\n` +
                `Entry Price: ${money(quote.entry_price)}\n` +
                `Current SELL Price: ${money(quote.price)}\n` +
                `Price Source: ${quote.price_source}\n` +
                `Remaining Lots: ${number(availableLots)}\n` +
                `Quantity: ${number(quote.quantity)}\n` +
                `Exit Amount: ${money(quote.total_value)}\n` +
                `Expected Realized P&L: ${money(quote.estimated_pnl)}\n\n` +
                `This closes all remaining lots of this BUY position.\n` +
                `Save full EXIT to Google Sheets?`
            );

            if (!confirmed) return;

            const response = await fetch(
                apiUrl("/api/paper-trading/exit"),
                {
                    method: "POST",
                    headers,
                    body: JSON.stringify({
                        trade_id: id,
                        reason: "MANUAL EXIT"
                    }),
                }
            );

            const data = await response.json();

            if (!response.ok) {
                throw new Error(data.detail || "Paper EXIT failed.");
            }

            setNotice(
                `Full EXIT saved · Exit Price ${money(data.exit_price)} · ` +
                `Realized P&L ${money(data.pnl ?? data.realized_pnl)}`
            );

            await loadStatus(false);
        } catch (err) {
            setError(
                err instanceof Error
                    ? err.message
                    : "Paper EXIT failed."
            );
        } finally {
            setSubmitting(false);
        }
    };

    const openPositions = status?.open_positions || [];
    const trades = status?.trades || [];

    // Exact trading_symbol locks the selected market, expiry, strike and CE/PE.
    const matchingSellPositions = openPositions.filter((position) =>
        isOpenBuy(position) &&
        remainingLots(position) > 0 &&
        !!selectedContract &&
        normalizeTradeValue(position["Trading Symbol"]) ===
        normalizeTradeValue(selectedContract.trading_symbol)
    );

    const sameStrikePositions = openPositions.filter((position) =>
        isOpenBuy(position) &&
        remainingLots(position) > 0 &&
        Number(position.Strike) === Number(strike) &&
        normalizeTradeValue(position["Trading Symbol"]).startsWith(
            normalizeTradeValue(selectedMarket)
        )
    );

    const sellSelectionMessage =
        sameStrikePositions.length > 0
            ? `${optionType === "PE" ? "PUT" : "CALL"} not available to sell at this strike price. You have ${sameStrikePositions.map((p) => normalizeTradeValue(p["Option Type"]) === "PE" ? "PUT" : "CALL").join(", ")} BUY position only.`
            : `No open ${optionType === "PE" ? "PUT" : "CALL"} BUY position available for ${number(Number(strike))}.`;

    const selectedSellPosition =
        matchingSellPositions.find(
            (position) => position["Trade ID"] === selectedSellTradeId
        ) || matchingSellPositions[0] || null;

    useEffect(() => {
        if (matchingSellPositions.length === 0) {
            setSelectedSellTradeId("");
            return;
        }

        if (
            !matchingSellPositions.some(
                (position) => position["Trade ID"] === selectedSellTradeId
            )
        ) {
            setSelectedSellTradeId(matchingSellPositions[0]["Trade ID"]);
        }
    }, [matchingSellPositions, selectedSellTradeId]);

    const submitSelectedSell = async () => {
        if (selectedSide !== "SELL") {
            setError("Please select SELL mode first.");
            return;
        }

        const trade = matchingSellPositions.find(
            (item) => item["Trade ID"] === selectedSellTradeId
        ) || selectedSellPosition;

        if (!trade) {
            setError(sellSelectionMessage);
            return;
        }

        await sellPosition(trade);
    };

    return (
        <section className="paper-trading">
            <div className="paper-heading">
                <div className="paper-heading-copy">
                    <div className="paper-heading-icon">
                        <Activity size={19} />
                    </div>

                    <div>
                        <h2>Paper Trading Terminal</h2>
                        <p>
                            Live Kite market depth
                            <span className="paper-live-dot" />
                            Google Sheets records
                            <span className="paper-heading-separator">·</span>
                            No real orders
                        </p>
                    </div>
                </div>

                <button
                    className="paper-refresh"
                    onClick={() => {
                        void loadContracts(expiry);
                        void loadStatus(true);
                        void fetchLivePreview();
                    }}
                    disabled={loadingContracts || loadingStatus}
                    title="Refresh data"
                >
                    <RefreshCw
                        size={16}
                        className={loadingContracts || loadingStatus ? "paper-spin" : ""}
                    />
                    <span>Refresh</span>
                </button>
            </div>

            <div className="paper-order-panel">
                <div className="paper-order-heading">
                    <div>
                        <span className="paper-eyebrow">TRADE EXECUTION</span>
                        <h3>
                            {selectedSide === "BUY"
                                ? "New Paper BUY"
                                : "SELL Existing Position"}
                        </h3>
                        <p>
                            {selectedSide === "BUY"
                                ? "Open a long option position using Kite Best Ask."
                                : "Select your existing BUY position for this exact market, expiry, strike and CALL/PUT. SELL uses Kite Best Bid."}
                        </p>
                    </div>

                    <span className="paper-order-tag">
                        <span className="paper-live-dot" /> LIVE MARKET
                    </span>
                </div>

                <div className="paper-side-selector">
                    <button
                        type="button"
                        className={`paper-side-button buy ${selectedSide === "BUY" ? "active" : ""}`}
                        onClick={() => {
                            setSelectedSide("BUY");
                            setError("");
                            setNotice("");
                        }}
                    >
                        <TrendingUp size={18} />
                        <span>
                            <b>BUY</b>
                            <small>Open Long Position · Best Ask</small>
                        </span>
                    </button>

                    <button
                        type="button"
                        className={`paper-side-button sell ${selectedSide === "SELL" ? "active" : ""}`}
                        onClick={() => {
                            setSelectedSide("SELL");
                            setError("");
                            setNotice(
                                "SELL mode selected. Open Positions માંથી જે BUY trade વેચવો હોય તેની સામે SELL દબાવો."
                            );
                        }}
                    >
                        <TrendingDown size={18} />
                        <span>
                            <b>SELL</b>
                            <small>Reduce Existing BUY · Best Bid</small>
                        </span>
                    </button>
                </div>

                <div className="paper-form-heading">
                    <Layers3 size={15} />
                    <span>Contract Selection</span>
                </div>

                <div className="paper-form-grid">
                    <label>
                        <span>Index</span>
                        <select
                            value={selectedMarket}
                            onChange={(e) => onMarketChange(e.target.value)}
                        >
                            {MARKETS.map((market) => (
                                <option key={market} value={market}>
                                    {market}
                                </option>
                            ))}
                        </select>
                    </label>

                    <label>
                        <span>Expiry</span>
                        <select
                            value={expiry}
                            onChange={(e) => {
                                setExpiry(e.target.value);
                                void loadContracts(e.target.value);
                            }}
                            disabled={loadingContracts || expiries.length === 0}
                        >
                            {expiries.map((item) => (
                                <option key={item} value={item}>
                                    {item}
                                </option>
                            ))}
                        </select>
                    </label>

                    <label>
                        <span>Strike Price</span>
                        <select
                            value={strike}
                            onChange={(e) => setStrike(e.target.value)}
                            disabled={loadingContracts || contracts.length === 0}
                        >
                            {contracts.map((item) => (
                                <option key={item.strike} value={item.strike}>
                                    {number(item.strike)}
                                </option>
                            ))}
                        </select>
                    </label>

                    <label>
                        <span>Option Type</span>
                        <select
                            value={optionType}
                            onChange={(e) => setOptionType(e.target.value as OptionType)}
                        >
                            <option value="CE">CALL (CE)</option>
                            <option value="PE">PUT (PE)</option>
                        </select>
                    </label>
                </div>

                {selectedSide === "SELL" && (
                    <div className="paper-form-grid">
                        <label>
                            <span>Your BUY position to SELL</span>
                            <select
                                value={selectedSellPosition?.["Trade ID"] || ""}
                                onChange={(e) => setSelectedSellTradeId(e.target.value)}
                                disabled={submitting || matchingSellPositions.length === 0}
                            >
                                {matchingSellPositions.length === 0 ? (
                                    <option value="">No matching open BUY position</option>
                                ) : (
                                    matchingSellPositions.map((position) => (
                                        <option key={position["Trade ID"]} value={position["Trade ID"]}>
                                            {position["Trading Symbol"]} · {position["Trade ID"]} · {remainingLots(position)} lots · Entry {money(entryPrice(position))}
                                        </option>
                                    ))
                                )}
                            </select>
                            <small>
                                Only matching OPEN BUY positions are listed. Other strikes and CALL/PUT contracts cannot be sold.
                            </small>
                        </label>
                    </div>
                )}

                <div className="paper-form-heading paper-risk-heading">
                    <Activity size={15} />
                    <span>Quantity & Risk Management</span>
                </div>

                <div className="paper-form-grid paper-risk-grid">
                    <label>
                        <span>Lots</span>
                        <input
                            type="number"
                            min={1}
                            max={maxLots}
                            step={1}
                            value={lots}
                            onChange={(e) => handleLotsChange(e.target.value)}
                            disabled={!selectedContract || submitting || selectedSide === "SELL"}
                        />
                        <small>
                            One lot = {number(selectedContract?.lot_size)} units.
                            Maximum 1000 lots; Kite depth and backend limits apply.
                        </small>
                    </label>

                    <label>
                        <span>Stop Loss <em>Optional</em></span>
                        <input
                            type="number"
                            min={0}
                            step="0.05"
                            value={stopLoss}
                            onChange={(e) => setStopLoss(e.target.value)}
                            placeholder="Enter price"
                            disabled={selectedSide === "SELL"}
                        />
                    </label>

                    <label>
                        <span>Target <em>Optional</em></span>
                        <input
                            type="number"
                            min={0}
                            step="0.05"
                            value={target}
                            onChange={(e) => setTarget(e.target.value)}
                            placeholder="Enter price"
                            disabled={selectedSide === "SELL"}
                        />
                    </label>
                </div>

                <div className="paper-contract-info">
                    <div>
                        <span>Selected Contract</span>
                        <b>{selectedContract?.trading_symbol || "—"}</b>
                    </div>
                    <div>
                        <span>Lot Size</span>
                        <b>{number(selectedContract?.lot_size)}</b>
                    </div>
                    <div>
                        <span>Selected Lots</span>
                        <b>{number(lots)}</b>
                    </div>
                    <div>
                        <span>Total Quantity</span>
                        <b>{selectedContract ? number(totalQuantity) : "—"}</b>
                    </div>
                </div>

                <div className="paper-contract-info">
                    <div>
                        <span>{selectedSide === "BUY" ? "Live BUY Price" : "SELL uses Best Bid"}</span>
                        <b className="positive">
                            {quotePreview?.action === "BUY"
                                ? money(quotePreview.price)
                                : quoteLoading ? "Loading..." : "—"}
                        </b>
                    </div>
                    <div>
                        <span>Price Source</span>
                        <b>
                            {quotePreview?.price_source ||
                                (quoteLoading ? "Loading..." : "Unavailable")}
                        </b>
                    </div>
                    <div>
                        <span>{selectedSide === "BUY" ? "Total Buy Amount" : "BUY amount"}</span>
                        <b>
                            {quotePreview?.action === "BUY"
                                ? money(quotePreview.total_value)
                                : "—"}
                        </b>
                    </div>
                    <div>
                        <span>Available Ask Depth</span>
                        <b>{number(quotePreview?.available_quantity)}</b>
                    </div>
                </div>

                {quoteError && selectedSide === "BUY" && (
                    <div className="paper-message error">
                        Live Quote: {quoteError}
                    </div>
                )}

                {selectedSide === "BUY" ? (
                    <button
                        className="paper-submit-button buy"
                        onClick={() => void submitBuy()}
                        disabled={
                            submitting ||
                            loadingContracts ||
                            quoteLoading ||
                            !selectedContract ||
                            !quotePreview ||
                            quotePreview.action !== "BUY" ||
                            lots < 1 ||
                            lots > maxLots
                        }
                    >
                        <TrendingUp size={18} />
                        {submitting
                            ? "PROCESSING..."
                            : quoteLoading
                                ? "FETCHING LIVE PRICE..."
                                : "CONFIRM PAPER BUY"}
                    </button>
                ) : (
                    <button
                        className="paper-submit-button sell"
                        onClick={() => void submitSelectedSell()}
                        disabled={
                            submitting ||
                            !selectedContract ||
                            matchingSellPositions.length === 0 ||
                            !selectedSellPosition
                        }
                        title={
                            matchingSellPositions.length === 0
                                ? sellSelectionMessage
                                : "Confirm SELL of the selected exact BUY trade"
                        }
                    >
                        <TrendingDown size={18} />
                        {submitting ? "PROCESSING..." : "CONFIRM PAPER SELL"}
                    </button>
                )}

                {selectedSide === "SELL" && matchingSellPositions.length === 0 && (
                    <div className="paper-message error">
                        {sellSelectionMessage}
                    </div>
                )}

                {selectedSide === "SELL" && (
                    <p className="paper-disclaimer">
                        SELL mode active. ઉપરથી તમારી matching BUY position પસંદ કરો. Confirm Paper Sell દબાવો; confirmation માં OK કરશો ત્યારે જ Google Sheets માં SELL entry update થશે.
                    </p>
                )}

                <p className="paper-disclaimer">
                    Paper trading only. BUY uses Kite best Ask. Market status
                    and fresh Kite depth are validated by the backend.
                    No real Zerodha order will be placed.
                </p>
            </div>

            {error && (
                <div className="paper-message error">{error}</div>
            )}

            {notice && (
                <div className="paper-message success">{notice}</div>
            )}

            <div className="paper-section">
                <div className="paper-section-title">
                    <div>
                        <span className="paper-eyebrow">LIVE MONITOR</span>
                        <h3>Open Positions</h3>
                    </div>
                    <span className="paper-count">
                        {openPositions.length} OPEN
                    </span>
                </div>

                {openPositions.length === 0 ? (
                    <div className="paper-empty">
                        <Activity size={22} />
                        <b>No open paper positions</b>
                        <span>Your active positions will appear here.</span>
                    </div>
                ) : (
                    <div className="paper-table-wrap">
                        <table className="paper-table">
                            <thead>
                                <tr>
                                    <th>Contract</th>
                                    <th>Remaining</th>
                                    <th>Entry Price</th>
                                    <th>Live Exit Price</th>
                                    <th>Unrealized P&L</th>
                                    <th>SELL Lots</th>
                                    <th>Action</th>
                                </tr>
                            </thead>

                            <tbody>
                                {openPositions.map((position) => {
                                    const id = position["Trade ID"];

                                    const side = normalizeTradeValue(
                                        position["Position Side"] || "BUY"
                                    );

                                    const availableLots = remainingLots(position);

                                    const selectedSellLots = Math.min(
                                        availableLots,
                                        Math.max(
                                            1,
                                            Math.floor(Number(sellLots[id] ?? availableLots))
                                        )
                                    );

                                    const preview = sellQuotes[id];

                                    const canSell =
                                        isOpenBuy(position) &&
                                        availableLots >= 1 &&
                                        !submitting;

                                    return (
                                        <tr key={id}>
                                            <td>
                                                <span className={`paper-side-badge ${side.toLowerCase()}`}>
                                                    {side}
                                                </span>

                                                <b className="paper-contract-symbol">
                                                    {position["Trading Symbol"]}
                                                </b>

                                                <small>
                                                    {position["Option Type"]} · {position["Entry Time"]}
                                                </small>
                                            </td>

                                            <td>
                                                <b>{number(availableLots)} lots</b>
                                                <small>
                                                    {number(remainingQuantity(position))} Qty
                                                </small>
                                            </td>

                                            <td>{money(entryPrice(position))}</td>

                                            <td>{money(position.ltp)}</td>

                                            <td
                                                className={
                                                    position.unrealized_pnl == null
                                                        ? ""
                                                        : position.unrealized_pnl >= 0
                                                            ? "positive"
                                                            : "negative"
                                                }
                                            >
                                                {money(position.unrealized_pnl)}
                                            </td>

                                            <td>
                                                <input
                                                    className="paper-sell-lots-input"
                                                    type="number"
                                                    min={1}
                                                    max={availableLots}
                                                    step={1}
                                                    value={sellLots[id] ?? availableLots}
                                                    onChange={(e) => {
                                                        const n = Math.floor(Number(e.target.value));

                                                        setSellLots((current) => ({
                                                            ...current,
                                                            [id]: Number.isFinite(n)
                                                                ? Math.min(
                                                                    availableLots,
                                                                    Math.max(1, n)
                                                                )
                                                                : 1,
                                                        }));

                                                        setSellQuotes((current) => ({
                                                            ...current,
                                                            [id]: null,
                                                        }));
                                                    }}
                                                    disabled={submitting || availableLots < 1}
                                                />

                                                <small>Max {availableLots}</small>
                                            </td>

                                            <td>
                                                <div className="paper-position-actions">
                                                    <button
                                                        type="button"
                                                        className={`paper-exit-button sell ${selectedSide === "SELL" ? "active" : ""}`}
                                                        onClick={() => {
                                                            setSelectedSide("SELL");
                                                            void sellPosition(position);
                                                        }}
                                                        disabled={!canSell}
                                                        title={
                                                            canSell
                                                                ? "Sell selected lots from this exact BUY position"
                                                                : `SELL unavailable: Status ${position.Status}, Side ${side}, Remaining lots ${availableLots}`
                                                        }
                                                    >
                                                        <TrendingDown size={14} /> SELL
                                                    </button>

                                                    <button
                                                        type="button"
                                                        className="paper-exit-button"
                                                        onClick={() => void exit(position)}
                                                        disabled={!canSell}
                                                        title="Close all remaining lots"
                                                    >
                                                        <X size={14} /> EXIT ALL
                                                    </button>
                                                </div>

                                                {sellQuoteLoading[id] && (
                                                    <small>Checking Kite bid...</small>
                                                )}

                                                {preview && preview.lots === selectedSellLots && (
                                                    <small
                                                        className={
                                                            Number(preview.estimated_pnl || 0) >= 0
                                                                ? "positive"
                                                                : "negative"
                                                        }
                                                    >
                                                        Est. {money(preview.estimated_pnl)}
                                                    </small>
                                                )}
                                            </td>
                                        </tr>
                                    );
                                })}
                            </tbody>
                        </table>
                    </div>
                )}

                <p className="paper-note">
                    SELL reduces only the selected BUY trade and exact contract.
                    Partial SELL leaves the unsold lots OPEN. SELL uses Kite best Bid;
                    EXIT ALL closes every remaining lot. Open P&L uses executable exit-side depth.
                </p>
            </div>

            <div className="paper-section">
                <div className="paper-section-title">
                    <div>
                        <span className="paper-eyebrow">TODAY'S ACTIVITY</span>
                        <h3>Trade History</h3>
                    </div>
                    <span className="paper-count">
                        {trades.length} TRADES
                    </span>
                </div>

                {trades.length === 0 ? (
                    <div className="paper-empty">
                        <Clock3 size={22} />
                        <b>No paper trades recorded today</b>
                        <span>Your completed and active trades will appear here.</span>
                    </div>
                ) : (
                    <div className="paper-table-wrap">
                        <table className="paper-table paper-history-table">
                            <thead>
                                <tr>
                                    <th>Entry Time</th>
                                    <th>Side</th>
                                    <th>Contract</th>
                                    <th>Remaining</th>
                                    <th>Entry</th>
                                    <th>Avg Exit</th>
                                    <th>Realized P&L</th>
                                    <th>Status</th>
                                </tr>
                            </thead>

                            <tbody>
                                {trades.map((trade) => {
                                    const side = normalizeTradeValue(
                                        trade["Position Side"] || "BUY"
                                    );

                                    const pnl = Number(
                                        trade["Realized P&L"] ??
                                        trade["Gross P&L"] ??
                                        0
                                    );

                                    const remLots = remainingLots(trade);

                                    const isClosed =
                                        normalizeTradeValue(trade.Status) === "CLOSED" ||
                                        remLots === 0;

                                    const exitedQty = Math.max(
                                        0,
                                        Number(trade.Quantity || 0) -
                                        remainingQuantity(trade)
                                    );

                                    const exitValue = Number(
                                        trade["Exit Value"] || 0
                                    );

                                    const averageExit =
                                        exitedQty > 0
                                            ? exitValue / exitedQty
                                            : null;

                                    return (
                                        <tr key={trade["Trade ID"]}>
                                            <td>{trade["Entry Time"]}</td>

                                            <td>
                                                <span className={`paper-side-badge ${side.toLowerCase()}`}>
                                                    {side}
                                                </span>
                                            </td>

                                            <td>
                                                <b>{trade["Trading Symbol"]}</b>
                                                <small>{trade["Option Type"]}</small>
                                            </td>

                                            <td>
                                                {isClosed ? "0" : `${number(remLots)} lots`}
                                            </td>

                                            <td>{money(entryPrice(trade))}</td>

                                            <td>
                                                {averageExit == null
                                                    ? "—"
                                                    : money(averageExit)}
                                            </td>

                                            <td className={pnl >= 0 ? "positive" : "negative"}>
                                                {money(pnl)}
                                            </td>

                                            <td>
                                                <span
                                                    className={`paper-status ${isClosed ? "is-closed" : "is-open"}`}
                                                >
                                                    {isClosed ? "CLOSED" : "OPEN"}
                                                </span>
                                            </td>
                                        </tr>
                                    );
                                })}
                            </tbody>
                        </table>
                    </div>
                )}
            </div>

            {loadingStatus && !status && (
                <div className="paper-empty">
                    Loading paper trading data...
                </div>
            )}
        </section>
    );
}
