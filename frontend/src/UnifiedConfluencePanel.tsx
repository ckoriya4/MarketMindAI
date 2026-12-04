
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
                    apiUrl("/api/signals/unified-confluence"),
                    window.location.origin
                );

                if (expiry) {
                    url.searchParams.set("expiry", expiry);
                }

                const response = await fetch(url.toString(), {
                    method: "GET",
                    headers: {
                        Accept: "application/json"
                    },
                    signal: controller.signal
                });

                const result = await response.json();

                if (!response.ok) {
                    throw new Error(
                        typeof result.detail === "string"
                            ? result.detail
                            : `Unified Confluence API error: ${response.status}`
                    );
                }

                if (
                    !result ||
                    !Array.isArray(result.cards)
                ) {
                    throw new Error(
                        "Invalid Unified Confluence API response"
                    );
                }

                if (active) {
                    setData(result as UnifiedResponse);
                    setError("");
                    setLoading(false);
                }
            } catch (err) {
                if (
                    active &&
                    !(err instanceof Error && err.name === "AbortError")
                ) {
                    setError(
                        err instanceof Error
                            ? err.message
                            : "Unified Confluence unavailable"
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
        setError("");

        void fetchSignal();

        return () => {
            active = false;

            if (timer) {
                clearTimeout(timer);
            }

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

            {/* PANEL HEADER */}

            <div className="panel-title">
                <span>
                    <i className="live-dot" />
                    UNIFIED 8-PARAMETER CONFLUENCE
                </span>

                <small
                    style={{
                        color: "#8da6bd",
                        marginLeft: 8
                    }}
                >
                    LIVE · 5s
                </small>
            </div>

            {/* LOADING */}

            {loading && !data && (
                <div className="muted tiny">
                    Loading Unified Confluence from Kite...
                </div>
            )}

            {/* API ERROR */}

            {error && (
                <div
                    style={{
                        color: "#ff7188",
                        fontSize: 12,
                        padding: 8,
                        background: "#351522",
                        border: "1px solid #713044",
                        borderRadius: 5,
                        marginBottom: 8
                    }}
                >
                    UNIFIED CONFLUENCE ERROR: {error}
                </div>
            )}

            {/* LIVE DATA */}

            {data && (
                <>
                    {/* MARKET INFORMATION */}

                    <div
                        className="muted tiny"
                        style={{
                            marginBottom: 10,
                            display: "flex",
                            flexWrap: "wrap",
                            gap: 5
                        }}
                    >
                        <span>{data.symbol}</span>
                        <span>·</span>
                        <span>{data.timeframe}</span>
                        <span>·</span>
                        <span>Expiry: {data.expiry}</span>
                        <span>·</span>
                        <span>ATM: {data.atm_strike}</span>
                        <span>·</span>
                        <span>
                            Spot: {data.spot?.toFixed(2) ?? "—"}
                        </span>
                    </div>

                    {/* FOUR ACTION CARDS */}

                    <div
                        style={{
                            display: "grid",
                            gridTemplateColumns:
                                "repeat(2, minmax(0, 1fr))",
                            gap: 8,
                            width: "100%"
                        }}
                    >
                        {data.cards.map((card) => {
                            const actionColor =
                                colors[card.action] || "#8da6bd";

                            const score =
                                card.score == null
                                    ? 0
                                    : Math.max(
                                        0,
                                        Math.min(100, card.score)
                                    );

                            return (
                                <div
                                    key={card.action}
                                    style={{
                                        background: "#071725",
                                        border: `1px solid ${actionColor}55`,
                                        borderRadius: 7,
                                        padding: 10,
                                        minWidth: 0,
                                        overflow: "hidden"
                                    }}
                                >
                                    {/* ACTION AND SCORE */}

                                    <div
                                        style={{
                                            display: "flex",
                                            justifyContent: "space-between",
                                            gap: 6,
                                            alignItems: "center"
                                        }}
                                    >
                                        <strong
                                            style={{
                                                color: actionColor,
                                                fontSize: 12
                                            }}
                                        >
                                            {card.action}
                                        </strong>

                                        <span
                                            style={{
                                                fontSize: 11,
                                                color: "#dce9f5",
                                                fontWeight: 600
                                            }}
                                        >
                                            {card.score == null
                                                ? "—"
                                                : `${card.score.toFixed(1)}%`}
                                        </span>
                                    </div>

                                    {/* SCORE BAR */}

                                    <div
                                        style={{
                                            height: 4,
                                            background: "#20384e",
                                            borderRadius: 4,
                                            margin: "8px 0",
                                            overflow: "hidden"
                                        }}
                                    >
                                        <div
                                            style={{
                                                height: "100%",
                                                width: `${score}%`,
                                                background: actionColor,
                                                borderRadius: 4,
                                                transition: "width 0.3s ease"
                                            }}
                                        />
                                    </div>

                                    {/* COVERAGE */}

                                    <div className="muted tiny">
                                        Coverage:{" "}
                                        {Number(
                                            card.coverage_pct ?? 0
                                        ).toFixed(1)}
                                        %
                                        {" · "}
                                        Known weight:{" "}
                                        {Number(
                                            card.known_weight ?? 0
                                        ).toFixed(1)}
                                        %
                                    </div>

                                    {/* TRADE STATUS */}

                                    <div
                                        style={{
                                            marginTop: 7,
                                            fontSize: 11,
                                            fontWeight: 600,
                                            color: card.trade_ready
                                                ? "#00e6a5"
                                                : "#f5b82e"
                                        }}
                                    >
                                        {card.trade_ready
                                            ? "TRADE READY"
                                            : card.status}
                                    </div>

                                    {/* PARAMETER CHECKS */}

                                    <div
                                        style={{
                                            marginTop: 8,
                                            borderTop: "1px solid #20384e",
                                            paddingTop: 6
                                        }}
                                    >
                                        {card.checks?.map(
                                            (check, index) => (
                                                <div
                                                    key={`${check.name}-${index}`}
                                                    style={{
                                                        display: "flex",
                                                        justifyContent:
                                                            "space-between",
                                                        alignItems: "center",
                                                        gap: 6,
                                                        padding: "3px 0",
                                                        fontSize: 10
                                                    }}
                                                    title={check.detail}
                                                >
                                                    <span
                                                        style={{
                                                            color: "#b6c8d8",
                                                            minWidth: 0
                                                        }}
                                                    >
                                                        {check.name} (
                                                        {check.weight}%)
                                                    </span>

                                                    <span
                                                        style={{
                                                            flexShrink: 0,
                                                            fontWeight: 600,
                                                            color:
                                                                check.passed === true
                                                                    ? "#00e6a5"
                                                                    : check.passed === false
                                                                        ? "#ff7188"
                                                                        : "#f5b82e"
                                                        }}
                                                    >
                                                        {check.passed === true
                                                            ? "PASS"
                                                            : check.passed === false
                                                                ? "FAIL"
                                                                : "N/A"}
                                                    </span>
                                                </div>
                                            )
                                        )}
                                    </div>

                                    {/* EXCLUDED PARAMETERS */}

                                    {card.excluded_parameters?.length > 0 && (
                                        <div
                                            style={{
                                                color: "#f5b82e",
                                                fontSize: 10,
                                                marginTop: 7,
                                                lineHeight: 1.5
                                            }}
                                        >
                                            Excluded:{" "}
                                            {card.excluded_parameters.join(
                                                ", "
                                            )}
                                        </div>
                                    )}

                                    {/* OI ERROR */}

                                    {card.oi_error && (
                                        <div
                                            style={{
                                                color: "#ff7188",
                                                fontSize: 10,
                                                marginTop: 5
                                            }}
                                        >
                                            OI: {card.oi_error}
                                        </div>
                                    )}
                                </div>
                            );
                        })}
                    </div>

                    {/* ENGINE NOTE */}

                    <div
                        className="muted tiny"
                        style={{
                            marginTop: 9,
                            lineHeight: 1.5
                        }}
                    >
                        {data.note}
                    </div>
                </>
            )}

        </section>
    );
}
