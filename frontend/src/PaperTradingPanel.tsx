
import { useCallback, useEffect, useMemo, useState } from "react";
import { Activity, RefreshCw, TrendingUp, X } from "lucide-react";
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

type ContractSide = {
    trading_symbol: string;
    lot_size: number;
};

type Contract = {
    strike: number;
    CE?: ContractSide;
    PE?: ContractSide;
};

type Position = {
    "Trade ID": string;
    "Date": string;
    "Entry Time": string;
    "Trading Symbol": string;
    "Exchange": string;
    "Strike": number;
    "Option Type": string;
    "Lots": number;
    "Quantity": number;
    "Buy Price": number;
    "Status": string;
    ltp?: number | null;
    unrealized_pnl?: number | null;
    "Gross P&L"?: number;
    "Exit Time"?: string;
    "Sell Price"?: number;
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

export default function PaperTradingPanel({
    token,
    selectedMarket,
    onMarketChange,
}: Props) {
    const [expiry, setExpiry] = useState("");
    const [expiries, setExpiries] = useState<string[]>([]);
    const [contracts, setContracts] = useState<Contract[]>([]);
    const [strike, setStrike] = useState("");
    const [optionType, setOptionType] = useState<"CE" | "PE">("CE");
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
                throw new Error(
                    data.detail || "Unable to load Kite option contracts."
                );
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
                err instanceof Error
                    ? err.message
                    : "Contract loading failed."
            );
        } finally {
            setLoadingContracts(false);
        }
    }, [headers, selectedMarket]);

    const loadStatus = useCallback(async (showLoader = false) => {
        if (showLoader) {
            setLoadingStatus(true);
        }

        try {
            const response = await fetch(
                apiUrl("/api/paper-trading/status"),
                { headers }
            );

            const data = await response.json();

            if (!response.ok) {
                throw new Error(
                    data.detail || "Unable to load paper trading status."
                );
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
            if (showLoader) {
                setLoadingStatus(false);
            }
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

    const buy = async () => {
        if (!selectedContract) {
            setError("Please select a valid Kite CE/PE contract.");
            return;
        }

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
                        exchange: ["SENSEX", "BANKEX"].includes(selectedMarket)
                            ? "BFO"
                            : "NFO",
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
                `Paper BUY recorded: ${selectedContract.trading_symbol} at ${money(
                    data.trade?.["Buy Price"]
                )}`
            );

            await loadStatus(false);
        } catch (err) {
            setError(
                err instanceof Error ? err.message : "Paper BUY failed."
            );
        } finally {
            setSubmitting(false);
        }
    };

    const exit = async (tradeId: string) => {
        if (!window.confirm("આ paper position EXIT કરવી છે?")) {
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
                        trade_id: tradeId,
                        reason: "MANUAL EXIT",
                    }),
                }
            );

            const data = await response.json();

            if (!response.ok) {
                throw new Error(data.detail || "Paper EXIT failed.");
            }

            setNotice(`Paper EXIT completed. P&L: ${money(data.pnl)}`);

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
                <div>
                    <h2>
                        <Activity size={19} />
                        Paper Trading
                    </h2>

                    <p>
                        Live Kite quotes · Google Sheets records · No real orders
                    </p>
                </div>

                <button
                    className="paper-refresh"
                    onClick={() => {
                        void loadContracts(expiry);
                        void loadStatus(true);
                    }}
                    disabled={loadingContracts || loadingStatus}
                    title="Refresh"
                >
                    <RefreshCw size={16} />
                </button>
            </div>

            <div className="paper-pnl-grid">
                <div className="paper-stat">
                    <span>Today's Closed P&L</span>

                    <strong
                        className={
                            (status?.today_closed_pnl || 0) >= 0
                                ? "positive"
                                : "negative"
                        }
                    >
                        {money(status?.today_closed_pnl)}
                    </strong>
                </div>

                <div className="paper-stat">
                    <span>Open P&L</span>

                    <strong
                        className={
                            (status?.today_open_pnl || 0) >= 0
                                ? "positive"
                                : "negative"
                        }
                    >
                        {money(status?.today_open_pnl)}
                    </strong>
                </div>

                <div className="paper-stat total">
                    <span>Today's Total P&L</span>

                    <strong
                        className={
                            (status?.today_total_pnl || 0) >= 0
                                ? "positive"
                                : "negative"
                        }
                    >
                        {money(status?.today_total_pnl)}
                    </strong>
                </div>
            </div>

            <div className="paper-order-panel">
                <div className="paper-section-title">
                    <h3>New Paper Trade</h3>
                    <span>Fill price: Kite Best Ask</span>
                </div>

                <div className="paper-form-grid">
                    <label>
                        Index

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
                        Expiry

                        <select
                            value={expiry}
                            onChange={(e) => {
                                setExpiry(e.target.value);
                                void loadContracts(e.target.value);
                            }}
                            disabled={
                                loadingContracts || expiries.length === 0
                            }
                        >
                            {expiries.map((item) => (
                                <option key={item} value={item}>
                                    {item}
                                </option>
                            ))}
                        </select>
                    </label>

                    <label>
                        Strike

                        <select
                            value={strike}
                            onChange={(e) => setStrike(e.target.value)}
                            disabled={
                                loadingContracts || contracts.length === 0
                            }
                        >
                            {contracts.map((item) => (
                                <option
                                    key={item.strike}
                                    value={item.strike}
                                >
                                    {number(item.strike)}
                                </option>
                            ))}
                        </select>
                    </label>

                    <label>
                        Option Type

                        <select
                            value={optionType}
                            onChange={(e) =>
                                setOptionType(e.target.value as "CE" | "PE")
                            }
                        >
                            <option value="CE">CALL (CE)</option>
                            <option value="PE">PUT (PE)</option>
                        </select>
                    </label>

                    <label>
                        Lots

                        <input
                            type="number"
                            min={1}
                            max={1000}
                            value={lots}
                            onChange={(e) =>
                                setLots(
                                    Math.max(1, Number(e.target.value) || 1)
                                )
                            }
                        />
                    </label>

                    <label>
                        Stop Loss (optional)

                        <input
                            type="number"
                            min={0}
                            step="0.05"
                            value={stopLoss}
                            onChange={(e) => setStopLoss(e.target.value)}
                            placeholder="Price"
                        />
                    </label>

                    <label>
                        Target (optional)

                        <input
                            type="number"
                            min={0}
                            step="0.05"
                            value={target}
                            onChange={(e) => setTarget(e.target.value)}
                            placeholder="Price"
                        />
                    </label>
                </div>

                <div className="paper-contract-info">
                    <span>
                        Contract: <b>{selectedContract?.trading_symbol || "—"}</b>
                    </span>

                    <span>
                        Lot Size: <b>{number(selectedContract?.lot_size)}</b>
                    </span>

                    <span>
                        Quantity:{" "}
                        <b>
                            {selectedContract
                                ? number(selectedContract.lot_size * lots)
                                : "—"}
                        </b>
                    </span>
                </div>

                <button
                    className="paper-buy-button"
                    onClick={() => void buy()}
                    disabled={
                        submitting ||
                        loadingContracts ||
                        !selectedContract
                    }
                >
                    <TrendingUp size={17} />

                    {submitting ? "Please wait..." : "BUY PAPER"}
                </button>

                <div className="paper-disclaimer">
                    Paper trade only. No real Zerodha order will be placed.
                </div>
            </div>

            {error && (
                <div className="paper-message error">
                    {error}
                </div>
            )}

            {notice && (
                <div className="paper-message success">
                    {notice}
                </div>
            )}

            <div className="paper-section">
                <div className="paper-section-title">
                    <h3>Open Positions</h3>
                    <span>{openPositions.length} open</span>
                </div>

                {openPositions.length === 0 ? (
                    <div className="paper-empty">
                        No open paper positions today.
                    </div>
                ) : (
                    <div className="paper-table-wrap">
                        <table className="paper-table">
                            <thead>
                                <tr>
                                    <th>Contract</th>
                                    <th>Qty</th>
                                    <th>Buy Price</th>
                                    <th>Live LTP</th>
                                    <th>Unrealized P&L</th>
                                    <th>Action</th>
                                </tr>
                            </thead>

                            <tbody>
                                {openPositions.map((position) => (
                                    <tr key={position["Trade ID"]}>
                                        <td>
                                            <b>{position["Trading Symbol"]}</b>

                                            <small>
                                                {position["Option Type"]} ·{" "}
                                                {position["Entry Time"]}
                                            </small>
                                        </td>

                                        <td>{number(position.Quantity)}</td>

                                        <td>{money(position["Buy Price"])}</td>

                                        <td>{money(position.ltp)}</td>

                                        <td
                                            className={
                                                (position.unrealized_pnl || 0) >= 0
                                                    ? "positive"
                                                    : "negative"
                                            }
                                        >
                                            {money(position.unrealized_pnl)}
                                        </td>

                                        <td>
                                            <button
                                                className="paper-exit-button"
                                                onClick={() =>
                                                    void exit(position["Trade ID"])
                                                }
                                                disabled={submitting}
                                            >
                                                <X size={14} />
                                                EXIT
                                            </button>
                                        </td>
                                    </tr>
                                ))}
                            </tbody>
                        </table>
                    </div>
                )}

                <p className="paper-note">
                    Open P&L is indicative and calculated using Kite LTP.
                    Actual paper EXIT uses Best Bid.
                </p>
            </div>

            <div className="paper-section">
                <div className="paper-section-title">
                    <h3>Today's Trade History</h3>
                    <span>{trades.length} trades</span>
                </div>

                {trades.length === 0 ? (
                    <div className="paper-empty">
                        No paper trades recorded today.
                    </div>
                ) : (
                    <div className="paper-table-wrap">
                        <table className="paper-table">
                            <thead>
                                <tr>
                                    <th>Time</th>
                                    <th>Contract</th>
                                    <th>Qty</th>
                                    <th>Buy</th>
                                    <th>Sell</th>
                                    <th>P&L</th>
                                    <th>Status</th>
                                </tr>
                            </thead>

                            <tbody>
                                {trades.map((trade) => {
                                    const pnl = Number(
                                        trade["Gross P&L"] || 0
                                    );

                                    return (
                                        <tr key={trade["Trade ID"]}>
                                            <td>{trade["Entry Time"]}</td>

                                            <td>
                                                <b>{trade["Trading Symbol"]}</b>
                                            </td>

                                            <td>{number(trade.Quantity)}</td>

                                            <td>
                                                {money(Number(trade["Buy Price"]))}
                                            </td>

                                            <td>
                                                {trade["Sell Price"]
                                                    ? money(Number(trade["Sell Price"]))
                                                    : "—"}
                                            </td>

                                            <td
                                                className={
                                                    pnl >= 0
                                                        ? "positive"
                                                        : "negative"
                                                }
                                            >
                                                {trade.Status === "CLOSED"
                                                    ? money(pnl)
                                                    : "—"}
                                            </td>

                                            <td>
                                                <span
                                                    className={`paper-status ${trade.Status === "OPEN"
                                                            ? "is-open"
                                                            : "is-closed"
                                                        }`}
                                                >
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
                <div className="paper-empty">
                    Loading paper trading data...
                </div>
            )}
        </section>
    );
}
