
import { useEffect, useState } from "react";
import { apiUrl } from "./config/api";

interface ParameterCheck {
    name: string;
    weight: number;
    passed: boolean | null;
    detail: string;
    evidence?: unknown;
}

interface ActionCard {
    action: string;
    score: number | null;
    base_score: number | null;
    matched_weight: number;
    known_weight: number;
    missing_weight: number;
    coverage_pct: number;
    excluded_parameters: string[];
    partial: boolean;
    checks: ParameterCheck[];
    status: string;
    trade_ready: boolean;
    profit_probability: number | null;
    execution: Record<string, unknown>;
    oi_error?: string | null;
}

interface UnifiedResponse {
    source: string;
    status: string;
    symbol: string;
    timeframe: string;
    expiry: string;
    atm_strike: number;
    spot: number | null;
    fetched_at: number;
    cards: ActionCard[];
    note: string;
}

interface Props {
    expiry: string;
}

export default function UnifiedConfluencePanel({ expiry }: Props) {
    const [data, setData] = useState<UnifiedResponse | null>(null);
    const [error, setError] = useState("");
    const [loading, setLoading] = useState(true);

    useEffect(() => {
        let active = true;
        let timer: ReturnType<typeof setTimeout> | undefined;
        let controller: AbortController | undefined;

        const fetchSignal = async () => {
            controller = new AbortController();

            try {
                const url = new URL(
                    apiUrl("/api/signals/unified-confluence")
                );

                if (expiry) {
                    url.searchParams.set("expiry", expiry);
                }

                const response = await fetch(url.toString(), {
                    signal: controller.signal
                });

                const result = await response.json();

                if (!response.ok) {
                    throw new Error(
                        typeof result.detail === "string"
                            ? result.detail
                            : `Unified signal API error: ${response.status}`
                    );
                }

                if (!Array.isArray(result.cards)) {
                    throw new Error("Invalid Unified Confluence response");
                }

                if (active) {
                    setData(result as UnifiedResponse);
                    setError("");
                    setLoading(false);
                }
            } catch (err) {
                if (active && !(err instanceof Error && err.name === "AbortError")) {
                    setError(
                        err instanceof Error
                            ? err.message
                            : "Unified signals unavailable"
                    );
                    setLoading(false);
                }
            } finally {
                if (active) {
                    timer = setTimeout(fetchSignal, 5000);
                }
            }
        };

        setLoading(true);
        void fetchSignal();

        return () => {
            active = false;
            clearTimeout(timer);
            controller?.abort();
        };
    }, [expiry]);

    const colors: Record<string, string> = {
        "CALL BUY": "#00e6a5",
        "PUT BUY": "#ff5575",
        "CALL SELL": "#f5b82e",
        "PUT SELL": "#b69cff"
    };

    return (
        <section className="panel unified-confluence-panel">
            <div className="panel-title">
                <span>
                    <i className="live-dot" />
                    UNIFIED 8-PARAMETER CONFLUENCE
                </span>
                <small style={{ color: "#8da6bd", marginLeft: 8 }}>
                    LIVE · 5s
                </small>
            </div>

            {loading && !data && (
                <div className="muted tiny">Loading Unified Confluence from Kite...</div>
            )}

            {error && (
                <div style={{ color: "#ff7188", fontSize: 12, padding: 8 }}>
                    {error}
                </div>
            )}

            {data && (
                <>
                    <div className="muted tiny" style={{ marginBottom: 10 }}>
                        {data.symbol} · {data.timeframe} · Expiry: {data.expiry}
                        {" · "}ATM: {data.atm_strike}
                        {" · "}Spot: {data.spot?.toFixed(2) ?? "—"}
                    </div>

                    <div style={{
                        display: "grid",
                        gridTemplateColumns: "repeat(2, minmax(0, 1fr))",
                        gap: 8
                    }}>
                        {data.cards.map(card => (
                            <div
                                key={card.action}
                                style={{
                                    background: "#071725",
                                    border: `1px solid ${colors[card.action] || "#29435a"}55`,
                                    borderRadius: 7,
                                    padding: 10,
                                    minWidth: 0
                                }}
                            >
                                <div style={{
                                    display: "flex",
                                    justifyContent: "space-between",
                                    gap: 6,
                                    alignItems: "center"
                                }}>
                                    <strong style={{
                                        color: colors[card.action] || "#dce9f5",
                                        fontSize: 12
                                    }}>
                                        {card.action}
                                    </strong>

                                    <span style={{ fontSize: 11, color: "#dce9f5" }}>
                                        {card.score == null ? "—" : `${card.score.toFixed(1)}%`}
                                    </span>
                                </div>

                                <div style={{
                                    height: 4,
                                    background: "#20384e",
                                    borderRadius: 4,
                                    margin: "8px 0"
                                }}>
                                    <div style={{
                                        height: "100%",
                                        width: `${Math.max(0, Math.min(100, card.score ?? 0))}%`,
                                        background: colors[card.action] || "#8da6bd",
                                        borderRadius: 4
                                    }} />
                                </div>

                                <div className="muted tiny">
                                    Coverage: {card.coverage_pct.toFixed(1)}%
                                    {" · "}Known weight: {card.known_weight.toFixed(1)}%
                                </div>

                                <div style={{
                                    marginTop: 7,
                                    fontSize: 11,
                                    color: card.trade_ready ? "#00e6a5" : "#f5b82e"
                                }}>
                                    {card.trade_ready ? "TRADE READY" : card.status}
                                </div>

                                <div style={{
                                    marginTop: 8,
                                    borderTop: "1px solid #20384e",
                                    paddingTop: 6
                                }}>
                                    {card.checks.map((check, index) => (
                                        <div
                                            key={`${check.name}-${index}`}
                                            style={{
                                                display: "flex",
                                                justifyContent: "space-between",
                                                gap: 6,
                                                padding: "3px 0",
                                                fontSize: 10
                                            }}
                                            title={check.detail}
                                        >
                                            <span style={{ color: "#b6c8d8" }}>
                                                {check.name} ({check.weight}%)
                                            </span>
                                            <span style={{
                                                color: check.passed === true
                                                    ? "#00e6a5"
                                                    : check.passed === false
                                                        ? "#ff7188"
                                                        : "#f5b82e"
                                            }}>
                                                {check.passed === true
                                                    ? "PASS"
                                                    : check.passed === false
                                                        ? "FAIL"
                                                        : "N/A"}
                                            </span>
                                        </div>
                                    ))}
                                </div>

                                {card.excluded_parameters.length > 0 && (
                                    <div style={{
                                        color: "#f5b82e",
                                        fontSize: 10,
                                        marginTop: 7
                                    }}>
                                        Excluded: {card.excluded_parameters.join(", ")}
                                    </div>
                                )}

                                {card.oi_error && (
                                    <div style={{
                                        color: "#ff7188",
                                        fontSize: 10,
                                        marginTop: 5
                                    }}>
                                        OI: {card.oi_error}
                                    </div>
                                )}
                            </div>
                        ))}
                    </div>

                    <div className="muted tiny" style={{ marginTop: 9 }}>
                        {data.note}
                    </div>
                </>
            )}
        </section>
    );
}
