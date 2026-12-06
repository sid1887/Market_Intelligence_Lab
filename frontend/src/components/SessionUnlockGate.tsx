"use client";

import React, { useCallback, useEffect, useState } from "react";

type SessionStatus = "checking" | "authenticated" | "unauthenticated" | "unconfigured";

export default function SessionUnlockGate({ children }: { children: React.ReactNode }) {
  const [status, setStatus] = useState<SessionStatus>("checking");
  const [token, setToken] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const checkSession = useCallback(async () => {
    try {
      const res = await fetch("/api/auth/session", {
        method: "GET",
        credentials: "same-origin",
        cache: "no-store",
      });
      if (res.ok) {
        const data = (await res.json()) as { authenticated?: boolean };
        setStatus(data.authenticated ? "authenticated" : "unauthenticated");
        return;
      }
      if (res.status === 503) {
        setStatus("unconfigured");
        return;
      }
      setStatus("unauthenticated");
    } catch {
      setStatus("unauthenticated");
    }
  }, []);

  useEffect(() => {
    void checkSession();
  }, [checkSession]);

  const handleUnlock = async (e: React.FormEvent) => {
    e.preventDefault();
    const submitted = token.trim();
    // Clear input immediately so the token never lingers in component state
    setToken("");
    if (!submitted) {
      setError("Access token is required.");
      return;
    }
    setSubmitting(true);
    setError(null);
    try {
      const res = await fetch("/api/auth/session", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token: submitted }),
      });
      if (res.ok) {
        setStatus("authenticated");
        return;
      }
      if (res.status === 503) {
        setStatus("unconfigured");
        setError("Server access token (MIL_UI_ACCESS_TOKEN) is not configured.");
        return;
      }
      setError("Invalid access token.");
    } catch {
      setError("Unable to verify session. Please retry.");
    } finally {
      setSubmitting(false);
    }
  };

  const handleLogout = async () => {
    try {
      await fetch("/api/auth/session", {
        method: "DELETE",
        credentials: "same-origin",
      });
    } finally {
      setToken("");
      setError(null);
      setStatus("unauthenticated");
    }
  };

  if (status === "checking") {
    return (
      <div className="min-h-screen flex items-center justify-center bg-[#040609] text-slate-400 text-sm font-mono">
        Verifying terminal session…
      </div>
    );
  }

  if (status !== "authenticated") {
    return (
      <div className="min-h-screen flex items-center justify-center bg-[#040609] px-4">
        <form
          onSubmit={handleUnlock}
          className="w-full max-w-sm rounded-xl border border-slate-800 bg-slate-950/90 p-6 shadow-2xl space-y-4"
        >
          <div className="space-y-1">
            <h1 className="text-base font-semibold text-slate-100 tracking-tight">
              MIL Terminal Session Unlock
            </h1>
            <p className="text-xs text-slate-400">
              {status === "unconfigured"
                ? "MIL_UI_ACCESS_TOKEN is not configured on the BFF server."
                : "Enter your UI access token to establish an HttpOnly session cookie."}
            </p>
          </div>
          <div className="space-y-2">
            <label htmlFor="mil-session-token" className="block text-xs font-medium text-slate-300">
              Access Token
            </label>
            <input
              id="mil-session-token"
              type="password"
              autoComplete="current-password"
              value={token}
              onChange={(e) => setToken(e.target.value)}
              disabled={submitting || status === "unconfigured"}
              placeholder="Enter access token"
              className="w-full rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-sm text-slate-100 placeholder-slate-500 focus:border-cyan-500 focus:outline-none"
            />
          </div>
          {error && (
            <p role="alert" className="text-xs text-rose-400">
              {error}
            </p>
          )}
          <button
            type="submit"
            disabled={submitting || status === "unconfigured"}
            className="w-full rounded-lg bg-cyan-600 hover:bg-cyan-500 disabled:opacity-50 px-4 py-2 text-xs font-semibold text-white transition"
          >
            {submitting ? "Unlocking…" : "Unlock Session"}
          </button>
        </form>
      </div>
    );
  }

  return (
    <>
      {children}
      <button
        type="button"
        onClick={handleLogout}
        title="Lock session"
        aria-label="Lock session"
        className="fixed bottom-3 left-3 z-40 rounded-md border border-slate-800 bg-slate-950/85 px-2.5 py-1 text-[11px] font-mono text-slate-400 hover:text-slate-100 hover:border-slate-600 transition"
      >
        Lock Session
      </button>
    </>
  );
}
