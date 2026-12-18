
import {
    createContext,
    useContext,
    useEffect,
    useState,
} from "react";

import type {
    FormEvent,
    ReactNode,
} from "react";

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
    is_active?: boolean;
    created_at?: string | null;
};

type AuthResponse = {
    access_token: string;
    token_type?: string;
    user: User;
};

type AuthContextType = {
    user: User;
    token: string;
    openProfile: () => void;
    openChangePassword: () => void;
    closeAccountPage: () => void;
    logout: () => Promise<void>;
};

const AuthContext = createContext<AuthContextType | null>(null);

export function useAuth() {
    const context = useContext(AuthContext);

    if (!context) {
        throw new Error("useAuth must be used inside AuthGate.");
    }

    return context;
}

const TOKEN_KEY = "marketmind_access_token";
const USER_KEY = "marketmind_cached_user";

class ApiError extends Error {
    status: number;

    constructor(message: string, status: number) {
        super(message);
        this.name = "ApiError";
        this.status = status;
    }
}

function readCachedUser(accessToken: string): User | null {
    try {
        const raw = localStorage.getItem(USER_KEY);
        if (!raw) return null;

        const cached = JSON.parse(raw) as {
            access_token?: string;
            user?: User;
        };

        if (cached.access_token !== accessToken || !cached.user) {
            return null;
        }

        return cached.user;
    } catch {
        return null;
    }
}

type Page = "dashboard" | "profile" | "change-password";

type AuthMode = "login" | "register" | "verify" | "forgot";

async function api(
    path: string,
    body?: unknown,
    token?: string
) {
    const response = await fetch(apiUrl(path), {
        method: body !== undefined ? "POST" : "GET",
        headers: {
            "Content-Type": "application/json",
            ...(token ? { Authorization: `Bearer ${token}` } : {}),
        },
        ...(body !== undefined ? { body: JSON.stringify(body) } : {}),
    });

    const data = await response.json().catch(() => ({}));

    if (!response.ok) {
        let errorMessage = `Request failed (${response.status})`;

        if (Array.isArray(data.detail)) {
            errorMessage = data.detail
                .map((item: { loc?: unknown[]; msg?: string }) => {
                    const field = Array.isArray(item.loc)
                        ? item.loc.filter(Boolean).join(" → ")
                        : "Field";

                    return `${field}: ${item.msg || "Invalid value"}`;
                })
                .join("\n");
        } else if (typeof data.detail === "string") {
            errorMessage = data.detail;
        } else if (typeof data.message === "string") {
            errorMessage = data.message;
        }

        throw new ApiError(errorMessage, response.status);
    }

    return data;
}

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

function PasswordField({
    label,
    value,
    onChange,
    visible,
    onToggle,
    placeholder,
    autoComplete,
    minLength,
}: {
    label: string;
    value: string;
    onChange: (value: string) => void;
    visible: boolean;
    onToggle: () => void;
    placeholder: string;
    autoComplete: string;
    minLength?: number;
}) {
    return (
        <label className="mm-password-label">
            {label}

            <div className="mm-password-wrap">
                <input
                    type={visible ? "text" : "password"}
                    value={value}
                    onChange={(event) => onChange(event.target.value)}
                    required
                    minLength={minLength}
                    maxLength={128}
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

function formatDate(value?: string | null) {
    if (!value) return "Not available";

    const date = new Date(value);

    if (Number.isNaN(date.getTime())) {
        return "Not available";
    }

    return date.toLocaleDateString("en-IN", {
        day: "2-digit",
        month: "short",
        year: "numeric",
    });
}

export default function AuthGate({
    children,
}: {
    children: ReactNode;
}) {
    const [mode, setMode] = useState<AuthMode>("login");

    const [name, setName] = useState("");
    const [phone, setPhone] = useState("+91");
    const [password, setPassword] = useState("");
    const [otp, setOtp] = useState("");
    const [telegramLink, setTelegramLink] = useState("");

    const [token, setToken] = useState(
        () => localStorage.getItem(TOKEN_KEY) || ""
    );

    // Restore the last known user immediately while the server is checked.
    // The cached user is accepted only when it belongs to this exact token.
    const [user, setUser] = useState<User | null>(
        () => {
            const savedToken = localStorage.getItem(TOKEN_KEY) || "";
            return savedToken ? readCachedUser(savedToken) : null;
        }
    );
    const [sessionChecking, setSessionChecking] = useState(
        () => Boolean(
            localStorage.getItem(TOKEN_KEY) &&
            !readCachedUser(localStorage.getItem(TOKEN_KEY) || "")
        )
    );
    const [sessionError, setSessionError] = useState("");
    const [sessionRetry, setSessionRetry] = useState(0);
    const [page, setPage] = useState<Page>("dashboard");

    const [busy, setBusy] = useState(false);
    const [error, setError] = useState("");
    const [message, setMessage] = useState("");

    const [showPassword, setShowPassword] = useState(false);

    // Change password
    const [currentPassword, setCurrentPassword] = useState("");
    const [newPassword, setNewPassword] = useState("");
    const [confirmPassword, setConfirmPassword] = useState("");

    const [showCurrentPassword, setShowCurrentPassword] = useState(false);
    const [showNewPassword, setShowNewPassword] = useState(false);
    const [showConfirmPassword, setShowConfirmPassword] = useState(false);

    // Forgot password
    const [resetPhone, setResetPhone] = useState("+91");
    const [resetOtp, setResetOtp] = useState("");
    const [resetNewPassword, setResetNewPassword] = useState("");
    const [resetConfirmPassword, setResetConfirmPassword] = useState("");
    const [resetOtpRequested, setResetOtpRequested] = useState(false);

    const [showResetPassword, setShowResetPassword] = useState(false);
    const [showResetConfirmPassword, setShowResetConfirmPassword] = useState(false);

    // Restore and validate the session.
    // A temporary 503/network failure must never erase a valid stored token.
    useEffect(() => {
        if (!token) {
            setUser(null);
            setSessionChecking(false);
            setSessionError("");
            return;
        }

        let cancelled = false;

        setSessionChecking(true);
        setSessionError("");

        api("/api/auth/me", undefined, token)
            .then((data) => {
                if (!cancelled) {
                    setUser(data.user);
                    localStorage.setItem(
                        USER_KEY,
                        JSON.stringify({
                            access_token: token,
                            user: data.user,
                        })
                    );
                    setSessionError("");
                }
            })
            .catch((exception: unknown) => {
                if (cancelled) return;

                // Only an explicit authentication rejection means that the
                // token is invalid/expired. 503, 5xx and network errors retain it.
                const status =
                    exception instanceof ApiError ? exception.status : 0;

                if (status === 401 || status === 403) {
                    localStorage.removeItem(TOKEN_KEY);
                    localStorage.removeItem(USER_KEY);
                    setToken("");
                    setUser(null);
                    setSessionError("");
                } else {
                    setSessionError(
                        "Server is temporarily unavailable. Your login is being kept. Please retry."
                    );
                }
            })
            .finally(() => {
                if (!cancelled) {
                    setSessionChecking(false);
                }
            });

        return () => {
            cancelled = true;
        };
    }, [token, sessionRetry]);

    const saveSession = (data: AuthResponse) => {
        localStorage.setItem(TOKEN_KEY, data.access_token);
        localStorage.setItem(
            USER_KEY,
            JSON.stringify({
                access_token: data.access_token,
                user: data.user,
            })
        );
        setToken(data.access_token);
        setUser(data.user);
        setSessionError("");
        setPage("dashboard");
        setMode("login");
        setError("");
        setMessage("");
    };

    const clearPasswordFields = () => {
        setCurrentPassword("");
        setNewPassword("");
        setConfirmPassword("");

        setShowCurrentPassword(false);
        setShowNewPassword(false);
        setShowConfirmPassword(false);
    };

    const clearResetFields = () => {
        setResetOtp("");
        setResetNewPassword("");
        setResetConfirmPassword("");
        setResetOtpRequested(false);
        setShowResetPassword(false);
        setShowResetConfirmPassword(false);
    };

    const openProfile = () => {
        setError("");
        setMessage("");
        setPage("profile");
    };

    const openChangePassword = () => {
        clearPasswordFields();
        setError("");
        setMessage("");
        setPage("change-password");
    };

    const closeAccountPage = () => {
        clearPasswordFields();
        setError("");
        setMessage("");
        setPage("dashboard");
    };

    const logout = async () => {
        try {
            await api("/api/auth/logout", {}, token);
        } catch {
            // Local logout continues if the server is unavailable.
        }

        localStorage.removeItem(TOKEN_KEY);
        localStorage.removeItem(USER_KEY);

        setToken("");
        setUser(null);
        setPage("dashboard");
        setMode("login");

        setPassword("");
        setShowPassword(false);

        clearPasswordFields();
        clearResetFields();

        setError("");
        setMessage("");
    };

    // Registration, verification and login
    const submitAuth = async (event: FormEvent<HTMLFormElement>) => {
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
            } else if (mode === "login") {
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
        } catch (exception) {
            setError(
                exception instanceof Error
                    ? exception.message
                    : "Something went wrong. Please try again."
            );
        } finally {
            setBusy(false);
        }
    };

    // Change password
    const submitChangePassword = async (
        event: FormEvent<HTMLFormElement>
    ) => {
        event.preventDefault();

        setError("");
        setMessage("");

        if (newPassword.length < 8) {
            setError("New password must contain at least 8 characters.");
            return;
        }

        if (newPassword !== confirmPassword) {
            setError("New password and confirm password do not match.");
            return;
        }

        if (newPassword === currentPassword) {
            setError(
                "New password must be different from your current password."
            );
            return;
        }

        setBusy(true);

        try {
            await api(
                "/api/auth/change-password",
                {
                    current_password: currentPassword,
                    new_password: newPassword,
                },
                token
            );

            clearPasswordFields();
            setMessage("Your password has been changed successfully.");
        } catch (exception) {
            setError(
                exception instanceof Error
                    ? exception.message
                    : "Unable to change password."
            );
        } finally {
            setBusy(false);
        }
    };

    // Request or resend Telegram reset OTP
    const requestResetOtp = async () => {
        setError("");
        setMessage("");

        const cleanPhone = resetPhone.trim().replace(/[\s-]/g, "");

        if (!/^\+[1-9]\d{7,14}$/.test(cleanPhone)) {
            setError(
                "Enter your registered phone number with country code."
            );
            return;
        }

        setBusy(true);

        try {
            const data = await api(
                "/api/auth/forgot-password/request",
                { phone: cleanPhone }
            );

            setResetPhone(cleanPhone);
            setResetOtpRequested(true);

            setMessage(
                data.message ||
                "If this account has a linked Telegram account, a reset OTP has been sent there."
            );
        } catch (exception) {
            setError(
                exception instanceof Error
                    ? exception.message
                    : "Unable to send Telegram OTP. Please try again."
            );
        } finally {
            setBusy(false);
        }
    };

    const handleSendResetOtp = (
        event: FormEvent<HTMLFormElement>
    ) => {
        event.preventDefault();
        void requestResetOtp();
    };

    // Reset password
    const submitResetPassword = async (
        event: FormEvent<HTMLFormElement>
    ) => {
        event.preventDefault();

        setError("");
        setMessage("");

        if (!/^\d{6}$/.test(resetOtp)) {
            setError("Enter the 6-digit Telegram OTP.");
            return;
        }

        if (resetNewPassword.length < 8) {
            setError("New password must contain at least 8 characters.");
            return;
        }

        if (resetNewPassword !== resetConfirmPassword) {
            setError("New password and confirm password do not match.");
            return;
        }

        setBusy(true);

        try {
            const cleanPhone = resetPhone.trim().replace(/[\s-]/g, "");

            const data = await api(
                "/api/auth/forgot-password/reset",
                {
                    phone: cleanPhone,
                    otp: resetOtp,
                    new_password: resetNewPassword,
                }
            );

            clearResetFields();

            setPhone(cleanPhone);
            setPassword("");
            setMode("login");

            setMessage(
                data.message ||
                "Password reset successfully. Please log in."
            );
        } catch (exception) {
            setError(
                exception instanceof Error
                    ? exception.message
                    : "Unable to reset password."
            );
        } finally {
            setBusy(false);
        }
    };

    const changeMode = (nextMode: AuthMode) => {
        setMode(nextMode);
        setError("");
        setMessage("");
        setPassword("");
        setShowPassword(false);
        setOtp("");
        setTelegramLink("");
        clearResetFields();
    };

    // No cached profile is available yet. Keep the token and offer retry
    // instead of sending the user to the login screen on temporary API errors.
    if (token && !user) {
        return (
            <div className="mm-auth-loading">
                {sessionChecking ? (
                    "Checking your session…"
                ) : (
                    <>
                        <p>
                            {sessionError ||
                                "Unable to verify your session right now."}
                        </p>
                        <button
                            type="button"
                            className="mm-auth-submit"
                            onClick={() => {
                                setSessionError("");
                                setSessionChecking(true);
                                setSessionRetry((value) => value + 1);
                            }}
                        >
                            Retry
                        </button>
                        <button
                            type="button"
                            className="mm-auth-link"
                            onClick={() => void logout()}
                        >
                            Logout
                        </button>
                    </>
                )}
            </div>
        );
    }

    // Authenticated account pages
    if (token && user) {
        const contextValue: AuthContextType = {
            user,
            token,
            openProfile,
            openChangePassword,
            closeAccountPage,
            logout,
        };

        return (
            <AuthContext.Provider value={contextValue}>
                {page === "dashboard" ? (
                    children
                ) : (
                    <div className="mm-auth-shell mm-account-shell">
                        <div className="mm-auth-card mm-account-card">
                            <div className="mm-auth-brand">
                                ◈ MarketMind AI
                            </div>

                            {page === "profile" && (
                                <>
                                    <div className="mm-account-heading">
                                        <h1>My Profile</h1>
                                        <p>
                                            Your MarketMind AI account information
                                        </p>
                                    </div>

                                    <div className="mm-profile-avatar">
                                        {user.full_name.trim().charAt(0).toUpperCase()}
                                    </div>

                                    <div className="mm-profile-details">
                                        <div className="mm-profile-row">
                                            <span>Full Name</span>
                                            <strong>{user.full_name}</strong>
                                        </div>

                                        <div className="mm-profile-row">
                                            <span>Phone Number</span>
                                            <strong>{user.phone}</strong>
                                        </div>

                                        <div className="mm-profile-row">
                                            <span>Telegram Verification</span>
                                            <strong className={
                                                user.telegram_verified
                                                    ? "mm-status-success"
                                                    : "mm-status-danger"
                                            }>
                                                {user.telegram_verified
                                                    ? "Verified"
                                                    : "Not verified"}
                                            </strong>
                                        </div>

                                        <div className="mm-profile-row">
                                            <span>Account Status</span>
                                            <strong className={
                                                user.is_active === false
                                                    ? "mm-status-danger"
                                                    : "mm-status-success"
                                            }>
                                                {user.is_active === false
                                                    ? "Inactive"
                                                    : "Active"}
                                            </strong>
                                        </div>

                                        <div className="mm-profile-row">
                                            <span>Registration Date</span>
                                            <strong>{formatDate(user.created_at)}</strong>
                                        </div>
                                    </div>

                                    <button
                                        type="button"
                                        className="mm-auth-submit"
                                        onClick={closeAccountPage}
                                    >
                                        Back to Dashboard
                                    </button>

                                    <button
                                        type="button"
                                        className="mm-auth-link"
                                        onClick={openChangePassword}
                                    >
                                        Change Password
                                    </button>
                                </>
                            )}

                            {page === "change-password" && (
                                <>
                                    <div className="mm-account-heading">
                                        <h1>Change Password</h1>
                                        <p>
                                            Update your MarketMind AI account password
                                        </p>
                                    </div>

                                    <form
                                        className="mm-account-form"
                                        onSubmit={submitChangePassword}
                                    >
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
                                            placeholder="Minimum 8 characters"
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

                                        {message && (
                                            <div className="mm-auth-message">
                                                {message}
                                            </div>
                                        )}

                                        <button
                                            type="submit"
                                            className="mm-auth-submit"
                                            disabled={busy}
                                        >
                                            {busy ? "Updating..." : "Update Password"}
                                        </button>

                                        <button
                                            type="button"
                                            className="mm-auth-link"
                                            onClick={closeAccountPage}
                                            disabled={busy}
                                        >
                                            Back to Dashboard
                                        </button>
                                    </form>
                                </>
                            )}

                            {page === "profile" && error && (
                                <div className="mm-auth-error">{error}</div>
                            )}
                        </div>
                    </div>
                )}
            </AuthContext.Provider>
        );
    }

    // Forgot password page
    if (mode === "forgot") {
        return (
            <div className="mm-auth-shell">
                <form
                    className="mm-auth-card"
                    onSubmit={
                        resetOtpRequested
                            ? submitResetPassword
                            : handleSendResetOtp
                    }
                >
                    <div className="mm-auth-brand">
                        ◈ MarketMind AI
                    </div>

                    <h1>Forgot Password</h1>

                    <p className="mm-auth-sub">
                        Reset your password using the Telegram account
                        linked during registration.
                    </p>

                    <p className="mm-auth-sub">
                        If this account has a linked Telegram account,
                        a password reset OTP will be sent there.
                    </p>

                    {!resetOtpRequested ? (
                        <>
                            <label>
                                Registered phone number
                                <input
                                    type="tel"
                                    value={resetPhone}
                                    onChange={(event) =>
                                        setResetPhone(event.target.value)
                                    }
                                    required
                                    autoComplete="tel"
                                    placeholder="+919876543210"
                                />
                            </label>

                            <p className="mm-auth-sub">
                                Your phone number is used only to find your
                                account. It is not sent to Telegram.
                            </p>

                            {error && (
                                <div className="mm-auth-error">{error}</div>
                            )}

                            {message && (
                                <div className="mm-auth-message">{message}</div>
                            )}

                            <button
                                type="submit"
                                className="mm-auth-submit"
                                disabled={busy}
                            >
                                {busy ? "Sending Telegram OTP..." : "Send Telegram OTP"}
                            </button>
                        </>
                    ) : (
                        <>
                            <div className="mm-auth-message">
                                {message || "Check your linked Telegram account for the OTP."}
                            </div>

                            <label>
                                Registered phone number
                                <input
                                    type="tel"
                                    value={resetPhone}
                                    readOnly
                                />
                            </label>

                            <label>
                                6-digit Telegram OTP
                                <input
                                    type="text"
                                    inputMode="numeric"
                                    autoComplete="one-time-code"
                                    value={resetOtp}
                                    onChange={(event) =>
                                        setResetOtp(
                                            event.target.value
                                                .replace(/\D/g, "")
                                                .slice(0, 6)
                                        )
                                    }
                                    required
                                    maxLength={6}
                                    pattern="[0-9]{6}"
                                    placeholder="Enter Telegram OTP"
                                />
                            </label>

                            <PasswordField
                                label="New Password"
                                value={resetNewPassword}
                                onChange={setResetNewPassword}
                                visible={showResetPassword}
                                onToggle={() =>
                                    setShowResetPassword((v) => !v)
                                }
                                placeholder="Minimum 8 characters"
                                autoComplete="new-password"
                                minLength={8}
                            />

                            <PasswordField
                                label="Confirm New Password"
                                value={resetConfirmPassword}
                                onChange={setResetConfirmPassword}
                                visible={showResetConfirmPassword}
                                onToggle={() =>
                                    setShowResetConfirmPassword((v) => !v)
                                }
                                placeholder="Confirm new password"
                                autoComplete="new-password"
                                minLength={8}
                            />

                            <p className="mm-password-hint">
                                OTP expires after 10 minutes.
                            </p>

                            {error && (
                                <div className="mm-auth-error">{error}</div>
                            )}

                            <button
                                type="submit"
                                className="mm-auth-submit"
                                disabled={busy}
                            >
                                {busy ? "Resetting..." : "Reset Password"}
                            </button>

                            <button
                                type="button"
                                className="mm-auth-link"
                                disabled={busy}
                                onClick={() => void requestResetOtp()}
                            >
                                Resend Telegram OTP
                            </button>
                        </>
                    )}

                    <button
                        type="button"
                        className="mm-auth-link"
                        disabled={busy}
                        onClick={() => {
                            changeMode("login");
                            setPhone(resetPhone);
                        }}
                    >
                        Back to Login
                    </button>
                </form>
            </div>
        );
    }

    // Login, registration and Telegram verification
    return (
        <div className="mm-auth-shell">
            <form className="mm-auth-card" onSubmit={submitAuth}>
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
                                onChange={(event) => setName(event.target.value)}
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
                                onChange={(event) => setPhone(event.target.value)}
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
                            onToggle={() => setShowPassword((v) => !v)}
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
                                onChange={(event) => setPhone(event.target.value)}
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
                            onToggle={() => setShowPassword((v) => !v)}
                            placeholder="Enter your password"
                            autoComplete="current-password"
                        />

                        <button
                            type="button"
                            className="mm-forgot-link"
                            onClick={() => {
                                setResetPhone(phone || "+91");
                                clearResetFields();
                                setError("");
                                setMessage("");
                                setMode("forgot");
                            }}
                        >
                            Forgot Password?
                        </button>
                    </>
                )}

                {mode === "verify" && (
                    <>
                        <p className="mm-auth-sub">
                            Open the Telegram bot using the button below.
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
                                Telegram registration link is missing.
                                Please register again.
                            </p>
                        )}

                        <label>
                            Registered phone number
                            <input type="tel" value={phone} readOnly />
                        </label>

                        <label>
                            6-digit Telegram OTP
                            <input
                                type="text"
                                inputMode="numeric"
                                autoComplete="one-time-code"
                                value={otp}
                                onChange={(event) =>
                                    setOtp(
                                        event.target.value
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
                            OTP expires after 10 minutes.
                        </p>
                    </>
                )}

                {error && (
                    <div className="mm-auth-error">{error}</div>
                )}

                {message && (
                    <div className="mm-auth-message">{message}</div>
                )}

                <button
                    className="mm-auth-submit"
                    type="submit"
                    disabled={busy}
                >
                    {busy
                        ? "Please wait..."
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
                            changeMode(mode === "login" ? "register" : "login")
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
