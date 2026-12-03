
import { useEffect, useState } from "react";
import type { FormEvent, ReactNode } from "react";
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

// Reusable password visibility button
function PasswordVisibility({
    visible,
    onClick,
}: {
    visible: boolean;
    onClick: () => void;
}) {
    return (
        <button
            type="button"
            className="mm-password-toggle"
            onClick={onClick}
            aria-label={visible ? "Hide password" : "Show password"}
            title={visible ? "Hide password" : "Show password"}
        >
            {visible ? (
                // Eye-off icon
                <svg
                    viewBox="0 0 24 24"
                    width="19"
                    height="19"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="1.8"
                    strokeLinecap="round"
                    strokeLinejoin="round"
                    aria-hidden="true"
                >
                    <path d="M3 3l18 18" />
                    <path d="M10.6 10.6a2 2 0 0 0 2.8 2.8" />
                    <path d="M9.9 5.2A10.8 10.8 0 0 1 12 5c5 0 8.5 4.5 9.5 7-.4 1-1.2 2.1-2.2 3.1" />
                    <path d="M6.2 6.2C3.8 7.7 2.5 10 2.5 12c1 2.5 4.5 7 9.5 7 1.2 0 2.3-.2 3.3-.7" />
                </svg>
            ) : (
                // Eye icon
                <svg
                    viewBox="0 0 24 24"
                    width="19"
                    height="19"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="1.8"
                    strokeLinecap="round"
                    strokeLinejoin="round"
                    aria-hidden="true"
                >
                    <path d="M2.5 12s3.5-7 9.5-7 9.5 7 9.5 7-3.5 7-9.5 7-9.5-7-9.5-7Z" />
                    <circle cx="12" cy="12" r="3" />
                </svg>
            )}
        </button>
    );
}

// Reusable password input
function PasswordField({
    label,
    value,
    onChange,
    visible,
    onToggle,
    placeholder,
    autoComplete,
    required = true,
    minLength,
    maxLength = 128,
}: {
    label: string;
    value: string;
    onChange: (value: string) => void;
    visible: boolean;
    onToggle: () => void;
    placeholder: string;
    autoComplete: string;
    required?: boolean;
    minLength?: number;
    maxLength?: number;
}) {
    return (
        <label className="mm-password-label">
            {label}

            <div className="mm-password-wrap">
                <input
                    type={visible ? "text" : "password"}
                    value={value}
                    onChange={(e) => onChange(e.target.value)}
                    required={required}
                    minLength={minLength}
                    maxLength={maxLength}
                    autoComplete={autoComplete}
                    placeholder={placeholder}
                />

                <PasswordVisibility
                    visible={visible}
                    onClick={onToggle}
                />
            </div>
        </label>
    );
}

export default function AuthGate({
    children,
}: {
    children: ReactNode;
}) {
    const [mode, setMode] = useState<
        "login" | "register" | "verify"
    >("login");

    const [name, setName] = useState("");
    const [phone, setPhone] = useState("+91");
    const [password, setPassword] = useState("");
    const [otp, setOtp] = useState("");
    const [telegramLink, setTelegramLink] = useState("");

    // Password visibility
    const [showPassword, setShowPassword] = useState(false);

    // Change password
    const [showChangePassword, setShowChangePassword] = useState(false);
    const [currentPassword, setCurrentPassword] = useState("");
    const [newPassword, setNewPassword] = useState("");
    const [confirmPassword, setConfirmPassword] = useState("");

    const [showCurrentPassword, setShowCurrentPassword] = useState(false);
    const [showNewPassword, setShowNewPassword] = useState(false);
    const [showConfirmPassword, setShowConfirmPassword] = useState(false);

    const [token, setToken] = useState(
        () => localStorage.getItem(TOKEN_KEY) || ""
    );

    const [user, setUser] = useState<User | null>(null);
    const [busy, setBusy] = useState(false);
    const [passwordBusy, setPasswordBusy] = useState(false);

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

    // Register / Login / Telegram verification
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

                if (password.length < 8) {
                    throw new Error(
                        "Password must contain at least 8 characters."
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
                setPassword("");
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

    // Change password
    const changePassword = async (
        event: FormEvent<HTMLFormElement>
    ) => {
        event.preventDefault();

        setError("");
        setMessage("");

        if (newPassword.length < 8) {
            setError("New password must contain at least 8 characters.");
            return;
        }

        if (newPassword.length > 128) {
            setError("Password cannot exceed 128 characters.");
            return;
        }

        if (newPassword !== confirmPassword) {
            setError("New password and confirm password do not match.");
            return;
        }

        if (currentPassword === newPassword) {
            setError(
                "New password must be different from your current password."
            );
            return;
        }

        setPasswordBusy(true);

        try {
            await api(
                "/api/auth/change-password",
                {
                    current_password: currentPassword,
                    new_password: newPassword,
                },
                token
            );

            setCurrentPassword("");
            setNewPassword("");
            setConfirmPassword("");

            setShowCurrentPassword(false);
            setShowNewPassword(false);
            setShowConfirmPassword(false);

            setShowChangePassword(false);

            setMessage("Your password has been changed successfully.");
        } catch (e) {
            setError(
                e instanceof Error
                    ? e.message
                    : "Unable to change password. Please try again."
            );
        } finally {
            setPasswordBusy(false);
        }
    };

    const closeChangePassword = () => {
        setShowChangePassword(false);

        setCurrentPassword("");
        setNewPassword("");
        setConfirmPassword("");

        setShowCurrentPassword(false);
        setShowNewPassword(false);
        setShowConfirmPassword(false);

        setError("");
        setMessage("");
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
        setShowPassword(false);
        setShowChangePassword(false);
        setMode("login");
        setError("");
        setMessage("");
    };

    const changeMode = (nextMode: "login" | "register") => {
        setMode(nextMode);
        setError("");
        setMessage("");
        setPassword("");
        setShowPassword(false);
        setOtp("");
        setTelegramLink("");
    };

    // Logged-in dashboard
    if (token && user) {
        return (
            <>
                {children}

                <div className="mm-user-actions">
                    <button
                        className="mm-change-password-btn"
                        type="button"
                        onClick={() => {
                            setError("");
                            setMessage("");
                            setShowChangePassword(true);
                        }}
                    >
                        <svg
                            viewBox="0 0 24 24"
                            width="15"
                            height="15"
                            fill="none"
                            stroke="currentColor"
                            strokeWidth="2"
                            strokeLinecap="round"
                            strokeLinejoin="round"
                            aria-hidden="true"
                        >
                            <rect x="3" y="11" width="18" height="11" rx="2" />
                            <path d="M7 11V7a5 5 0 0 1 10 0v4" />
                        </svg>
                        Change Password
                    </button>

                    <button
                        className="mm-logout"
                        onClick={logout}
                        type="button"
                    >
                        Logout · {user.full_name}
                    </button>
                </div>

                {message && (
                    <div className="mm-password-toast">
                        {message}
                        <button
                            type="button"
                            onClick={() => setMessage("")}
                            aria-label="Close message"
                        >
                            ×
                        </button>
                    </div>
                )}

                {showChangePassword && (
                    <div className="mm-password-overlay">
                        <form
                            className="mm-password-modal"
                            onSubmit={changePassword}
                        >
                            <div className="mm-password-modal-header">
                                <div>
                                    <h2>Change Password</h2>
                                    <p>
                                        Update your MarketMind AI account password.
                                    </p>
                                </div>

                                <button
                                    type="button"
                                    className="mm-password-close"
                                    onClick={closeChangePassword}
                                    aria-label="Close"
                                >
                                    ×
                                </button>
                            </div>

                            <PasswordField
                                label="Current Password"
                                value={currentPassword}
                                onChange={setCurrentPassword}
                                visible={showCurrentPassword}
                                onToggle={() =>
                                    setShowCurrentPassword((v) => !v)
                                }
                                placeholder="Enter current password"
                                autoComplete="current-password"
                            />

                            <PasswordField
                                label="New Password"
                                value={newPassword}
                                onChange={setNewPassword}
                                visible={showNewPassword}
                                onToggle={() =>
                                    setShowNewPassword((v) => !v)
                                }
                                placeholder="Enter new password"
                                autoComplete="new-password"
                                minLength={8}
                            />

                            <PasswordField
                                label="Confirm New Password"
                                value={confirmPassword}
                                onChange={setConfirmPassword}
                                visible={showConfirmPassword}
                                onToggle={() =>
                                    setShowConfirmPassword((v) => !v)
                                }
                                placeholder="Confirm new password"
                                autoComplete="new-password"
                                minLength={8}
                            />

                            <p className="mm-password-hint">
                                Password must contain at least 8 characters.
                            </p>

                            {error && (
                                <div className="mm-auth-error">
                                    {error}
                                </div>
                            )}

                            <div className="mm-password-modal-actions">
                                <button
                                    type="button"
                                    className="mm-password-cancel"
                                    onClick={closeChangePassword}
                                    disabled={passwordBusy}
                                >
                                    Cancel
                                </button>

                                <button
                                    type="submit"
                                    className="mm-auth-submit"
                                    disabled={passwordBusy}
                                >
                                    {passwordBusy
                                        ? "Updating..."
                                        : "Update Password"}
                                </button>
                            </div>
                        </form>
                    </div>
                )}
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

    // Login / Register / Telegram verification screen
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

                        <PasswordField
                            label="Password"
                            value={password}
                            onChange={setPassword}
                            visible={showPassword}
                            onToggle={() =>
                                setShowPassword((v) => !v)
                            }
                            placeholder="Minimum 8 characters"
                            autoComplete="new-password"
                            minLength={8}
                        />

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

                        <PasswordField
                            label="Password"
                            value={password}
                            onChange={setPassword}
                            visible={showPassword}
                            onToggle={() =>
                                setShowPassword((v) => !v)
                            }
                            placeholder="Enter your password"
                            autoComplete="current-password"
                        />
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
                            setPassword("");
                            setShowPassword(false);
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
