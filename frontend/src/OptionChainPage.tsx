
import { RefreshCw } from "lucide-react";
import OptionChainLiveChart from "./OptionChainLiveChart";
import "./OptionChainPage.css";

export interface StrikeItem {
    strike: number;
    is_atm: boolean;
    is_resistance: boolean;
    is_support: boolean;

    call_ltp: number | null;
    call_volume: number | null;
    call_oi: number | null;
    call_oi_formatted: string;
    call_oi_chg: number | null;
    call_oi_chg_formatted: string;
    call_oi_pct_chg: number | null;

    put_ltp: number | null;
    put_volume: number | null;
    put_oi: number | null;
    put_oi_formatted: string;
    put_oi_chg: number | null;
    put_oi_chg_formatted: string;
    put_oi_pct_chg: number | null;

    strike_pcr: number | null;
    call_bar_pct: number;
    put_bar_pct: number;
}

export interface OptionChainData {
    symbol: string;
    spot_price: number;
    atm_strike: number;
    selected_expiry: string;
    days_to_expiry?: number;
    available_expiries: string[];
    total_call_oi: string;
    total_put_oi: string;
    pcr: number | null;
    pcr_bias: string;
    resistance_strike: number | null;
    resistance_oi: string;
    support_strike: number | null;
    support_oi: string;
    ab_score: {
        score: number | null;
        trend: string;
        recommendation: string;
        color: string;
    };
    strikes: StrikeItem[];
    timestamp: string;
    data_mode: string;
    status?: string;
    oi_change_basis?: string;
    score_method?: string;
    level_scope?: string;
}

interface OptionMarket {
    symbol: string;
    label: string;
}

interface Props {
    selectedMarket: string;
    selectedMarketLabel: string;
    optionMarkets: OptionMarket[];
    chainData: OptionChainData | null;
    chainError: string;
    selectedExpiry: string;
    strikeRange: number;
    isRefreshing: boolean;
    onMarketChange: (symbol: string) => void;
    onExpiryChange: (expiry: string) => void;
    onStrikeRangeChange: (range: number) => void;
    onRefresh: () => void;
}

function PanelTitle({ children }: { children: React.ReactNode }) {
    return (
        <div className="panel-title">
            <span>
                <span className="live-dot" />
                {children}
            </span>
        </div>
    );
}

function formatVolume(volume: number | null | undefined): string {
    if (volume == null) return "—";
    return volume.toLocaleString("en-IN");
}

export default function OptionChainPage({
    selectedMarket,
    selectedMarketLabel,
    optionMarkets,
    chainData,
    chainError,
    selectedExpiry,
    strikeRange,
    isRefreshing,
    onMarketChange,
    onExpiryChange,
    onStrikeRangeChange,
    onRefresh
}: Props) {
    return (
        <div className="option-chain-page">
            {/* OPTION CHAIN LIVE CHART */}
            <section className="panel chart-panel">
                <OptionChainLiveChart
                    symbol={selectedMarket}
                    expiry={selectedExpiry || chainData?.selected_expiry || ""}
                    atmStrike={chainData?.atm_strike ?? null}
                    availableStrikes={
                        chainData?.strikes.map(s => s.strike) ?? []
                    }
                />
            </section>

            {/* OPTION CHAIN TABLE */}
            <section className="panel options">
                <PanelTitle>
                    OPTION CHAIN — {selectedMarketLabel}
                    {chainData?.selected_expiry
                        ? ` · ${chainData.selected_expiry} (${chainData.days_to_expiry ?? 0} DTE)`
                        : ""}
                </PanelTitle>

                <div className="market-selector">
                    {optionMarkets.map(market => (
                        <button
                            key={market.symbol}
                            type="button"
                            className={
                                selectedMarket === market.symbol
                                    ? "market-tab active"
                                    : "market-tab"
                            }
                            onClick={() => onMarketChange(market.symbol)}
                        >
                            {market.label}
                        </button>
                    ))}
                </div>

                <div className="chain-controls">
                    <select
                        value={selectedExpiry || chainData?.selected_expiry || ""}
                        onChange={e => onExpiryChange(e.target.value)}
                    >
                        {chainData?.available_expiries?.length ? (
                            chainData.available_expiries.map(exp => (
                                <option key={exp} value={exp}>
                                    {exp}
                                </option>
                            ))
                        ) : (
                            <option value="">Loading expiries...</option>
                        )}
                    </select>

                    <select
                        value={strikeRange}
                        onChange={e => onStrikeRangeChange(Number(e.target.value))}
                    >
                        <option value={5}>±5 Strikes</option>
                        <option value={7}>±7 Strikes</option>
                        <option value={10}>±10 Strikes</option>
                        <option value={25}>±25 Strikes</option>
                        <option value={50}>±50 Strikes</option>
                    </select>

                    <button
                        className="refresh-btn"
                        onClick={onRefresh}
                        disabled={isRefreshing}
                        title="Refresh option chain data"
                    >
                        <RefreshCw
                            size={11}
                            className={isRefreshing ? "spin" : ""}
                        />
                        <span>{isRefreshing ? "Syncing..." : "Refresh"}</span>
                    </button>
                </div>

                <div className="muted tiny" role="status">
                    {chainError || (
                        chainData
                            ? `${chainData.data_mode} · ${new Date(
                                chainData.timestamp
                            ).toLocaleTimeString("en-IN", {
                                timeZone: "Asia/Kolkata"
                            })} IST`
                            : "Waiting for Kite quotes…"
                    )}
                </div>

                <div className="muted tiny">
                    OI Chg%: versus previous trading-session close.
                    Dash = baseline loading/unavailable.
                </div>

                <div className="table-scroll">
                    <table className="option-table">
                        <thead>
                            <tr>
                                <th>CALL OI (Chg%)</th>
                                <th>LTP</th>
                                <th>STRIKE</th>
                                <th>LTP</th>
                                <th>PUT OI (Chg%)</th>
                                <th>PCR / OI DEPTH</th>
                            </tr>
                        </thead>

                        <tbody>
                            {chainData?.strikes?.length ? (
                                chainData.strikes.map(s => {
                                    const rowClass = s.is_atm
                                        ? "atm"
                                        : s.is_resistance
                                            ? "resistance"
                                            : s.is_support
                                                ? "support"
                                                : "";

                                    return (
                                        <tr key={s.strike} className={rowClass}>
                                            <td
                                                className={`oi-cell ${s.call_oi_chg == null
                                                        ? "muted"
                                                        : s.call_oi_chg > 0
                                                            ? "positive"
                                                            : s.call_oi_chg < 0
                                                                ? "negative"
                                                                : "muted"
                                                    }`}
                                            >
                                                <span>
                                                    {s.call_oi_formatted}{" "}
                                                    <small>
                                                        ({s.call_oi_pct_chg == null
                                                            ? "—"
                                                            : `${s.call_oi_pct_chg > 0 ? "+" : ""}${s.call_oi_pct_chg}%`})
                                                    </small>
                                                </span>

                                                <div className="oi-bar-wrap">
                                                    <div
                                                        className="oi-bar call"
                                                        style={{
                                                            width: `${s.call_bar_pct}%`,
                                                            background:
                                                                s.call_oi_chg == null || s.call_oi_chg === 0
                                                                    ? "#698494"
                                                                    : s.call_oi_chg > 0
                                                                        ? "#00d6a3"
                                                                        : "#ff4566"
                                                        }}
                                                    />
                                                </div>
                                            </td>

                                            <td>
                                                <div>{s.call_ltp?.toFixed(2) ?? "—"}</div>
                                                <div
                                                    className="muted tiny"
                                                    style={{ fontSize: "9px", marginTop: "2px" }}
                                                >
                                                    Vol: {formatVolume(s.call_volume)}
                                                </div>
                                            </td>

                                            <td className="strike">
                                                {s.strike}
                                                {s.is_atm && <span className="badge-atm">ATM</span>}
                                                {s.is_resistance && <span className="badge-res">R1</span>}
                                                {s.is_support && <span className="badge-sup">S1</span>}
                                            </td>

                                            <td>
                                                <div>{s.put_ltp?.toFixed(2) ?? "—"}</div>
                                                <div
                                                    className="muted tiny"
                                                    style={{ fontSize: "9px", marginTop: "2px" }}
                                                >
                                                    Vol: {formatVolume(s.put_volume)}
                                                </div>
                                            </td>

                                            <td
                                                className={`oi-cell ${s.put_oi_chg == null
                                                        ? "muted"
                                                        : s.put_oi_chg > 0
                                                            ? "positive"
                                                            : s.put_oi_chg < 0
                                                                ? "negative"
                                                                : "muted"
                                                    }`}
                                            >
                                                <span>
                                                    {s.put_oi_formatted}{" "}
                                                    <small>
                                                        ({s.put_oi_pct_chg == null
                                                            ? "—"
                                                            : `${s.put_oi_pct_chg > 0 ? "+" : ""}${s.put_oi_pct_chg}%`})
                                                    </small>
                                                </span>

                                                <div className="oi-bar-wrap">
                                                    <div
                                                        className="oi-bar put"
                                                        style={{
                                                            width: `${s.put_bar_pct}%`,
                                                            background:
                                                                s.put_oi_chg == null || s.put_oi_chg === 0
                                                                    ? "#698494"
                                                                    : s.put_oi_chg > 0
                                                                        ? "#00d6a3"
                                                                        : "#ff4566"
                                                        }}
                                                    />
                                                </div>
                                            </td>

                                            <td>
                                                <div
                                                    style={{
                                                        display: "flex",
                                                        gap: "2px",
                                                        alignItems: "center",
                                                        justifyContent: "center"
                                                    }}
                                                >
                                                    <span
                                                        style={{
                                                            fontSize: "7px",
                                                            color: "#8da6bd"
                                                        }}
                                                    >
                                                        {s.strike_pcr ?? "—"}
                                                    </span>

                                                    <div
                                                        style={{
                                                            width: "35px",
                                                            height: "4px",
                                                            background: "#061826",
                                                            borderRadius: "2px",
                                                            display: "flex",
                                                            overflow: "hidden"
                                                        }}
                                                    >
                                                        <div
                                                            style={{
                                                                width: `${s.call_bar_pct / 2}%`,
                                                                background: "#ff4566"
                                                            }}
                                                        />
                                                        <div
                                                            style={{
                                                                width: `${s.put_bar_pct / 2}%`,
                                                                background: "#00d6a3"
                                                            }}
                                                        />
                                                    </div>
                                                </div>
                                            </td>
                                        </tr>
                                    );
                                })
                            ) : (
                                <tr>
                                    <td
                                        colSpan={6}
                                        style={{
                                            textAlign: "center",
                                            padding: "15px"
                                        }}
                                    >
                                        {chainError || "Loading live option chain…"}
                                    </td>
                                </tr>
                            )}
                        </tbody>
                    </table>
                </div>

                <div className="option-summary">
                    <div>
                        <span>Total Call OI</span>
                        <b className="negative">
                            {chainData?.total_call_oi ?? "—"}
                        </b>
                    </div>

                    <div>
                        <span>PCR</span>
                        <b>{chainData?.pcr ?? "—"}</b>
                        <small
                            className={
                                chainData?.pcr_bias === "Bullish"
                                    ? "positive"
                                    : "negative"
                            }
                        >
                            {chainData?.pcr_bias ?? "Neutral"}
                        </small>
                    </div>

                    <div>
                        <span>Total Put OI</span>
                        <b className="positive">
                            {chainData?.total_put_oi ?? "—"}
                        </b>
                    </div>
                </div>

                <div className="max-oi" title={chainData?.level_scope}>
                    <div>
                        Major Resistance (R1):{" "}
                        <b style={{ color: "#ff8ca0" }}>
                            {chainData?.resistance_strike ?? "—"}
                        </b>{" "}
                        ({chainData?.resistance_oi ?? "—"})
                    </div>

                    <div>
                        Major Support (S1):{" "}
                        <b style={{ color: "#38f1c1" }}>
                            {chainData?.support_strike ?? "—"}
                        </b>{" "}
                        ({chainData?.support_oi ?? "—"})
                    </div>
                </div>

                {chainData?.ab_score && (
                    <div className="ab-score-box" title={chainData.score_method}>
                        <div>
                            <span>OI Balance Score: </span>
                            <strong>
                                {chainData.ab_score.score ?? "—"} / 100
                            </strong>
                            <span
                                style={{
                                    marginLeft: "5px",
                                    color: "#8da6bd"
                                }}
                            >
                                ({chainData.ab_score.trend})
                            </span>
                        </div>

                        <b className={`ab-score-pill ${chainData.ab_score.color}`}>
                            {chainData.ab_score.recommendation}
                        </b>
                    </div>
                )}
            </section>
        </div>
    );
}
