"use client";

import React, { useState, useEffect, useRef, useCallback } from "react";
import { Zap, Loader2, CheckCircle2, AlertCircle } from "lucide-react";
import {
  triggerSystemIngest,
  fetchIngestStatus,
  IngestStatusResponse,
  IngestLifecycleStatus,
  TERMINAL_INGEST_STATUSES,
} from "@/lib/api";
import { cn } from "@/lib/utils";

const MAX_POLL_ELAPSED_MS = 120_000;
const MAX_CONSECUTIVE_POLL_ERRORS = 5;

interface IngestStatusButtonProps {
  compact?: boolean;
  className?: string;
}

export default function IngestStatusButton({
  compact = false,
  className = "",
}: IngestStatusButtonProps) {
  const [status, setStatus] = useState<IngestLifecycleStatus>("idle");
  const [statusMessage, setStatusMessage] = useState<string>("");
  const [statusStage, setStatusStage] = useState<string>("");
  const [exchangeOfficialReady, setExchangeOfficialReady] = useState<boolean>(false);
  const [progress, setProgress] = useState(0);
  const [total, setTotal] = useState(0);
  const [currentBatch, setCurrentBatch] = useState(0);
  const [totalBatches, setTotalBatches] = useState(0);
  const [isSubmitting, setIsSubmitting] = useState(false);
  const pollTimerRef = useRef<NodeJS.Timeout | null>(null);
  const revertTimerRef = useRef<NodeJS.Timeout | null>(null);

  const stopPolling = useCallback(() => {
    if (pollTimerRef.current) {
      clearInterval(pollTimerRef.current);
      pollTimerRef.current = null;
    }
  }, []);

  const applyTerminalStatus = useCallback(
    (data: IngestStatusResponse) => {
      setStatus(data.status);
      setStatusMessage(data.message || "");
      setStatusStage(data.stage || "");
      setExchangeOfficialReady(Boolean(data.exchange_official_ready));
      setProgress(data.progress ?? data.total ?? 0);
      setTotal(data.total ?? 0);
      stopPolling();

      const hasPersistedData =
        (data.status === "completed" && data.stage !== "DISPATCH_ACCEPTED" && data.stage !== "DISPATCHED_TO_GITHUB_ACTIONS") ||
        ((data.status === "partial" || data.status === "incomplete") && (data.bars_inserted || 0) > 0);
      if (hasPersistedData && typeof window !== "undefined") {
        window.dispatchEvent(new CustomEvent("mil:screener-refresh"));
        window.dispatchEvent(new CustomEvent("mil:tearsheet-refresh"));
      }
      if (revertTimerRef.current) clearTimeout(revertTimerRef.current);
      revertTimerRef.current = setTimeout(() => {
        setStatus("idle");
        setStatusMessage("");
        setStatusStage("");
        setExchangeOfficialReady(false);
      }, 6000);
    },
    [stopPolling]
  );

  const startPolling = useCallback(() => {
    stopPolling();
    const startedAt = Date.now();
    let consecutiveErrors = 0;

    const failPolling = (message: string) => {
      stopPolling();
      setStatus("error");
      setStatusStage("POLL_FAILED");
      setStatusMessage(message);
      if (typeof window !== "undefined") {
        window.dispatchEvent(
          new CustomEvent("mil:ingest-progress", {
            detail: { status: "error", stage: "POLL_FAILED", message },
          })
        );
      }
      if (revertTimerRef.current) clearTimeout(revertTimerRef.current);
      revertTimerRef.current = setTimeout(() => {
        setStatus("idle");
        setStatusMessage("");
        setStatusStage("");
        setExchangeOfficialReady(false);
      }, 6000);
    };

    pollTimerRef.current = setInterval(async () => {
      if (Date.now() - startedAt > MAX_POLL_ELAPSED_MS) {
        failPolling("Ingestion status polling timed out after 120s. Please retry or refresh.");
        return;
      }
      try {
        const data: IngestStatusResponse = await fetchIngestStatus();
        consecutiveErrors = 0;
        if (typeof window !== "undefined") {
          window.dispatchEvent(new CustomEvent("mil:ingest-progress", { detail: data }));
        }

        if (data.status === "running") {
          setStatus("running");
          setStatusMessage(data.message || "");
          setStatusStage(data.stage || "");
          setProgress(data.progress || 0);
          setTotal(data.total || 35);
          setCurrentBatch(data.current_batch || 1);
          setTotalBatches(data.total_batches || 4);
        } else if (TERMINAL_INGEST_STATUSES.has(data.status)) {
          applyTerminalStatus(data);
        }
      } catch (err) {
        consecutiveErrors += 1;
        console.warn("[IngestStatusButton] Poll error:", err);
        if (consecutiveErrors >= MAX_CONSECUTIVE_POLL_ERRORS) {
          failPolling("Ingestion status polling failed repeatedly. Check backend connection.");
        }
      }
    }, 2000);
  }, [applyTerminalStatus, stopPolling]);

  // Initial check on mount in case an ingest is already running in background
  useEffect(() => {
    fetchIngestStatus()
      .then((data) => {
        if (data.status === "running") {
          setStatus("running");
          setProgress(data.progress || 0);
          setTotal(data.total || 1143);
          setCurrentBatch(data.current_batch || 1);
          setTotalBatches(data.total_batches || 8);
          startPolling();
        }
      })
      .catch(() => {});

    return () => {
      stopPolling();
      if (revertTimerRef.current) clearTimeout(revertTimerRef.current);
    };
  }, [startPolling, stopPolling]);

  const handleClick = async () => {
    if (isSubmitting || status === "running") return;
    setIsSubmitting(true);
    try {
      await triggerSystemIngest();
      setStatus("running");
      setProgress(0);
      setTotal(1143);
      setCurrentBatch(1);
      setTotalBatches(8);
      startPolling();
    } catch (err) {
      console.error("[IngestStatusButton] Ingest dispatch failed:", err);
      setStatus("error");
      if (revertTimerRef.current) clearTimeout(revertTimerRef.current);
      revertTimerRef.current = setTimeout(() => {
        setStatus("idle");
      }, 5000);
    } finally {
      setIsSubmitting(false);
    }
  };

  const isRunning = isSubmitting || status === "running";
  const isWarningTerminal = status === "partial" || status === "incomplete";
  const isErrorTerminal = status === "failed" || status === "error";
  const isDispatchedOnly =
    status === "dispatched" ||
    (status === "completed" &&
      (statusStage === "DISPATCH_ACCEPTED" || statusStage === "DISPATCHED_TO_GITHUB_ACTIONS"));
  const isProvisionalVendorSync =
    status === "completed" && !isDispatchedOnly && !exchangeOfficialReady;

  const resolvedTitle = isRunning
    ? `Syncing ${progress}/${total || 35} (Batch ${currentBatch}/${totalBatches || 4})`
    : statusMessage
    ? statusMessage
    : status === "completed"
    ? isDispatchedOnly
      ? "Workflow Dispatch Accepted (Async)"
      : isProvisionalVendorSync
      ? "Provisional Vendor Sync Completed (Exchange-Official EOD Pending)"
      : "Exchange-Official Cloud DB Synced"
    : "Execute Universal Dynamic Ingestion";

  if (compact) {
    return (
      <button
        onClick={handleClick}
        disabled={isRunning}
        title={resolvedTitle}
        className={cn(
          "flex flex-col items-center justify-center py-1 px-3 rounded-lg text-[10px] font-mono transition-colors",
          isRunning
            ? "text-cyan-300 font-bold"
            : isDispatchedOnly
            ? "text-cyan-300 font-bold"
            : status === "completed"
            ? "text-emerald-400 font-bold"
            : isWarningTerminal
            ? "text-amber-400 font-bold"
            : isErrorTerminal
            ? "text-rose-400 font-bold"
            : "text-emerald-400 hover:text-emerald-300",
          className
        )}
      >
        {isSubmitting ? (
          <Loader2 className="w-4 h-4 mb-0.5 animate-spin text-cyan-400" />
        ) : status === "running" ? (
          <Loader2 className="w-4 h-4 mb-0.5 animate-spin text-cyan-400" />
        ) : status === "completed" || isDispatchedOnly ? (
          <CheckCircle2 className={cn("w-4 h-4 mb-0.5", isDispatchedOnly ? "text-cyan-400" : "text-emerald-400")} />
        ) : isWarningTerminal ? (
          <AlertCircle className="w-4 h-4 mb-0.5 text-amber-400" />
        ) : isErrorTerminal ? (
          <AlertCircle className="w-4 h-4 mb-0.5 text-rose-400" />
        ) : (
          <Zap className="w-4 h-4 mb-0.5 text-emerald-400" />
        )}
        <span>
          {isSubmitting
            ? "Wait..."
            : status === "running"
            ? `${total ? Math.round((progress / total) * 100) : 0}%`
            : isDispatchedOnly
            ? "Queued"
            : status === "completed"
            ? "Synced"
            : status === "partial"
            ? "Partial"
            : status === "incomplete"
            ? "Halted"
            : isErrorTerminal
            ? "Failed"
            : "Ingest"}
        </span>
      </button>
    );
  }

  return (
    <button
      onClick={handleClick}
      disabled={isRunning}
      title={resolvedTitle}
      className={cn(
        "flex items-center space-x-1.5 px-3 py-1.5 rounded-xl text-xs font-mono font-medium transition-all border",
        isDispatchedOnly
          ? "bg-cyan-950/60 border-cyan-500/60 text-cyan-300"
          : status === "completed"
          ? "bg-emerald-950/60 border-emerald-500/60 text-emerald-300 shadow-[0_0_15px_rgba(16,185,129,0.2)]"
          : isWarningTerminal
          ? "bg-amber-950/60 border-amber-500/60 text-amber-300 shadow-[0_0_15px_rgba(245,158,11,0.2)]"
          : isErrorTerminal
          ? "bg-rose-950/60 border-rose-500/60 text-rose-300 shadow-[0_0_15px_rgba(244,63,94,0.2)]"
          : isRunning
          ? "bg-cyan-950/60 border-cyan-500/60 text-cyan-300 shadow-[0_0_15px_rgba(6,182,212,0.25)] animate-pulse"
          : "bg-white/[0.04] hover:bg-emerald-950/30 text-emerald-300 hover:text-emerald-200 border-white/[0.08] hover:border-emerald-500/40",
        className
      )}
    >
      {isSubmitting ? (
        <>
          <Loader2 className="w-3.5 h-3.5 text-cyan-400 animate-spin" />
          <span className="hidden sm:inline">Dispatching...</span>
        </>
      ) : status === "running" ? (
        <>
          <Loader2 className="w-3.5 h-3.5 text-cyan-400 animate-spin" />
          <span className="hidden sm:inline">
            Syncing {progress}/{total || 35} (Batch {currentBatch}/{totalBatches || 4})...
          </span>
          <span className="sm:hidden">
            {total ? Math.round((progress / total) * 100) : 0}%
          </span>
        </>
      ) : isDispatchedOnly ? (
        <>
          <CheckCircle2 className="w-3.5 h-3.5 text-cyan-400" />
          <span>Workflow Queued</span>
        </>
      ) : status === "completed" ? (
        <>
          <CheckCircle2 className="w-3.5 h-3.5 text-emerald-400" />
          <span>{isProvisionalVendorSync ? "Vendor Synced (Provisional)" : "Cloud DB Synced"}</span>
        </>
      ) : status === "partial" ? (
        <>
          <AlertCircle className="w-3.5 h-3.5 text-amber-400" />
          <span>Partial Sync</span>
        </>
      ) : status === "incomplete" ? (
        <>
          <AlertCircle className="w-3.5 h-3.5 text-amber-400" />
          <span>Sync Halted</span>
        </>
      ) : isErrorTerminal ? (
        <>
          <AlertCircle className="w-3.5 h-3.5 text-rose-400" />
          <span>Sync Failed</span>
        </>
      ) : (
        <>
          <Zap className="w-3.5 h-3.5 text-emerald-400" />
          <span className="hidden sm:inline">Dynamic Ingest</span>
          <span className="sm:hidden">Ingest</span>
        </>
      )}
    </button>
  );
}
