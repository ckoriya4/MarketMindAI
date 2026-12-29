
import { useEffect, useState } from "react";
import { apiUrl } from "./config/api";

interface ParameterCheck {
    name: string;
    weight: number;
    passed: boolean | null;
    detail: string;
    evidence?: unknown;
    actual_score: number | null;
    max_score: number;
    score_pct: number | null;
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

                if (!result || !Array.isArray(result.cards)) {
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

    const getParameterColor = (
        check: ParameterCheck,
        actionColor: string
    ) => {
        if (check.actual_score == null) {
            return "#f5b82e";
        }

        return actionColor;
    };

    const getScorePercentage = (check: ParameterCheck) => {
        if (
            check.actual_score == null ||
            !Number.isFinite(check.actual_score) ||
            !Number.isFinite(check.max_score) ||
            check.max_score <= 0
        ) {
            return null;
        }

        return Math.max(
            0,
            Math.min(
                100,
                (check.actual_score / check.max_score) * 100
            )
        );
    };

    const getParameterStatus = (percentage: number | null) => {
        if (percentage == null) return "N/A";

        return `${percentage.toFixed(0)}%`;
    };

    return (
        <section className="panel unified-confluence-panel">
            <div className="panel-title">
                <span>
                    <i className="live-dot" />
                    UNIFIED 8-PARAMETER CONFLUENCE
                </span>

                <small
                    style={{
                        color: "var(--gauge-muted-text, #8da6bd)",
                        marginLeft: 8
                    }}
                >
                    LIVE · 5s
                </small>
            </div>

            {loading && !data && (
                <div className="muted tiny">
                    Loading live parameters from API...
                </div>
            )}

            {error && !data && (
                <div
                    style={{
                        color: "#ff7188",
                        fontSize: 11,
                        padding: 7
                    }}
                >
                    {error}
                </div>
            )}

            {data && (
                <div
                    style={{
                        display: "grid",
                        gridTemplateColumns: "repeat(2, minmax(0, 1fr))",
                        gap: 8,
                        width: "100%"
                    }}
                >
                    {data.cards.map((card) => {
                        const actionColor =
                            colors[card.action] || "#8da6bd";

                        const score =
                            card.score == null
                                ? null
                                : Math.max(
                                    0,
                                    Math.min(100, card.score)
                                );

                        return (
                            <div
                                key={card.action}
                                style={{
                                    background: "var(--gauge-card-bg, #071725)",
                                    border: `1px solid ${actionColor}55`,
                                    borderRadius: 7,
                                    padding: 10,
                                    minWidth: 0,
                                    overflow: "hidden"
                                }}
                            >
                                {/* ACTION NAME */}

                                <div
                                    style={{
                                        textAlign: "center",
                                        marginBottom: 10
                                    }}
                                >
                                    <div
                                        style={{
                                            color: actionColor,
                                            fontSize: 12,
                                            fontWeight: 700
                                        }}
                                    >
                                        {card.action}
                                    </div>

                                    {/* TOTAL SCORE */}

                                    <div
                                        style={{
                                            color: "var(--gauge-score-text, #dce9f5)",
                                            fontSize: 19,
                                            fontWeight: 800,
                                            marginTop: 4
                                        }}
                                    >
                                        {score == null
                                            ? "—"
                                            : `${score.toFixed(1)}%`}
                                    </div>

                                    <div
                                        style={{
                                            color: "var(--gauge-muted-text, #8da6bd)",
                                            fontSize: 9,
                                            marginTop: 1
                                        }}
                                    >
                                        TOTAL SCORE
                                    </div>
                                </div>

                                {/* 8 FULL ROUND PARAMETER GAUGES */}

                                <div
                                    style={{
                                        display: "grid",
                                        gridTemplateColumns:
                                            "repeat(4, minmax(0, 1fr))",
                                        gap: "12px 5px",
                                        justifyItems: "center"
                                    }}
                                >
                                    {(card.checks || [])
                                        .slice(0, 8)
                                        .map((check, index) => {
                                            const percentage =
                                                getScorePercentage(check);

                                            const color =
                                                getParameterColor(
                                                    check,
                                                    actionColor
                                                );

                                            const fillDegrees =
                                                percentage == null
                                                    ? 0
                                                    : percentage * 3.6;

                                            const status =
                                                getParameterStatus(
                                                    percentage
                                                );

                                            return (
                                                <div
                                                    key={`${check.name}-${index}`}
                                                    title={
                                                        `${check.name} · ` +
                                                        `Score ${check.actual_score ?? "N/A"}/` +
                                                        `${check.max_score} · ` +
                                                        `${check.detail}`
                                                    }
                                                    style={{
                                                        display: "flex",
                                                        flexDirection: "column",
                                                        alignItems: "center",
                                                        minWidth: 0,
                                                        width: "100%"
                                                    }}
                                                >
                                                    {/* GRADED CIRCULAR GAUGE */}

                                                    <div
                                                        style={{
                                                            width: 48,
                                                            height: 48,
                                                            borderRadius: "50%",
                                                            background:
                                                                percentage == null
                                                                    ? "var(--gauge-track, #20384e)"
                                                                    : `conic-gradient(${color} 0deg ${fillDegrees}deg, var(--gauge-track, #20384e) ${fillDegrees}deg 360deg)`,
                                                            display: "flex",
                                                            alignItems: "center",
                                                            justifyContent: "center",
                                                            padding: 3,
                                                            boxSizing: "border-box"
                                                        }}
                                                    >
                                                        <div
                                                            style={{
                                                                width: "100%",
                                                                height: "100%",
                                                                borderRadius: "50%",
                                                                background: "var(--gauge-inner-bg, #071725)",
                                                                display: "flex",
                                                                alignItems: "center",
                                                                justifyContent: "center",
                                                                flexDirection: "column"
                                                            }}
                                                        >
                                                            <span
                                                                style={{
                                                                    color,
                                                                    fontSize: 9,
                                                                    fontWeight: 800
                                                                }}
                                                            >
                                                                {status}
                                                            </span>

                                                            <span
                                                                style={{
                                                                    color: "var(--gauge-muted-text, #8da6bd)",
                                                                    fontSize: 8,
                                                                    marginTop: 2
                                                                }}
                                                            >
                                                                {check.actual_score == null
                                                                    ? `/${check.max_score}`
                                                                    : `${check.actual_score}/${check.max_score}`}
                                                            </span>
                                                        </div>
                                                    </div>

                                                    {/* PARAMETER NAME */}

                                                    <span
                                                        style={{
                                                            color: "var(--gauge-label-text, #b6c8d8)",
                                                            fontSize: 9,
                                                            textAlign: "center",
                                                            lineHeight: 1.3,
                                                            marginTop: 5,
                                                            width: "100%",
                                                            overflowWrap: "anywhere"
                                                        }}
                                                    >
                                                        {check.name}
                                                    </span>
                                                </div>
                                            );
                                        })}
                                </div>
                            </div>
                        );
                    })}
                </div>
            )}

            {error && data && (
                <div
                    style={{
                        color: "#f5b82e",
                        fontSize: 10,
                        marginTop: 5
                    }}
                >
                    Live refresh temporarily unavailable. Showing last received data.
                </div>
            )}
        </section>
    );
}
