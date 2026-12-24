
import { useEffect, useState } from "react";
import "./TradeSetupPanel.css";
import { apiUrl } from "./config/api";

interface Check {
    name: string;
    weight: number;
    passed: boolean | null;
    detail: string;
}

interface Card {
    base_score?: number | null;
    risk_fit_pct?: number | null;
    matched_weight?: number;
    excluded_checks?: string[];
    partial?: boolean;
    action: string;
    score: number | null;
    known_weight: number;
    missing_weight: number;
    status: string;
    color: string;
    blockers: string[];
    checks: Check[];
    execution?: {
        max_loss: number | null;
        lot_size?: number;
        legs: {
            side: string;
            strike: number;
            type: string;
            price: number | null;
        }[];
    };
}

interface Data {
    status: string;
    quote_time?: number;
    expiry: string;
    indicator_instrument: string;
    cards: Card[];
    note: string;
}

const names = [
    "CALL BUY",
    "PUT BUY",
    "CALL SELL",
    "PUT SELL",
];

function getGaugeColor(score: number | null): string {
    if (score == null || !Number.isFinite(score)) {
        return "#64748b";
    }

    if (score > 50) {
        return "#00d6a3";
    }

    if (score < 20) {
        return "#ff5575";
    }

    return "#f4c542";
}

function HalfClockGauge({ score }: { score: number | null }) {
    const validScore =
        score != null && Number.isFinite(score);

    const gaugeScore = validScore
        ? Math.max(0, Math.min(100, score))
        : 0;

    const gaugeColor = getGaugeColor(score);

    return (
        <div className="half-clock-gauge">
            <svg
                viewBox="0 0 180 105"
                className="half-clock-svg"
                role="img"
                aria-label={
                    validScore
                        ? `Setup score ${score} percent`
                        : "Setup score unavailable"
                }
            >
                <path
                    className="half-clock-track"
                    d="M 10 90 A 80 80 0 0 1 170 90"
                />

                <path
                    className="half-clock-progress"
                    d="M 10 90 A 80 80 0 0 1 170 90"
                    pathLength="100"
                    strokeDasharray={`${gaugeScore} 100`}
                    style={{
                        stroke: gaugeColor,
                    }}
                />

                <text
                    x="90"
                    y="78"
                    className="half-clock-percentage"
                    style={{
                        fill: gaugeColor,
                    }}
                >
                    {validScore ? `${score}%` : "—"}
                </text>
            </svg>
        </div>
    );
}

export default function TradeSetupPanel({
    expiry = "",
}: {
    expiry?: string;
}) {
    const [data, setData] = useState<Data | null>(null);
    const [error, setError] = useState("");
    const [budget, setBudget] = useState("");
    const [now, setNow] = useState(Date.now());

    useEffect(() => {
        const id = setInterval(() => {
            setNow(Date.now());
        }, 1000);

        return () => clearInterval(id);
    }, []);

    useEffect(() => {
        let active = true;
        let timer: ReturnType<typeof setTimeout> | undefined;
        let controller: AbortController | undefined;

        setData(null);
        setError("");

        const load = async () => {
            controller = new AbortController();

            const timeout = setTimeout(() => {
                controller?.abort();
            }, 60000);

            try {
                const q = new URLSearchParams();

                if (expiry.trim()) {
                    q.set("expiry", expiry.trim());
                }

                const numericBudget = Number(budget);

                if (
                    budget.trim() !== "" &&
                    Number.isFinite(numericBudget) &&
                    numericBudget > 0
                ) {
                    q.set("risk_budget", String(numericBudget));
                }

                const endpoint =
                    `${apiUrl("/api/signals/trade-setups")}?${q.toString()}`;

                const response = await fetch(endpoint, {
                    method: "GET",
                    headers: {
                        Accept: "application/json",
                    },
                    signal: controller.signal,
                });

                const result = await response
                    .json()
                    .catch(() => null);

                if (!response.ok) {
                    const detail =
                        result &&
                            typeof result.detail === "string"
                            ? result.detail
                            : response.status === 404
                                ? "Trade Setup API endpoint not found (404). Check backend route registration."
                                : `Trade Setup API error: HTTP ${response.status}`;

                    throw new Error(detail);
                }

                if (
                    !result ||
                    typeof result !== "object" ||
                    !Array.isArray(result.cards)
                ) {
                    throw new Error(
                        "Invalid Trade Setup API response. Expected cards array."
                    );
                }

                if (active) {
                    setData(result as Data);
                    setError("");
                }
            } catch (e) {
                if (active) {
                    setError(
                        e instanceof Error
                            ? e.message
                            : "Setup data unavailable"
                    );
                }
            } finally {
                clearTimeout(timeout);

                if (active) {
                    timer = setTimeout(load, 10000);
                }
            }
        };

        const debounce = setTimeout(() => {
            void load();
        }, 400);

        return () => {
            active = false;
            clearTimeout(debounce);
            clearTimeout(timer);
            controller?.abort();
        };
    }, [expiry, budget]);

    const fresh =
        !error &&
        data?.status === "fresh" &&
        data.quote_time != null &&
        Number.isFinite(data.quote_time) &&
        now / 1000 - data.quote_time <= 90 &&
        now / 1000 >= data.quote_time;

    return (
        <section className="panel trade-action-panel">

            <div className="panel-title">
                OPTION BUY / SELL · SETUP SCORES
            </div>

            <label className="action-budget">
                Maximum loss budget ₹

                <input
                    type="number"
                    min="1"
                    step="100"
                    placeholder="Set your limit"
                    value={budget}
                    onChange={(e) => {
                        setBudget(e.target.value);
                    }}
                />
            </label>

            <div className="action-score-grid">

                {names.map((name) => {
                    const card = data?.cards.find(
                        (c) =>
                            c.action?.trim().toUpperCase() === name
                    );

                    const score =
                        fresh && card
                            ? card.score
                            : null;

                    const gaugeColor = getGaugeColor(score);

                    const gaugeClass =
                        score == null
                            ? "unavailable"
                            : score > 50
                                ? "green"
                                : score < 20
                                    ? "red"
                                    : "yellow";

                    return (
                        <article
                            key={name}
                            className={`action-score-card ${gaugeClass}`}
                            style={{
                                "--gauge-color": gaugeColor,
                            } as React.CSSProperties}
                        >
                            <strong>
                                {name}
                            </strong>

                            <HalfClockGauge score={score} />

                            <span>
                                {!data
                                    ? "LOADING DATA"
                                    : !fresh
                                        ? "NO TRADE · DATA UNAVAILABLE"
                                        : card?.status || "NO TRADE"}
                            </span>

                            {card && (
                                <>
                                    <small>
                                        Coverage {card.known_weight}/100 ·{" "}
                                        {card.matched_weight ?? "—"}/
                                        {card.known_weight} available points
                                        matched · {card.missing_weight} points
                                        excluded
                                    </small>

                                    <small>
                                        Base setup:{" "}
                                        {fresh && card.base_score != null
                                            ? `${card.base_score}%`
                                            : "—"}{" "}
                                        · Loss-limit fit:{" "}
                                        {card.risk_fit_pct == null
                                            ? "Set limit / loss unavailable"
                                            : `${card.risk_fit_pct}%`}
                                    </small>

                                    {card.partial && (
                                        <small>
                                            Partial checks only · excluded
                                            factors are not confirmed.
                                        </small>
                                    )}

                                    <details>
                                        <summary>
                                            Conditions / reasons
                                        </summary>

                                        <ul>
                                            {(card.checks || []).map((c) => (
                                                <li
                                                    key={c.name}
                                                    title={c.detail}
                                                >
                                                    {c.passed === null
                                                        ? "?"
                                                        : c.passed
                                                            ? "✓"
                                                            : "×"}{" "}
                                                    {c.name} · {c.weight} pts

                                                    <small
                                                        style={{
                                                            display: "block",
                                                        }}
                                                    >
                                                        {c.detail}
                                                    </small>
                                                </li>
                                            ))}
                                        </ul>

                                        {card.excluded_checks?.length ? (
                                            <p>
                                                Excluded:{" "}
                                                {card.excluded_checks.join(", ")}
                                            </p>
                                        ) : null}

                                        {(card.blockers || []).map((b) => (
                                            <p key={b}>{b}</p>
                                        ))}

                                        {(card.execution?.legs || []).map(
                                            (l, i) => (
                                                <div key={i}>
                                                    {l.side} {l.strike}{" "}
                                                    {l.type} @{" "}
                                                    {l.price == null
                                                        ? "—"
                                                        : l.price.toFixed(2)}
                                                </div>
                                            )
                                        )}

                                        <p>
                                            Estimated max loss / lot:{" "}
                                            {card.execution?.max_loss == null
                                                ? "—"
                                                : `₹${card.execution.max_loss.toLocaleString("en-IN")}`}{" "}
                                            · excludes charges/slippage;
                                            margin not verified.
                                        </p>
                                    </details>
                                </>
                            )}

                        </article>
                    );
                })}

            </div>

            <p className="action-panel-note">
                Displayed % = available-check agreement × loss-limit fit
                (when set); not profit probability. Raising the limit never
                boosts the score above its base. A failed loss limit still
                blocks the trade. SELL means opening a hedged credit spread,
                not exiting an existing position. No orders placed.
            </p>

            <p
                className="action-panel-note"
                role="status"
            >
                {error ||
                    (!data
                        ? "Loading actual market inputs…"
                        : !fresh
                            ? "Market data stale — no active setup."
                            : data.note ||
                            "Live snapshot · unavailable checks excluded from denominator; coverage disclosed.")}
            </p>

            {data && (
                <p className="action-panel-note">
                    Expiry {data.expiry} · Indicators:{" "}
                    {data.indicator_instrument} · Quote{" "}
                    {data.quote_time
                        ? new Date(data.quote_time * 1000).toLocaleString(
                            "en-IN",
                            {
                                timeZone: "Asia/Kolkata",
                            }
                        )
                        : "—"}{" "}
                    IST.
                </p>
            )}

        </section>
    );
}
