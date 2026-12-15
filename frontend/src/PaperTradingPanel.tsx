
import { useCallback, useEffect, useMemo, useState } from "react";
import {
    Activity,
    RefreshCw,
    TrendingUp,
    TrendingDown,
    X,
    Wallet,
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

type Side = "BUY" | "SELL";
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

type Position = {
    "Trade ID": string;
    "Date": string;
    "Entry Time": string;
    "Exit Time"?: string;
    "Trading Symbol": string;
    "Exchange": string;
    "Strike": number;
    "Option Type": string;
    "Lots": number;
    "Quantity": number;
    "Buy Price"?: number | string;
    "Sell Price"?: number | string;
    "Gross P&L"?: number | string;
    "Status": string;
    "Position Side"?: Side;
    entry_price?: number;
    ltp?: number | null;
    unrealized_pnl?: number | null;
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
    value == null
        ? "—"
        : new Intl.NumberFormat("en-IN", {
            style: "currency",
            currency: "INR",
            maximumFractionDigits: 2,
        }).format(value);

const number = (value: number | null | undefined) =>
    value == null ? "—" : value.toLocaleString("en-IN");

const entryPrice = (trade: Position) => {
    if (trade.entry_price != null) return Number(trade.entry_price);

    return trade["Position Side"] === "SELL"
        ? Number(trade["Sell Price"] || 0)
        : Number(trade["Buy Price"] || 0);
};

const exitPrice = (trade: Position) => {
    if (trade.Status !== "CLOSED") return null;

    return trade["Position Side"] === "SELL"
        ? Number(trade["Buy Price"] || 0)
        : Number(trade["Sell Price"] || 0);
};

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
    const [positionSide, setPositionSide] = useState<Side>("BUY");
    const [lots, setLots] = useState(1);
    const [stopLoss, setStopLoss] = useState("");
    const [target, setTarget] = useState("");
    const [status, setStatus] = useState<StatusData | null>(null);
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

    // Maximum Lots = selected Kite contract's Lot Size.
    // Example: Lot Size 65 => maximum 65 Lots.
    const maxLots = selectedContract
        ? Math.max(1, Number(selectedContract.lot_size) || 1)
        : 1;

    // If selected contract changes, keep Lots within its new limit.
    useEffect(() => {
        setLots((current) => Math.min(Math.max(1, current), maxLots));
    }, [maxLots]);

    const loadContracts = useCallback(async (requestedExpiry = "") => {
        setLoadingContracts(true);
        setError("");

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
            const nextExpiry: string =
                data.selected_expiry || requestedExpiry || "";

            setExpiries(nextExpiries);
            setExpiry(nextExpiry);

            const nextContracts: Contract[] = data.contracts || [];
            setContracts(nextContracts);

            setStrike((current) => {
                if (
                    nextContracts.some(
                        (contract) => String(contract.strike) === current
                    )
                ) {
                    return current;
                }

                const atm = data.atm_strike;

                const nearest = nextContracts.reduce<Contract | null>(
                    (best, item) => {
                        if (!best) return item;
                        if (atm == null) return item;

                        return Math.abs(item.strike - atm) <
                            Math.abs(best.strike - atm)
                            ? item
                            : best;
                    },
                    null
                );

                return nearest ? String(nearest.strike) : "";
            });
        } catch (err) {
            setContracts([]);
            setExpiries([]);
            setError(
                err instanceof Error ? err.message : "Contract loading failed."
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
                    err instanceof Error ? err.message : "Status loading failed."
                );
            }
        } finally {
            if (showLoader) setLoadingStatus(false);
        }
    }, [headers]);

    useEffect(() => {
        void loadContracts();
    }, [loadContracts]);

    useEffect(() => {
        void loadStatus(true);

        const timer = window.setInterval(
            () => void loadStatus(false),
            5000
        );

        return () => window.clearInterval(timer);
    }, [loadStatus]);

    const handleLotsChange = (value: string) => {
        if (value === "") {
            setLots(1);
            return;
        }

        const parsed = Number(value);

        if (!Number.isFinite(parsed)) return;

        const wholeLots = Math.floor(parsed);

        if (wholeLots < 1) {
            setLots(1);
            return;
        }

        setLots(Math.min(wholeLots, maxLots));
    };

    const submitTrade = async () => {
        if (!selectedContract) {
            setError("Please select a valid Kite CE/PE contract.");
            return;
        }

        if (!Number.isInteger(lots) || lots < 1) {
            setError("Lots must be at least 1.");
            return;
        }

        if (lots > maxLots) {
            setError(`Maximum allowed lots for this contract is ${maxLots}.`);
            return;
        }

        setSubmitting(true);
        setError("");
        setNotice("");

        try {
            const endpoint =
                positionSide === "BUY"
                    ? "/api/paper-trading/buy"
                    : "/api/paper-trading/sell";

            const response = await fetch(apiUrl(endpoint), {
                method: "POST",
                headers,
                body: JSON.stringify({
                    exchange: ["SENSEX", "BANKEX"].includes(selectedMarket)
                        ? "BFO"
                        : "NFO",
                    trading_symbol: selectedContract.trading_symbol,
                    index: selectedMarket,
                    lots,
                    stop_loss: stopLoss ? Number(stopLoss) : null,
                    target: target ? Number(target) : null,
                }),
            });

            const data = await response.json();

            if (!response.ok) {
                throw new Error(
                    data.detail || `Paper ${positionSide} failed.`
                );
            }

            setNotice(
                `Paper ${positionSide} recorded: ${selectedContract.trading_symbol} at ${money(data.entry_price)} · ${data.fill_source}`
            );

            await loadStatus(false);
        } catch (err) {
            setError(
                err instanceof Error
                    ? err.message
                    : `Paper ${positionSide} failed.`
            );
        } finally {
            setSubmitting(false);
        }
    };

    const exit = async (trade: Position) => {
        const side = trade["Position Side"] || "BUY";

        if (!window.confirm(`આ Paper ${side} position EXIT કરવી છે?`)) {
            return;
        }

        setSubmitting(true);
        setError("");
        setNotice("");

        try {
            const response = await fetch(
                apiUrl("/api/paper-trading/exit"),
                {
                    method: "POST",
                    headers,
                    body: JSON.stringify({
                        trade_id: trade["Trade ID"],
                        reason: "MANUAL EXIT",
                    }),
                }
            );

            const data = await response.json();

            if (!response.ok) {
                throw new Error(data.detail || "Paper EXIT failed.");
            }

            setNotice(
                `Paper ${side} EXIT completed · P&L: ${money(data.pnl)}`
            );

            await loadStatus(false);
        } catch (err) {
            setError(
                err instanceof Error ? err.message : "Paper EXIT failed."
            );
        } finally {
            setSubmitting(false);
        }
    };

    const openPositions = status?.open_positions || [];
    const trades = status?.trades || [];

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

            <div className="paper-pnl-grid">
                <div className="paper-stat">
                    <div className="paper-stat-top">
                        <span>Today's Closed P&L</span>
                        <span className="paper-stat-icon">
                            <Wallet size={15} />
                        </span>
                    </div>
                    <strong className={(status?.today_closed_pnl || 0) >= 0 ? "positive" : "negative"}>
                        {money(status?.today_closed_pnl)}
                    </strong>
                    <small>Realized profit / loss</small>
                </div>

                <div className="paper-stat">
                    <div className="paper-stat-top">
                        <span>Open P&L</span>
                        <span className="paper-stat-icon">
                            <Activity size={15} />
                        </span>
                    </div>
                    <strong className={(status?.today_open_pnl || 0) >= 0 ? "positive" : "negative"}>
                        {money(status?.today_open_pnl)}
                    </strong>
                    <small>Live indicative P&L</small>
                </div>

                <div className="paper-stat total">
                    <div className="paper-stat-top">
                        <span>Today's Total P&L</span>
                        <span className="paper-stat-icon">
                            <TrendingUp size={15} />
                        </span>
                    </div>
                    <strong className={(status?.today_total_pnl || 0) >= 0 ? "positive" : "negative"}>
                        {money(status?.today_total_pnl)}
                    </strong>
                    <small>Closed + Open P&L</small>
                </div>
            </div>

            <div className="paper-order-panel">
                <div className="paper-order-heading">
                    <div>
                        <span className="paper-eyebrow">TRADE EXECUTION</span>
                        <h3>New Paper Trade</h3>
                        <p>Select your contract and configure the paper order.</p>
                    </div>
                    <span className="paper-order-tag">
                        <span className="paper-live-dot" />
                        LIVE MARKET
                    </span>
                </div>

                <div className="paper-side-selector">
                    <button
                        type="button"
                        className={`paper-side-button buy ${positionSide === "BUY" ? "active" : ""}`}
                        onClick={() => setPositionSide("BUY")}
                        disabled={submitting}
                    >
                        <TrendingUp size={18} />
                        <span>
                            <b>BUY</b>
                            <small>Open Long Position · Best Ask</small>
                        </span>
                    </button>

                    <button
                        type="button"
                        className={`paper-side-button sell ${positionSide === "SELL" ? "active" : ""}`}
                        onClick={() => setPositionSide("SELL")}
                        disabled={submitting}
                    >
                        <TrendingDown size={18} />
                        <span>
                            <b>SELL</b>
                            <small>Open Short Position · Best Bid</small>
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

                <div className="paper-form-heading paper-risk-heading">
                    <Activity size={15} />
                    <span>Quantity & Risk Management</span>
                </div>

                <div className="paper-form-grid paper-risk-grid">
                    <label>
                        <span>Lots <em>Max {maxLots}</em></span>
                        <input
                            type="number"
                            min={1}
                            max={maxLots}
                            step={1}
                            value={lots}
                            onChange={(e) => handleLotsChange(e.target.value)}
                            disabled={!selectedContract || submitting}
                        />
                        <small>
                            Maximum {maxLots} lots for this contract.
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
                        <span>Total Quantity</span>
                        <b>
                            {selectedContract
                                ? number(selectedContract.lot_size * lots)
                                : "—"}
                        </b>
                    </div>
                    <div>
                        <span>Maximum Lots</span>
                        <b>{selectedContract ? number(maxLots) : "—"}</b>
                    </div>
                    <div>
                        <span>Order Side</span>
                        <b className={positionSide === "BUY" ? "positive" : "negative"}>
                            {positionSide}
                        </b>
                    </div>
                </div>

                <button
                    className={`paper-submit-button ${positionSide === "BUY" ? "buy" : "sell"}`}
                    onClick={() => void submitTrade()}
                    disabled={
                        submitting ||
                        loadingContracts ||
                        !selectedContract ||
                        lots < 1 ||
                        lots > maxLots
                    }
                >
                    {positionSide === "BUY" ? (
                        <TrendingUp size={18} />
                    ) : (
                        <TrendingDown size={18} />
                    )}
                    {submitting
                        ? "PROCESSING..."
                        : `CONFIRM PAPER ${positionSide}`}
                </button>

                <p className="paper-disclaimer">
                    Paper trading only. {positionSide === "BUY"
                        ? "Entry is calculated using Kite best Ask."
                        : "Entry is calculated using Kite best Bid."}
                    {" "}No real Zerodha order will be placed.
                </p>
            </div>

            {error && <div className="paper-message error">{error}</div>}
            {notice && <div className="paper-message success">{notice}</div>}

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
                                    <th>Side / Contract</th>
                                    <th>Qty</th>
                                    <th>Entry Price</th>
                                    <th>Live LTP</th>
                                    <th>Unrealized P&L</th>
                                    <th>Action</th>
                                </tr>
                            </thead>
                            <tbody>
                                {openPositions.map((position) => {
                                    const side = position["Position Side"] || "BUY";

                                    return (
                                        <tr key={position["Trade ID"]}>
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
                                            <td>{number(position.Quantity)}</td>
                                            <td>{money(entryPrice(position))}</td>
                                            <td>{money(position.ltp)}</td>
                                            <td className={(position.unrealized_pnl || 0) >= 0 ? "positive" : "negative"}>
                                                {money(position.unrealized_pnl)}
                                            </td>
                                            <td>
                                                <button
                                                    className="paper-exit-button"
                                                    onClick={() => void exit(position)}
                                                    disabled={submitting}
                                                >
                                                    <X size={14} />
                                                    EXIT
                                                </button>
                                            </td>
                                        </tr>
                                    );
                                })}
                            </tbody>
                        </table>
                    </div>
                )}

                <p className="paper-note">
                    Open P&L is indicative and calculated using Kite LTP.
                    BUY exits use Best Bid; SELL exits use Best Ask.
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
                                    <th>Qty</th>
                                    <th>Entry</th>
                                    <th>Exit</th>
                                    <th>P&L</th>
                                    <th>Status</th>
                                </tr>
                            </thead>
                            <tbody>
                                {trades.map((trade) => {
                                    const side = trade["Position Side"] || "BUY";
                                    const pnl = Number(trade["Gross P&L"] || 0);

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
                                            <td>{number(trade.Quantity)}</td>
                                            <td>{money(entryPrice(trade))}</td>
                                            <td>
                                                {trade.Status === "CLOSED"
                                                    ? money(exitPrice(trade))
                                                    : "—"}
                                            </td>
                                            <td className={pnl >= 0 ? "positive" : "negative"}>
                                                {trade.Status === "CLOSED" ? money(pnl) : "—"}
                                            </td>
                                            <td>
                                                <span className={`paper-status ${trade.Status === "OPEN" ? "is-open" : "is-closed"}`}>
                                                    {trade.Status}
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
                <div className="paper-empty">Loading paper trading data...</div>
            )}
        </section>
    );
}
