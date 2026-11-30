
import { useEffect, useState } from "react";
import type { FormEvent } from "react";
import { apiUrl } from "./config/api";
import "./AuthGate.css";

type User = {
    id: number;
    full_name: string;
    email?: string | null;
    phone: string;
    email_verified: boolean;
    phone_verified: boolean;
    telegram_verified: boolean;
};

type AuthResponse = {
    access_token: string;
    token_type?: string;
    user: User;
};

const TOKEN_KEY = "marketmind_access_token";

async function api(path: string, body?: unknown, token?: string) {
    const response = await fetch(apiUrl(path), {
        method: body !== undefined ? "POST" : "GET",
        headers: {
            "Content-Type": "application/json",
            ...(token ? { Authorization: `Bearer ${token}` } : {}),
        },
        ...(body !== undefined
            ? { body: JSON.stringify(body) }
            : {}),
    });

    const data = await response.json().catch(() => ({}));

    if (!response.ok) {
        let errorMessage = `Request failed (${response.status})`;

        if (Array.isArray(data.detail)) {
            errorMessage = data.detail
                .map((item: {
                    loc?: unknown[];
                    msg?: string;
                }) => {
                    const field = Array.isArray(item.loc)
                        ? item.loc.filter(Boolean).join(" → ")
                        : "Field";

                    return `${field}: ${item.msg || "Invalid value"}`;
                })
                .join("\n");
        } else if (typeof data.detail === "string") {
            errorMessage = data.detail;
        }

        throw new Error(errorMessage);
    }

    return data;
}

export default function AuthGate({
    children,
}: {
    children: React.ReactNode;
}) {
    const [mode, setMode] = useState<
        "login" | "register" | "verify"
    >("login");

    const [name, setName] = useState("");
    const [phone, setPhone] = useState("+91");
    const [password, setPassword] = useState("");
    const [otp, setOtp] = useState("");
    const [telegramLink, setTelegramLink] = useState("");

    const [token, setToken] = useState(
        () => localStorage.getItem(TOKEN_KEY) || ""
    );

    const [user, setUser] = useState<User | null>(null);
    const [busy, setBusy] = useState(false);
    const [error, setError] = useState("");
    const [message, setMessage] = useState("");

    useEffect(() => {
        if (!token) {
            setUser(null);
            return;
        }

        let cancelled = false;

        api("/api/auth/me", undefined, token)
            .then((data) => {
                if (!cancelled) setUser(data.user);
            })
            .catch(() => {
                if (!cancelled) {
                    localStorage.removeItem(TOKEN_KEY);
                    setToken("");
                    setUser(null);
                }
            });

        return () => {
            cancelled = true;
        };
    }, [token]);

    const saveSession = (data: AuthResponse) => {
        localStorage.setItem(TOKEN_KEY, data.access_token);
        setToken(data.access_token);
        setUser(data.user);
    };

    const submit = async (event: FormEvent<HTMLFormElement>) => {
        event.preventDefault();

        setBusy(true);
        setError("");
        setMessage("");

        try {
            const cleanPhone = phone.trim().replace(/[\s-]/g, "");

            if (mode === "register") {
                const cleanName = name.trim();

                if (cleanName.length < 2) {
                    throw new Error("Please enter your full name.");
                }

                if (!/^\+[1-9]\d{7,14}$/.test(cleanPhone)) {
                    throw new Error(
                        "Enter a valid international phone number. Example: +919876543210"
                    );
                }

                if (password.length < 10) {
                    throw new Error(
                        "Password must contain at least 10 characters."
                    );
                }

                const data = await api("/api/auth/register", {
                    full_name: cleanName,
                    phone: cleanPhone,
                    password,
                });

                setPhone(cleanPhone);
                setTelegramLink(data.telegram_link || "");
                setOtp("");
                setMode("verify");
                setMessage(
                    "Registration started. Open Telegram and press Start to receive your OTP."
                );
            } else if (mode === "verify") {
                if (!/^\d{6}$/.test(otp)) {
                    throw new Error("Enter your 6-digit Telegram OTP.");
                }

                const data = await api("/api/auth/verify", {
                    phone: cleanPhone,
                    otp,
                });

                saveSession(data);
            } else {
                if (!/^\+[1-9]\d{7,14}$/.test(cleanPhone)) {
                    throw new Error(
                        "Enter your phone number with country code."
                    );
                }

                if (!password) {
                    throw new Error("Enter your password.");
                }

                const data = await api("/api/auth/login", {
                    identifier: cleanPhone,
                    password,
                });

                saveSession(data);
            }
        } catch (e) {
            setError(
                e instanceof Error
                    ? e.message
                    : "Something went wrong. Please try again."
            );
        } finally {
            setBusy(false);
        }
    };

    const logout = async () => {
        try {
            await api("/api/auth/logout", {}, token);
        } catch {
            // Continue local logout.
        }

        localStorage.removeItem(TOKEN_KEY);
        setToken("");
        setUser(null);
        setPassword("");
        setMode("login");
        setError("");
        setMessage("");
    };

    const changeMode = (nextMode: "login" | "register") => {
        setMode(nextMode);
        setError("");
        setMessage("");
        setPassword("");
        setOtp("");
        setTelegramLink("");
    };

    if (token && user) {
        return (
            <>
                {children}
                <button
                    className="mm-logout"
                    onClick={logout}
                    type="button"
                >
                    Logout · {user.full_name}
                </button>
            </>
        );
    }

    if (token && !user) {
        return (
            <div className="mm-auth-loading">
                Checking your session…
            </div>
        );
    }

    return (
        <div className="mm-auth-shell">
            <form className="mm-auth-card" onSubmit={submit}>
                <div className="mm-auth-brand">
                    ◈ MarketMind AI
                </div>

                <h1>
                    {mode === "register"
                        ? "Create your account"
                        : mode === "verify"
                            ? "Verify with Telegram"
                            : "Welcome back"}
                </h1>

                <p className="mm-auth-sub">
                    Secure access to your MarketMind AI dashboard
                </p>

                {mode === "register" && (
                    <>
                        <label>
                            Full name
                            <input
                                type="text"
                                value={name}
                                onChange={(e) => setName(e.target.value)}
                                required
                                minLength={2}
                                maxLength={100}
                                autoComplete="name"
                                placeholder="Enter your full name"
                            />
                        </label>

                        <label>
                            Phone number
                            <input
                                type="tel"
                                value={phone}
                                onChange={(e) => setPhone(e.target.value)}
                                required
                                autoComplete="tel"
                                placeholder="+919876543210"
                            />
                            <small>
                                Include country code. Example: +919876543210
                            </small>
                        </label>

                        <label>
                            Password
                            <input
                                type="password"
                                value={password}
                                onChange={(e) => setPassword(e.target.value)}
                                required
                                minLength={10}
                                maxLength={128}
                                autoComplete="new-password"
                                placeholder="Minimum 10 characters"
                            />
                        </label>

                        <p className="mm-auth-sub">
                            Telegram verification is required.
                            Your phone number will not be shared with the bot.
                        </p>
                    </>
                )}

                {mode === "login" && (
                    <>
                        <label>
                            Phone number
                            <input
                                type="tel"
                                value={phone}
                                onChange={(e) => setPhone(e.target.value)}
                                required
                                autoComplete="username"
                                placeholder="+919876543210"
                            />
                        </label>

                        <label>
                            Password
                            <input
                                type="password"
                                value={password}
                                onChange={(e) => setPassword(e.target.value)}
                                required
                                autoComplete="current-password"
                                placeholder="Enter your password"
                            />
                        </label>
                    </>
                )}

                {mode === "verify" && (
                    <>
                        <p className="mm-auth-sub">
                            Step 1: Open the Telegram bot using the button below.
                            Press Start. Your 6-digit OTP will be sent to Telegram.
                        </p>

                        {telegramLink ? (
                            <a
                                className="mm-telegram-link"
                                href={telegramLink}
                                target="_blank"
                                rel="noopener noreferrer"
                            >
                                Open MarketMind AI Telegram Bot
                            </a>
                        ) : (
                            <p className="mm-auth-error">
                                Telegram registration link is missing. Please register again.
                            </p>
                        )}

                        <label>
                            Registered phone number
                            <input
                                type="tel"
                                value={phone}
                                readOnly
                            />
                        </label>

                        <label>
                            6-digit Telegram OTP
                            <input
                                type="text"
                                inputMode="numeric"
                                autoComplete="one-time-code"
                                value={otp}
                                onChange={(e) =>
                                    setOtp(
                                        e.target.value
                                            .replace(/\D/g, "")
                                            .slice(0, 6)
                                    )
                                }
                                required
                                pattern="[0-9]{6}"
                                maxLength={6}
                                placeholder="Enter Telegram OTP"
                            />
                        </label>

                        <p className="mm-auth-sub">
                            OTP expires after 10 minutes. You do not need to share your phone number with Telegram.
                        </p>
                    </>
                )}

                {error && (
                    <div className="mm-auth-error">
                        {error}
                    </div>
                )}

                {message && (
                    <div className="mm-auth-message">
                        {message}
                    </div>
                )}

                <button
                    className="mm-auth-submit"
                    type="submit"
                    disabled={busy}
                >
                    {busy
                        ? "Please wait…"
                        : mode === "register"
                            ? "Register"
                            : mode === "verify"
                                ? "Verify Telegram OTP"
                                : "Login"}
                </button>

                {mode !== "verify" ? (
                    <button
                        type="button"
                        className="mm-auth-link"
                        onClick={() =>
                            changeMode(
                                mode === "login" ? "register" : "login"
                            )
                        }
                    >
                        {mode === "login"
                            ? "New user? Create an account"
                            : "Already registered? Login"}
                    </button>
                ) : (
                    <button
                        type="button"
                        className="mm-auth-link"
                        onClick={() => {
                            setMode("register");
                            setOtp("");
                            setError("");
                            setMessage("");
                            setTelegramLink("");
                        }}
                    >
                        Back to registration
                    </button>
                )}
            </form>
        </div>
    );
}
