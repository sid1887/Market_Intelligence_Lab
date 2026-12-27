/**
 * Market Intelligence Lab — Robust W3C Server-Sent Events Protocol Parser
 * Workstream 5.3 — Handles fragmented TCP packets, multi-line data buffering, and EOF flushing.
 */

export interface ServerSentEvent {
  id?: string;
  event: string;
  data: string;
}

export type EventCallback = (event: ServerSentEvent) => void;

export const SSE_INITIAL_BACKOFF_MS = 1000;
export const SSE_MAX_BACKOFF_MS = 10000;
export const SSE_STABLE_CONNECTION_MS = 15000;

/**
 * Bounded exponential backoff for SSE reconnections.
 * Reset policy: delay is NOT reset on HTTP 200 headers alone; it resets to
 * SSE_INITIAL_BACKOFF_MS only after the stream remains open for at least
 * SSE_STABLE_CONNECTION_MS (15s), so repeated immediate clean EOFs or errors
 * back off 1s -> 2s -> 4s -> 8s -> 10s.
 */
export class SseBackoffController {
  private delayMs = SSE_INITIAL_BACKOFF_MS;
  private connectedAtMs: number | null = null;

  public get currentDelayMs(): number {
    return this.delayMs;
  }

  public markConnected(nowMs: number = Date.now()): void {
    this.connectedAtMs = nowMs;
  }

  /**
   * One-shot stable transition: resets delayMs to SSE_INITIAL_BACKOFF_MS once
   * the active connection has been open for >= SSE_STABLE_CONNECTION_MS and
   * clears connectedAtMs so later calls cannot re-trigger a reset from a stale timestamp.
   */
  public markStable(nowMs: number = Date.now()): boolean {
    if (this.connectedAtMs !== null && nowMs - this.connectedAtMs >= SSE_STABLE_CONNECTION_MS) {
      this.delayMs = SSE_INITIAL_BACKOFF_MS;
      this.connectedAtMs = null;
      return true;
    }
    return false;
  }

  public consumeReconnectDelay(nowMs: number = Date.now()): number {
    this.markStable(nowMs);
    const delay = this.delayMs;
    this.delayMs = Math.min(this.delayMs * 2, SSE_MAX_BACKOFF_MS);
    this.connectedAtMs = null;
    return delay;
  }

  public reset(): void {
    this.delayMs = SSE_INITIAL_BACKOFF_MS;
    this.connectedAtMs = null;
  }
}

export type NormalizedJobStatus = "QUEUED" | "RUNNING" | "SUCCEEDED" | "FAILED" | "CANCELLED";

/**
 * Normalizes backend SSE / /events/poll job event payloads across
 * STATE_CHANGE, PROGRESS, TERMINAL, SUCCEEDED, FAILED, and CANCELLED events.
 */
export function deriveJobStatusFromEvent(
  eventType: string,
  raw: Record<string, unknown>
): NormalizedJobStatus | undefined {
  const nested =
    raw.payload && typeof raw.payload === "object"
      ? (raw.payload as Record<string, unknown>)
      : {};
  const rawStage = String(raw.stage ?? nested.stage ?? "").toUpperCase();
  const explicit =
    typeof nested.status === "string"
      ? nested.status.toUpperCase()
      : typeof raw.status === "string"
        ? raw.status.toUpperCase()
        : "";

  if (
    explicit === "QUEUED" ||
    explicit === "RUNNING" ||
    explicit === "SUCCEEDED" ||
    explicit === "FAILED" ||
    explicit === "CANCELLED"
  ) {
    return explicit;
  }

  const ev = eventType.toUpperCase();
  if (ev === "TERMINAL") {
    if (rawStage === "FAILED" || nested.error || raw.error) return "FAILED";
    if (rawStage === "CANCELLED") return "CANCELLED";
    return "SUCCEEDED";
  }
  if (ev === "STATE_CHANGE") {
    if (
      rawStage === "QUEUED" ||
      rawStage === "RUNNING" ||
      rawStage === "SUCCEEDED" ||
      rawStage === "FAILED" ||
      rawStage === "CANCELLED"
    ) {
      return rawStage;
    }
  }
  if (ev === "PROGRESS") return "RUNNING";
  if (
    ev === "QUEUED" ||
    ev === "RUNNING" ||
    ev === "SUCCEEDED" ||
    ev === "FAILED" ||
    ev === "CANCELLED"
  ) {
    return ev;
  }
  return undefined;
}

export interface NormalizedPlatformJobUpdate {
  job_id: string;
  stage: string;
  progress_pct: number;
  symbol?: string;
  records_processed?: number;
  records_total?: number;
  status: NormalizedJobStatus;
  message?: string;
  result?: Record<string, unknown>;
  error?: string;
  isTerminal: boolean;
}

/**
 * Shared job-event payload normalizer for both SSE streams and GET /events/poll.
 */
export function normalizePlatformJobEvent(
  eventType: string,
  raw: Record<string, unknown>,
  prev?: { records_processed?: number; records_total?: number } | null
): NormalizedPlatformJobUpdate | null {
  const status = deriveJobStatusFromEvent(eventType, raw);
  if (!status || !raw.job_id) return null;

  const p =
    raw.payload && typeof raw.payload === "object"
      ? (raw.payload as Record<string, unknown>)
      : {};
  const isTerminal = status === "SUCCEEDED" || status === "FAILED" || status === "CANCELLED";
  const progressRaw =
    typeof p.progress_pct === "number"
      ? p.progress_pct
      : typeof raw.progress_pct === "number"
        ? raw.progress_pct
        : isTerminal
          ? 100
          : 0;

  return {
    job_id: String(raw.job_id),
    stage: String(raw.stage ?? p.stage ?? status),
    progress_pct: progressRaw,
    symbol: isTerminal
      ? undefined
      : ((p.current_symbol ?? p.symbol) as string | undefined),
    records_processed:
      (p.records_processed as number | undefined) ??
      (p.processed as number | undefined) ??
      prev?.records_processed,
    records_total:
      (p.records_total as number | undefined) ??
      (p.total as number | undefined) ??
      prev?.records_total,
    status,
    message:
      (p.message as string | undefined) ||
      (status === "FAILED"
        ? "Job execution failed"
        : status === "CANCELLED"
          ? "Job cancelled"
          : status === "SUCCEEDED"
            ? "Job completed successfully"
            : undefined),
    result: p.result as Record<string, unknown> | undefined,
    error: p.error as string | undefined,
    isTerminal,
  };
}

/**
 * Guards GET /events/poll against overlapping in-flight requests, stale
 * out-of-order responses, duplicate event replay, and backward cursor moves.
 */
export class RemotePollController<TEvent extends { event_id?: number | string }> {
  private cursor = 0;
  private inFlight = false;
  private latestSeq = 0;

  public get currentCursor(): number {
    return this.cursor;
  }

  public get isPolling(): boolean {
    return this.inFlight;
  }

  public advanceCursor(rawId?: string | number | null): number {
    const parsed = typeof rawId === "number" ? rawId : Number(rawId);
    if (Number.isInteger(parsed) && parsed > this.cursor) {
      this.cursor = parsed;
    }
    return this.cursor;
  }

  public beginPoll(): number | null {
    if (this.inFlight) return null;
    this.inFlight = true;
    this.latestSeq += 1;
    return this.latestSeq;
  }

  public finishPoll(
    seq: number,
    response?: { next_cursor?: number; events?: TEvent[] } | null
  ): { accepted: boolean; events: TEvent[] } {
    if (seq === this.latestSeq) {
      this.inFlight = false;
    }
    if (seq !== this.latestSeq || !response) {
      return { accepted: false, events: [] };
    }

    const incoming = Array.isArray(response.events) ? response.events : [];
    const fresh: TEvent[] = [];
    const seen = new Set<number>();
    let maxSeenId = this.cursor;

    for (const ev of incoming) {
      const evId = typeof ev.event_id === "number" ? ev.event_id : Number(ev.event_id);
      if (Number.isInteger(evId) && evId > 0) {
        if (evId <= this.cursor || seen.has(evId)) continue;
        seen.add(evId);
        if (evId > maxSeenId) maxSeenId = evId;
      }
      fresh.push(ev);
    }

    fresh.sort((a, b) => Number(a.event_id ?? 0) - Number(b.event_id ?? 0));
    this.advanceCursor(maxSeenId);
    if (typeof response.next_cursor === "number") {
      this.advanceCursor(response.next_cursor);
    }
    return { accepted: true, events: fresh };
  }
}

/**
 * Updates Last-Event-ID for SSE reconnects while keeping the /events/poll cursor numeric.
 * - Numeric non-negative integer IDs advance `pollController` monotonically and prevent backward replays.
 * - Opaque string IDs (e.g. "evt-1", "evt-2") are preserved verbatim for Last-Event-ID without mutating the numeric poll cursor.
 */
export function resolveNextLastEventId<TEvent extends { event_id?: number | string }>(
  currentLastId: string | null,
  incomingSseId: string | undefined | null,
  pollController: RemotePollController<TEvent>
): string | null {
  if (!incomingSseId) return currentLastId;
  if (/^\d+$/.test(incomingSseId)) {
    const parsed = Number(incomingSseId);
    if (Number.isSafeInteger(parsed) && parsed > 0) {
      const advanced = pollController.advanceCursor(parsed);
      return String(advanced);
    }
  }
  return incomingSseId;
}

export class RobustSSEParser {
  private buffer = "";

  /**
   * Consumes an incoming raw text chunk, normalizes CRLF, 
   * parses complete event frames, and retains residual data.
   */
  public feed(chunk: string, onEvent: EventCallback) {
    // Normalize CRLF to LF
    this.buffer += chunk.replace(/\r\n/g, "\n").replace(/\r/g, "\n");

    let boundaryIndex: number;
    while ((boundaryIndex = this.buffer.indexOf("\n\n")) !== -1) {
      const rawFrame = this.buffer.slice(0, boundaryIndex);
      this.buffer = this.buffer.slice(boundaryIndex + 2);

      if (rawFrame.trim().length === 0) {
        continue; // Keep-alive frame
      }

      const parsed = this.parseFrame(rawFrame);
      if (parsed) {
        onEvent(parsed);
      }
    }
  }

  /**
   * Flushes any residual text at stream EOF.
   */
  public flush(onEvent: EventCallback) {
    if (this.buffer.trim().length > 0) {
      const parsed = this.parseFrame(this.buffer);
      if (parsed) {
        onEvent(parsed);
      }
      this.buffer = "";
    }
  }

  private parseFrame(raw: string): ServerSentEvent | null {
    const lines = raw.split("\n");
    let id: string | undefined;
    let event = "message";
    const dataLines: string[] = [];

    for (const line of lines) {
      if (line.startsWith(":")) {
        continue; // SSE comment / ping / keep-alive tick
      }

      const colonIdx = line.indexOf(":");
      if (colonIdx === -1) {
        // Field with no value
        if (line === "data") dataLines.push("");
        continue;
      }

      const field = line.slice(0, colonIdx);
      let value = line.slice(colonIdx + 1);
      if (value.startsWith(" ")) {
        value = value.slice(1);
      }

      if (field === "event") {
        event = value;
      } else if (field === "data") {
        dataLines.push(value);
      } else if (field === "id") {
        id = value;
      }
    }

    if (dataLines.length === 0 && !id && event === "message") {
      return null;
    }

    return {
      id,
      event,
      data: dataLines.join("\n"), // W3C Spec: join multi-line data with newline
    };
  }
}
