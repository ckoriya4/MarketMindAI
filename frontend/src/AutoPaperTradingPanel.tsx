
import { useCallback, useEffect, useMemo, useState } from "react";
import {
    Activity,
    Bot,
    CheckCircle2,
    CircleOff,
    Clock3,
    RefreshCw,
    ShieldCheck,
    TrendingDown,
    TrendingUp,
    Wallet,
} from "lucide-react";
import { apiUrl } from "./config/api";
import "./AutoPaperTradingPanel.css";

interface AutoPaperTradingPanelProps {
    token: string;
    selectedMarket: string;
    onMarketChange: (market: string) => void;
}

interface AutoTrade {
    "Trade ID"?: string;
    "User ID"?: string;
    "ORB Event ID"?: string;
    "Trading Symbol"?: string;
    "Option Symbol"?: string;
    "Action"?: string;
    "Signal"?: string;
    "Entry Price"?: number | string;
    "Buy Price"?: number | string;
    "Exit Price"?: number | string;
    "Sell Price"?: number | string;
    "Quantity"?: number | string;
    "Lot Size"?: number | string;
    "Lots"?: number | string;
    "Realized P&L"?: number | string;
    "P&L"?: number | string;
    "Status"?: string;
    "Entry Time"?: string;
    "Exit Time"?: string;
    "Exit Reason"?: string;
    "Current Bid"?: number | string;
    "Target"?: number | string;
    "Stop Loss"?: number | string;
    trading_symbol?: string;
    option_symbol?: string;
    action?: string;
    signal?: string;
    entry_price?: number | string;
    buy_price?: number | string;
    exit_price?: number | string;
    sell_price?: number | string;
    quantity?: number | string;
    lot_size?: number | string;
    lots?: number | string;
    realized_pnl?: number | string;
    pnl?: number | string;
    status?: string;
    entry_time?: string;
    exit_time?: string;
    exit_reason?: string;
    current_bid?: number | string;
    target?: number | string;
    stop_loss?: number | string;
    [key: string]: unknown;
}

interface AutoStatus {
    auto_enabled?: boolean;
    enabled?: boolean;
    open_positions?: AutoTrade[];
    trades?: AutoTrade[];
    today_closed_pnl?: number;
    today_open_pnl?: number;
    today_total_pnl?: number;
    message?: string;
}

const money = (value: unknown) => {
    const number = Number(value ?? 0);
    return Number.isFinite(number)
        ? number.toLocaleString("en-IN", {
            minimumFractionDigits: 2,
            maximumFractionDigits: 2,
        })
        : "0.00";
};

const numberValue = (value: unknown) => {
    const number = Number(value ?? 0);
    return Number.isFinite(number) ? number : 0;
};

const getValue = (
    trade: AutoTrade,
    ...keys: string[]
): unknown => {
    for (const key of keys) {
        const value = trade[key];
        if (value !== undefined && value !== null && value !== "") {
            return value;
        }
    }
    return "";
};

const formatTime = (value: unknown) => {
    if (!value) return "—";
    const date = new Date(String(value));
    if (Number.isNaN(date.getTime())) return String(value);
    return date.toLocaleString("en-IN", {
        day: "2-digit",
        month: "short",
        hour: "2-digit",
        minute: "2-digit",
        hour12: true,
    });
};

export default function AutoPaperTradingPanel({
    token,
}: AutoPaperTradingPanelProps) {
    const [status, setStatus] = useState<AutoStatus>({});
    const [enabled, setEnabled] = useState(false);
    const [loading, setLoading] = useState(true);
    const [saving, setSaving] = useState(false);
    const [refreshing, setRefreshing] = useState(false);
    const [error, setError] = useState("");

    const authHeaders = useMemo(
        () => ({
            Authorization: `Bearer ${token}`,
            "Content-Type": "application/json",
        }),
        [token]
    );

    const loadData = useCallback(async (showLoader = false) => {
        if (!token) {
            setLoading(false);
            return;
        }

        if (showLoader) setRefreshing(true);

        try {
            const [settingsResponse, statusResponse] = await Promise.all([
                fetch(apiUrl("/api/auto-paper-trading/settings"), {
                    method: "GET",
                    headers: authHeaders,
                }),
                fetch(apiUrl("/api/auto-paper-trading/status"), {
                    method: "GET",
                    headers: authHeaders,
                }),
            ]);

            if (!settingsResponse.ok) {
                throw new Error("Unable to load Auto Trading settings.");
            }

            if (!statusResponse.ok) {
                throw new Error("Unable to load Auto Trading status.");
            }

            const settingsData = await settingsResponse.json();
            const statusData: AutoStatus = await statusResponse.json();

            const settingEnabled =
                typeof settingsData.enabled === "boolean"
                    ? settingsData.enabled
                    : typeof settingsData.auto_enabled === "boolean"
                        ? settingsData.auto_enabled
                        : false;

            setEnabled(settingEnabled);
            setStatus({
                ...statusData,
                auto_enabled: settingEnabled,
            });
            setError("");
        } catch (err) {
            setError(
                err instanceof Error
                    ? err.message
                    : "Unable to load Auto Trading data."
            );
        } finally {
            setLoading(false);
            setRefreshing(false);
        }
    }, [token, authHeaders]);

    useEffect(() => {
        loadData();

        const interval = window.setInterval(() => {
            loadData();
        }, 3000);

        return () => window.clearInterval(interval);
    }, [loadData]);

    const toggleAutoTrading = async () => {
        if (saving) return;

        const nextValue = !enabled;
        setSaving(true);
        setError("");

        try {
            const response = await fetch(
                apiUrl("/api/auto-paper-trading/settings"),
                {
                    method: "POST",
                    headers: authHeaders,
                    body: JSON.stringify({ enabled: nextValue }),
                }
            );

            const data = await response.json().catch(() => ({}));

            if (!response.ok) {
                throw new Error(
                    data.detail ||
                    data.message ||
                    "Unable to update Auto Trading settings."
                );
            }

            const savedValue =
                typeof data.enabled === "boolean"
                    ? data.enabled
                    : typeof data.auto_enabled === "boolean"
                        ? data.auto_enabled
                        : nextValue;

            setEnabled(savedValue);
            setStatus((previous) => ({
                ...previous,
                auto_enabled: savedValue,
            }));

            await loadData();
        } catch (err) {
            setError(
                err instanceof Error
                    ? err.message
                    : "Unable to update Auto Trading settings."
            );
        } finally {
            setSaving(false);
        }
    };

    const trades = status.trades || [];

    const openTrades = trades.filter((trade) => {
        const tradeStatus = String(
            getValue(trade, "Status", "status")
        ).toUpperCase();

        return (
            tradeStatus === "OPEN" ||
            tradeStatus === "ACTIVE" ||
            tradeStatus === "PENDING"
        );
    });

    const closedTrades = trades.filter((trade) => {
        const tradeStatus = String(
            getValue(trade, "Status", "status")
        ).toUpperCase();

        return (
            tradeStatus === "CLOSED" ||
            tradeStatus === "COMPLETE" ||
            tradeStatus === "COMPLETED"
        );
    });

    const closedPnl = numberValue(status.today_closed_pnl);
    const openPnl = numberValue(status.today_open_pnl);
    const totalPnl = numberValue(status.today_total_pnl);

    if (loading) {
        return (
            <div className="auto-paper-panel">
                <div className="auto-paper-loading">
                    <RefreshCw className="auto-spin" size={22} />
                    <span>Loading Auto Paper Trading...</span>
                </div>
            </div>
        );
    }

    return (
        <div className="auto-paper-panel">
            <div className="auto-paper-header">
                <div className="auto-paper-heading">
                    <div className="auto-paper-heading-icon">
                        <Bot size={23} />
                    </div>
                    <div>
                        <h2>Auto Paper Trading</h2>
                        <p>Automatic NIFTY ORB Strategy · Paper Trades Only</p>
                    </div>
                </div>

                <button
                    type="button"
                    className="auto-paper-refresh"
                    onClick={() => loadData(true)}
                    disabled={refreshing}
                    title="Refresh"
                >
                    <RefreshCw
                        size={17}
                        className={refreshing ? "auto-spin" : ""}
                    />
                </button>
            </div>

            <section className="auto-paper-control">
                <div className="auto-paper-control-info">
                    <div className="auto-paper-control-icon">
                        {enabled ? (
                            <CheckCircle2 size={22} />
                        ) : (
                            <CircleOff size={22} />
                        )}
                    </div>

                    <div>
                        <h3>Enable Auto Trade</h3>
                        <p>
                            {enabled
                                ? "New ORB entries are enabled for your account."
                                : "Auto Trading is disabled. No new entries will be placed."}
                        </p>
                    </div>
                </div>

                <button
                    type="button"
                    className={`auto-paper-toggle ${enabled ? "is-enabled" : ""}`}
                    onClick={toggleAutoTrading}
                    disabled={saving}
                    aria-label="Enable or disable Auto Trade"
                    aria-pressed={enabled}
                >
                    <span className="auto-paper-toggle-knob" />
                    <span className="auto-paper-toggle-text">
                        {saving ? "Saving..." : enabled ? "ON" : "OFF"}
                    </span>
                </button>
            </section>

            <div className="auto-paper-notice">
                <ShieldCheck size={17} />
                <span>
                    Automatic entries: 1 Kite lot per trade · Entry at Best Ask ·
                    Exit at Best Bid · Target +5 points · Stop Loss -10 points.
                    No actual Zerodha orders are placed.
                </span>
            </div>

            {error && (
                <div className="auto-paper-error">
                    {error}
                </div>
            )}

            <section className="auto-paper-stats">
                <div className="auto-paper-stat">
                    <div className="auto-paper-stat-label">
                        <Wallet size={16} />
                        <span>Today's Realized P&L</span>
                    </div>
                    <strong className={closedPnl >= 0 ? "profit" : "loss"}>
                        {closedPnl >= 0 ? "+" : ""}
                        ₹{money(closedPnl)}
                    </strong>
                </div>

                <div className="auto-paper-stat">
                    <div className="auto-paper-stat-label">
                        <Activity size={16} />
                        <span>Open P&L</span>
                    </div>
                    <strong className={openPnl >= 0 ? "profit" : "loss"}>
                        {openPnl >= 0 ? "+" : ""}
                        ₹{money(openPnl)}
                    </strong>
                </div>

                <div className="auto-paper-stat">
                    <div className="auto-paper-stat-label">
                        <TrendingUp size={16} />
                        <span>Today's Total P&L</span>
                    </div>
                    <strong className={totalPnl >= 0 ? "profit" : "loss"}>
                        {totalPnl >= 0 ? "+" : ""}
                        ₹{money(totalPnl)}
                    </strong>
                </div>

                <div className="auto-paper-stat">
                    <div className="auto-paper-stat-label">
                        <Clock3 size={16} />
                        <span>Open Trades</span>
                    </div>
                    <strong>{openTrades.length}</strong>
                </div>
            </section>

            <section className="auto-paper-section">
                <div className="auto-paper-section-heading">
                    <div>
                        <h3>Open Auto Trades</h3>
                        <p>Each open trade is monitored independently.</p>
                    </div>
                    <span className="auto-paper-count">
                        {openTrades.length}
                    </span>
                </div>

                {openTrades.length === 0 ? (
                    <div className="auto-paper-empty">
                        No open Auto Trades at the moment.
                    </div>
                ) : (
                    <div className="auto-paper-table-wrap">
                        <table className="auto-paper-table">
                            <thead>
                                <tr>
                                    <th>Entry Time</th>
                                    <th>Option</th>
                                    <th>BUY Price</th>
                                    <th>Current Bid</th>
                                    <th>Target</th>
                                    <th>Stop Loss</th>
                                    <th>Status</th>
                                </tr>
                            </thead>
                            <tbody>
                                {openTrades.map((trade, index) => {
                                    const symbol = getValue(
                                        trade,
                                        "Trading Symbol",
                                        "Option Symbol",
                                        "trading_symbol",
                                        "option_symbol"
                                    );

                                    const entry = numberValue(
                                        getValue(
                                            trade,
                                            "Buy Price",
                                            "Entry Price",
                                            "buy_price",
                                            "entry_price"
                                        )
                                    );

                                    const bid = numberValue(
                                        getValue(
                                            trade,
                                            "Current Bid",
                                            "current_bid"
                                        )
                                    );

                                    const target = numberValue(
                                        getValue(
                                            trade,
                                            "Target",
                                            "target"
                                        )
                                    ) || entry + 5;

                                    const stop = numberValue(
                                        getValue(
                                            trade,
                                            "Stop Loss",
                                            "stop_loss"
                                        )
                                    ) || entry - 10;

                                    return (
                                        <tr key={String(
                                            getValue(trade, "Trade ID", "trade_id") ||
                                            getValue(trade, "ORB Event ID", "event_id") ||
                                            index
                                        )}>
                                            <td>
                                                {formatTime(
                                                    getValue(
                                                        trade,
                                                        "Entry Time",
                                                        "entry_time"
                                                    )
                                                )}
                                            </td>
                                            <td className="auto-paper-symbol">
                                                {String(symbol || "NIFTY")}
                                            </td>
                                            <td>₹{money(entry)}</td>
                                            <td>
                                                {bid > 0 ? `₹${money(bid)}` : "—"}
                                            </td>
                                            <td className="profit">
                                                ₹{money(target)}
                                            </td>
                                            <td className="loss">
                                                ₹{money(stop)}
                                            </td>
                                            <td>
                                                <span className="auto-paper-open-badge">
                                                    OPEN
                                                </span>
                                            </td>
                                        </tr>
                                    );
                                })}
                            </tbody>
                        </table>
                    </div>
                )}
            </section>

            <section className="auto-paper-section">
                <div className="auto-paper-section-heading">
                    <div>
                        <h3>Today's Trade History</h3>
                        <p>Each completed BUY → SELL cycle appears in one row.</p>
                    </div>
                    <span className="auto-paper-count">
                        {closedTrades.length}
                    </span>
                </div>

                {closedTrades.length === 0 ? (
                    <div className="auto-paper-empty">
                        No Auto Trade cycles have been completed today.
                    </div>
                ) : (
                    <div className="auto-paper-table-wrap">
                        <table className="auto-paper-table">
                            <thead>
                                <tr>
                                    <th>Entry Time</th>
                                    <th>Option</th>
                                    <th>BUY Price</th>
                                    <th>SELL Price</th>
                                    <th>Quantity</th>
                                    <th>Exit Reason</th>
                                    <th>Realized P&L</th>
                                </tr>
                            </thead>
                            <tbody>
                                {closedTrades.map((trade, index) => {
                                    const pnl = numberValue(
                                        getValue(
                                            trade,
                                            "Realized P&L",
                                            "P&L",
                                            "realized_pnl",
                                            "pnl"
                                        )
                                    );

                                    return (
                                        <tr key={String(
                                            getValue(trade, "Trade ID", "trade_id") ||
                                            getValue(trade, "ORB Event ID", "event_id") ||
                                            index
                                        )}>
                                            <td>
                                                {formatTime(
                                                    getValue(
                                                        trade,
                                                        "Entry Time",
                                                        "entry_time"
                                                    )
                                                )}
                                            </td>
                                            <td className="auto-paper-symbol">
                                                {String(
                                                    getValue(
                                                        trade,
                                                        "Trading Symbol",
                                                        "Option Symbol",
                                                        "trading_symbol",
                                                        "option_symbol"
                                                    ) || "NIFTY"
                                                )}
                                            </td>
                                            <td>
                                                ₹{money(
                                                    getValue(
                                                        trade,
                                                        "Buy Price",
                                                        "Entry Price",
                                                        "buy_price",
                                                        "entry_price"
                                                    )
                                                )}
                                            </td>
                                            <td>
                                                ₹{money(
                                                    getValue(
                                                        trade,
                                                        "Sell Price",
                                                        "Exit Price",
                                                        "sell_price",
                                                        "exit_price"
                                                    )
                                                )}
                                            </td>
                                            <td>
                                                {String(
                                                    getValue(
                                                        trade,
                                                        "Quantity",
                                                        "quantity"
                                                    ) || "—"
                                                )}
                                            </td>
                                            <td>
                                                {String(
                                                    getValue(
                                                        trade,
                                                        "Exit Reason",
                                                        "exit_reason"
                                                    ) || "—"
                                                )}
                                            </td>
                                            <td className={pnl >= 0 ? "profit" : "loss"}>
                                                {pnl >= 0 ? "+" : ""}
                                                ₹{money(pnl)}
                                            </td>
                                        </tr>
                                    );
                                })}
                            </tbody>
                        </table>
                    </div>
                )}
            </section>

            <div className="auto-paper-footer">
                <div>
                    <TrendingUp size={15} />
                    <span>Target: +5 option premium points</span>
                </div>
                <div>
                    <TrendingDown size={15} />
                    <span>Stop Loss: -10 option premium points</span>
                </div>
            </div>
        </div>
    );
}
