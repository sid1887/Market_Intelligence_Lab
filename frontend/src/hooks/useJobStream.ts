"use client";

import { useState, useEffect, useRef, useCallback } from "react";
import { getJob, getEventStreamUrl, JobRun } from "@/lib/api";

export interface JobStreamOptions {
  onComplete?: (result: Record<string, unknown> | null) => void;
  onError?: (error: string) => void;
  autoCloseOnTerminal?: boolean;
}

export interface JobStreamState {
  job: JobRun | null;
  status: "IDLE" | "QUEUED" | "RUNNING" | "SUCCEEDED" | "FAILED" | "CANCELLED";
  progress: number;
  stage: string | null;
  stageMessage: string | null;
  error: string | null;
  isStreaming: boolean;
}

export function useJobStream(jobId: string | null, options: JobStreamOptions = {}) {
  const { onComplete, onError, autoCloseOnTerminal = true } = options;

  const [state, setState] = useState<JobStreamState>({
    job: null,
    status: "IDLE",
    progress: 0,
    stage: null,
    stageMessage: null,
    error: null,
    isStreaming: false,
  });

  const eventSourceRef = useRef<EventSource | null>(null);
  const onCompleteRef = useRef(onComplete);
  const onErrorRef = useRef(onError);

  useEffect(() => {
    onCompleteRef.current = onComplete;
    onErrorRef.current = onError;
  }, [onComplete, onError]);

  const closeStream = useCallback(() => {
    if (eventSourceRef.current) {
      eventSourceRef.current.close();
      eventSourceRef.current = null;
      setState((prev) => ({ ...prev, isStreaming: false }));
    }
  }, []);

  useEffect(() => {
    if (!jobId) {
      closeStream();
      setState({
        job: null,
        status: "IDLE",
        progress: 0,
        stage: null,
        stageMessage: null,
        error: null,
        isStreaming: false,
      });
      return;
    }

    // 1. Initial snapshot fetch to avoid missing fast-completing jobs
    let isCancelled = false;
    getJob(jobId)
      .then((job) => {
        if (isCancelled) return;
        setState((prev) => ({
          ...prev,
          job,
          status: job.status,
          progress: job.progress_pct,
          stage: job.current_stage,
          stageMessage: job.stage_message,
          error: job.error_detail,
        }));

        if (job.status === "SUCCEEDED") {
          onCompleteRef.current?.(job.result_payload);
          return;
        }
        if (job.status === "FAILED") {
          onErrorRef.current?.(job.error_detail || "Job failed");
          return;
        }
      })
      .catch((err) => {
        if (!isCancelled) {
          console.error("Failed to query initial job snapshot:", err);
        }
      });

    // 2. Connect to Server-Sent Events stream
    const streamUrl = getEventStreamUrl(jobId);
    const source = new EventSource(streamUrl);
    eventSourceRef.current = source;
    setState((prev) => ({ ...prev, isStreaming: true }));

    const handlePayload = (eventType: string, dataStr: string) => {
      try {
        const raw = JSON.parse(dataStr) as Record<string, unknown>;
        const nested = (raw.payload && typeof raw.payload === "object" ? raw.payload : {}) as Record<string, unknown>;
        const rawStage = (raw.stage ?? nested.stage ?? null) as string | null;

        let derivedStatus: JobStreamState["status"] | undefined =
          (nested.status as JobStreamState["status"] | undefined) ||
          (raw.status as JobStreamState["status"] | undefined);
        if (!derivedStatus) {
          if (eventType === "TERMINAL") {
            if (rawStage === "FAILED") derivedStatus = "FAILED";
            else if (rawStage === "CANCELLED") derivedStatus = "CANCELLED";
            else derivedStatus = "SUCCEEDED";
          } else if (eventType === "STATE_CHANGE" && rawStage) {
            derivedStatus = rawStage as JobStreamState["status"];
          } else if (eventType === "PROGRESS") {
            derivedStatus = "RUNNING";
          } else if (eventType !== "message" && eventType !== "HEARTBEAT") {
            derivedStatus = eventType as JobStreamState["status"];
          }
        }

        const newProgress =
          typeof nested.progress_pct === "number"
            ? nested.progress_pct
            : typeof raw.progress_pct === "number"
              ? raw.progress_pct
              : undefined;
        const newMessage = (nested.message ?? raw.message ?? null) as string | null;
        const errorDetail = (nested.error ?? raw.error ?? null) as string | null;

        setState((prev) => ({
          ...prev,
          status: derivedStatus || prev.status,
          progress: newProgress !== undefined ? newProgress : prev.progress,
          stage: rawStage || prev.stage,
          stageMessage: newMessage || prev.stageMessage,
          error: errorDetail || prev.error,
        }));

        if (derivedStatus === "SUCCEEDED" || eventType === "SUCCEEDED") {
          const resultObj = (nested.result ?? (Object.keys(nested).length > 0 ? nested : raw.result) ?? raw) as Record<string, unknown>;
          onCompleteRef.current?.(resultObj);
          if (autoCloseOnTerminal) {
            closeStream();
          }
        } else if (derivedStatus === "FAILED" || eventType === "FAILED") {
          onErrorRef.current?.(errorDetail || "Job execution failed");
          if (autoCloseOnTerminal) {
            closeStream();
          }
        }
      } catch (e) {
        console.warn("Failed to parse SSE job payload:", e, dataStr);
      }
    };

    source.onmessage = (event) => {
      handlePayload("message", event.data);
    };

    const eventNames = ["STATE_CHANGE", "QUEUED", "RUNNING", "PROGRESS", "STAGE_UPDATE", "TERMINAL", "SUCCEEDED", "FAILED", "HEARTBEAT"];
    eventNames.forEach((evName) => {
      source.addEventListener(evName, (e: MessageEvent) => {
        handlePayload(evName, e.data);
      });
    });

    source.onerror = (e) => {
      // EventSource automatically retries on connection error
      console.warn("SSE connection error or reconnecting:", e);
    };

    return () => {
      isCancelled = true;
      source.close();
      eventSourceRef.current = null;
    };
  }, [jobId, autoCloseOnTerminal, closeStream]);

  return {
    ...state,
    closeStream,
  };
}
