"use client";

import { useState, useEffect, useRef, useCallback } from "react";
import {
  getApiBase,
  fetchMacroTelemetry,
  fetchSupervisorStatus,
  MacroResponse,
  SupervisorStatus,
} from "@/lib/api";
import {
  RobustSSEParser,
  ServerSentEvent,
  SseBackoffController,
  SSE_STABLE_CONNECTION_MS,
  RemotePollController,
  normalizePlatformJobEvent,
} from "@/lib/sseParser";

export interface ActivePlatformJob {
  job_id: string;
  stage: string;
  progress_pct: number;
  symbol?: string;
  records_processed?: number;
  records_total?: number;
  status: "QUEUED" | "RUNNING" | "SUCCEEDED" | "FAILED" | "CANCELLED";
  message?: string;
  result?: Record<string, unknown>;
  error?: string;
}

export interface PlatformEventsState {
  macroData: MacroResponse | null;
  supervisorStatus: SupervisorStatus | null;
  activeJob: ActivePlatformJob | null;
  lastTickAt: number | null;
  lastIngestTimestamp: string | null;
  isConnected: boolean;
  error: string | null;
}

export function usePlatformEvents() {
  const [macroData, setMacroData] = useState<MacroResponse | null>(null);
  const [supervisorStatus, setSupervisorStatus] = useState<SupervisorStatus | null>(null);
  const [activeJob, setActiveJob] = useState<ActivePlatformJob | null>(null);
  const [lastTickAt, setLastTickAt] = useState<number | null>(null);
  const [lastIngestTimestamp, setLastIngestTimestamp] = useState<string | null>(null);
  const [isConnected, setIsConnected] = useState<boolean>(false);
  const [error, setError] = useState<string | null>(null);

  const lastEventIdRef = useRef<string | null>(null);
  const abortControllerRef = useRef<AbortController | null>(null);
  const activeReaderRef = useRef<ReadableStreamDefaultReader<Uint8Array> | null>(null);
  const reconnectTimeoutRef = useRef<NodeJS.Timeout | null>(null);
  const stableTimerRef = useRef<NodeJS.Timeout | null>(null);
  // Reset backoff only after SSE_STABLE_CONNECTION_MS (15s) of open stream, never on HTTP 200 alone.
  const backoffRef = useRef<SseBackoffController>(new SseBackoffController());
  const pollControllerRef = useRef<RemotePollController<{ event_id?: number; event_type?: string }>>(
    new RemotePollController()
  );

  const dismissActiveJob = useCallback(() => {
    setActiveJob(null);
  }, []);

  // 1. Initial snapshot on mount
  useEffect(() => {
    let active = true;

    fetchMacroTelemetry()
      .then((data) => {
        if (active && data) {
          setMacroData(data);
          setLastTickAt(Date.now());
        }
      })
      .catch((err) => {
        console.warn("Initial macro telemetry fetch error:", err);
      });

    fetchSupervisorStatus()
      .then((status) => {
        if (active && status) {
          setSupervisorStatus(status);
          if (status.last_ingestion_timestamp) {
            setLastIngestTimestamp(status.last_ingestion_timestamp);
          }
        }
      })
      .catch((err) => {
        console.warn("Initial supervisor status fetch error:", err);
      });

    return () => {
      active = false;
    };
  }, []);

  // 2. Continuous platform event streaming with recovery (or calm 20s polling on remote cloud / Vercel)
  useEffect(() => {
    let isDisposed = false;

    const isRemote =
      typeof window !== "undefined" &&
      !window.location.hostname.includes("localhost") &&
      !window.location.hostname.includes("127.0.0.1");

    if (isRemote) {
      // Remote / Vercel deployment: Use periodic 20s polling instead of aggressive EventSource reconnect loops
      setIsConnected(true);
      setError(null);

      const pollRemote = async () => {
        if (isDisposed) return;
        const seq = pollControllerRef.current.beginPoll();
        if (seq === null) return;
        const base = getApiBase();
        const sinceId = String(pollControllerRef.current.currentCursor);
        try {
          const resp = await fetch(`${base}/events/poll?since_id=${sinceId}`, {
            method: "GET",
            headers: { Accept: "application/json" },
          });
          if (isDisposed) {
            pollControllerRef.current.finishPoll(seq, null);
            return;
          }
          if (resp.ok) {
            const body = await resp.json();
            if (isDisposed) {
              pollControllerRef.current.finishPoll(seq, null);
              return;
            }
            const { accepted, events } = pollControllerRef.current.finishPoll(seq, body);
            if (!accepted) return;
            lastEventIdRef.current = String(pollControllerRef.current.currentCursor);
            if (body.telemetry && typeof body.telemetry === "object") {
              if (body.telemetry.macro) setMacroData(body.telemetry.macro);
              if (body.telemetry.supervisor) {
                setSupervisorStatus((prev) =>
                  prev ? { ...prev, supervisor_state: body.telemetry.supervisor } : null
                );
              }
              if (body.telemetry.last_ingestion_timestamp) {
                setLastIngestTimestamp(body.telemetry.last_ingestion_timestamp);
              }
            }
            for (const ev of events) {
              handleEvent({
                id: ev.event_id != null ? String(ev.event_id) : undefined,
                event: String(ev.event_type || "message"),
                data: JSON.stringify(ev),
              });
            }
            setLastTickAt(Date.now());
            setIsConnected(true);
            setError(null);
            return;
          }
          pollControllerRef.current.finishPoll(seq, null);
        } catch {
          pollControllerRef.current.finishPoll(seq, null);
          // Fall back to direct telemetry endpoints below if /events/poll is unavailable
        }
        Promise.allSettled([fetchMacroTelemetry(), fetchSupervisorStatus()]).then(
          ([macroRes, supRes]) => {
            if (isDisposed) return;
            if (macroRes.status === "fulfilled" && macroRes.value) {
              setMacroData(macroRes.value);
              setLastTickAt(Date.now());
            }
            if (supRes.status === "fulfilled" && supRes.value) {
              setSupervisorStatus(supRes.value);
              if (supRes.value.last_ingestion_timestamp) {
                setLastIngestTimestamp(supRes.value.last_ingestion_timestamp);
              }
            }
            const anyFulfilled = macroRes.status === "fulfilled" || supRes.status === "fulfilled";
            if (anyFulfilled) {
              setIsConnected(true);
              setError(null);
            } else {
              setIsConnected(false);
              setError("Telemetry polling unreachable");
            }
          }
        );
      };

      const pollInterval = setInterval(pollRemote, 20000);
      return () => {
        isDisposed = true;
        clearInterval(pollInterval);
      };
    }

    const connectStream = () => {
      if (isDisposed) return;

      abortControllerRef.current?.abort();
      const controller = new AbortController();
      abortControllerRef.current = controller;

      const base = getApiBase();
      const url = new URL(`${base}/events/stream`, typeof window !== "undefined" ? window.location.origin : "http://localhost:3000");
      if (lastEventIdRef.current) {
        url.searchParams.set("Last-Event-ID", lastEventIdRef.current);
      }

      const parser = new RobustSSEParser();

      const scheduleReconnect = () => {
        if (stableTimerRef.current) {
          clearTimeout(stableTimerRef.current);
          stableTimerRef.current = null;
        }
        const delay = backoffRef.current.consumeReconnectDelay(Date.now());
        reconnectTimeoutRef.current = setTimeout(() => {
          connectStream();
        }, delay);
      };

      fetch(url.toString(), {
        method: "GET",
        headers: {
          Accept: "text/event-stream",
          ...(lastEventIdRef.current ? { "Last-Event-ID": lastEventIdRef.current } : {}),
        },
        signal: controller.signal,
      })
        .then(async (response) => {
          if (!response.ok) {
            throw new Error(`HTTP ${response.status}: Failed to connect to event stream`);
          }
          if (!response.body) {
            throw new Error("No readable stream response body");
          }

          setIsConnected(true);
          setError(null);
          backoffRef.current.markConnected(Date.now());
          if (stableTimerRef.current) {
            clearTimeout(stableTimerRef.current);
          }
          stableTimerRef.current = setTimeout(() => {
            backoffRef.current.markStable(Date.now());
          }, SSE_STABLE_CONNECTION_MS);

          const reader = response.body.getReader();
          activeReaderRef.current = reader;
          const decoder = new TextDecoder();

          try {
            while (!isDisposed && !controller.signal.aborted) {
              const { done, value } = await reader.read();
              if (done) {
                parser.flush(handleEvent);
                break;
              }
              const chunk = decoder.decode(value, { stream: true });
              parser.feed(chunk, handleEvent);
            }
          } finally {
            if (activeReaderRef.current === reader) {
              activeReaderRef.current = null;
            }
          }

          if (!isDisposed && !controller.signal.aborted) {
            setIsConnected(false);
            scheduleReconnect();
          }
        })
        .catch((err) => {
          if (controller.signal.aborted || isDisposed) return;
          console.warn("Platform SSE Stream error:", err.message);
          setIsConnected(false);
          setError(err.message || "Disconnected");
          scheduleReconnect();
        });
    };

    const handleEvent = (sse: ServerSentEvent) => {
      if (sse.id) {
        const advanced = pollControllerRef.current.advanceCursor(sse.id);
        if (advanced > 0) {
          lastEventIdRef.current = String(advanced);
        } else if (!lastEventIdRef.current) {
          lastEventIdRef.current = sse.id;
        }
      }

      if (sse.event === "TELEMETRY_TICK") {
        try {
          const payload = JSON.parse(sse.data);
          if (payload.macro) {
            setMacroData(payload.macro);
          }
          if (payload.supervisor) {
            setSupervisorStatus((prev) =>
              prev ? { ...prev, supervisor_state: payload.supervisor } : null
            );
          }
          if (payload.last_ingestion_timestamp) {
            setLastIngestTimestamp(payload.last_ingestion_timestamp);
          }
          setLastTickAt(Date.now());
        } catch (e) {
          console.error("Malformed TELEMETRY_TICK payload:", e);
        }
      } else if (
        sse.event === "PROGRESS" ||
        sse.event === "STATE_CHANGE" ||
        sse.event === "QUEUED" ||
        sse.event === "RUNNING" ||
        sse.event === "STAGE_UPDATE" ||
        sse.event === "TERMINAL" ||
        sse.event === "SUCCEEDED" ||
        sse.event === "FAILED" ||
        sse.event === "CANCELLED"
      ) {
        try {
          const data = JSON.parse(sse.data);
          setActiveJob((prev) => {
            const normalized = normalizePlatformJobEvent(sse.event, data, prev);
            if (!normalized) return prev;
            return {
              job_id: normalized.job_id,
              stage: normalized.stage,
              progress_pct: normalized.progress_pct,
              symbol: normalized.symbol,
              records_processed: normalized.records_processed,
              records_total: normalized.records_total,
              status: normalized.status,
              message: normalized.message,
              result: normalized.result,
              error: normalized.error,
            };
          });
        } catch (e) {
          console.error(`Malformed ${sse.event} payload:`, e);
        }
      } else if (sse.event === "SUPERVISOR_ALERT") {
        try {
          const data = JSON.parse(sse.data);
          if (data.status) {
            setSupervisorStatus((prev) =>
              prev ? { ...prev, supervisor_state: data.status } : null
            );
          }
        } catch (e) {
          console.error("Malformed SUPERVISOR_ALERT payload:", e);
        }
      }
    };

    connectStream();

    return () => {
      isDisposed = true;
      if (reconnectTimeoutRef.current) {
        clearTimeout(reconnectTimeoutRef.current);
        reconnectTimeoutRef.current = null;
      }
      if (stableTimerRef.current) {
        clearTimeout(stableTimerRef.current);
        stableTimerRef.current = null;
      }
      activeReaderRef.current?.cancel("unmount").catch(() => {});
      activeReaderRef.current = null;
      abortControllerRef.current?.abort();
      setIsConnected(false);
    };
  }, []);

  return {
    macroData,
    supervisorStatus,
    activeJob,
    lastTickAt,
    lastIngestTimestamp,
    isConnected,
    error,
    dismissActiveJob,
    setActiveJob,
    setLastIngestTimestamp,
  };
}
