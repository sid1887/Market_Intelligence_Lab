import assert from "node:assert/strict";
import { describe, it } from "node:test";
import {
  RobustSSEParser,
  SseBackoffController,
  RemotePollController,
  deriveJobStatusFromEvent,
  normalizePlatformJobEvent,
  resolveNextLastEventId,
  SSE_INITIAL_BACKOFF_MS,
  SSE_MAX_BACKOFF_MS,
  SSE_STABLE_CONNECTION_MS,
  type ServerSentEvent,
} from "../src/lib/sseParser.ts";

describe("RobustSSEParser", () => {
  it("parses fragmented chunks, CRLF newlines, keep-alives, multi-line data, and EOF flush", () => {
    const parser = new RobustSSEParser();
    const events: ServerSentEvent[] = [];

    const chunk1 =
      ": keep-alive ping\r\n\r\n" +
      "id: evt-1\r\nevent: TELEMETRY_TICK\r\ndata: {\"macro\":{\"regime\":";
    const chunk2 =
      "\"BULL\"}}\r\n\r\n" +
      "id: evt-2\nevent: PROGRESS\ndata: line1\ndata: line2\n\n";
    const chunk3 = "id: evt-3\nevent: TERMINAL\ndata: {\"status\":\"SUCCEEDED\"}";

    parser.feed(chunk1, (ev) => events.push(ev));
    assert.equal(events.length, 0);

    parser.feed(chunk2, (ev) => events.push(ev));
    assert.equal(events.length, 2);
    assert.deepEqual(events[0], {
      id: "evt-1",
      event: "TELEMETRY_TICK",
      data: '{"macro":{"regime":"BULL"}}',
    });
    assert.deepEqual(events[1], {
      id: "evt-2",
      event: "PROGRESS",
      data: "line1\nline2",
    });

    parser.feed(chunk3, (ev) => events.push(ev));
    assert.equal(events.length, 2);

    parser.flush((ev) => events.push(ev));
    assert.equal(events.length, 3);
    assert.deepEqual(events[2], {
      id: "evt-3",
      event: "TERMINAL",
      data: '{"status":"SUCCEEDED"}',
    });
  });

  it("ignores comment-only or empty frames without emitting spurious events", () => {
    const parser = new RobustSSEParser();
    const events: ServerSentEvent[] = [];
    parser.feed(": heartbeat\n\n\n\n", (ev) => events.push(ev));
    parser.flush((ev) => events.push(ev));
    assert.equal(events.length, 0);
  });
});

describe("SseBackoffController", () => {
  it("grows delay exponentially across repeated immediate clean EOFs and caps at 10s", () => {
    const backoff = new SseBackoffController();
    let clock = 100_000;
    const delays: number[] = [];

    for (let i = 0; i < 6; i++) {
      backoff.markConnected(clock);
      // Immediate clean EOF 50ms later (< SSE_STABLE_CONNECTION_MS)
      clock += 50;
      delays.push(backoff.consumeReconnectDelay(clock));
      clock += delays[delays.length - 1];
    }

    assert.deepEqual(delays, [
      SSE_INITIAL_BACKOFF_MS,
      2000,
      4000,
      8000,
      SSE_MAX_BACKOFF_MS,
      SSE_MAX_BACKOFF_MS,
    ]);
  });

  it("resets backoff to 1000ms only after SSE_STABLE_CONNECTION_MS of open stream", () => {
    const backoff = new SseBackoffController();
    let clock = 50_000;

    backoff.markConnected(clock);
    assert.equal(backoff.consumeReconnectDelay(clock + 100), 1000);
    backoff.markConnected(clock + 1100);
    assert.equal(backoff.consumeReconnectDelay(clock + 1200), 2000);
    assert.equal(backoff.currentDelayMs, 4000);

    // Not yet stable at 14,999ms
    const stableStart = clock + 3200;
    backoff.markConnected(stableStart);
    assert.equal(backoff.markStable(stableStart + SSE_STABLE_CONNECTION_MS - 1), false);
    assert.equal(backoff.currentDelayMs, 4000);

    // Reaches stable threshold at 15,000ms -> resets to 1000ms (one-shot)
    assert.equal(backoff.markStable(stableStart + SSE_STABLE_CONNECTION_MS), true);
    assert.equal(backoff.currentDelayMs, SSE_INITIAL_BACKOFF_MS);
    // Subsequent markStable() without a new markConnected() must NOT re-trigger
    assert.equal(backoff.markStable(stableStart + SSE_STABLE_CONNECTION_MS + 1000), false);

    // Subsequent failed reconnects without another markConnected() must back off 1s -> 2s -> 4s -> 8s -> 10s
    const afterStableDelays: number[] = [];
    let t = stableStart + SSE_STABLE_CONNECTION_MS + 500;
    for (let i = 0; i < 5; i++) {
      afterStableDelays.push(backoff.consumeReconnectDelay(t));
      t += afterStableDelays[afterStableDelays.length - 1];
    }
    assert.deepEqual(afterStableDelays, [1000, 2000, 4000, 8000, SSE_MAX_BACKOFF_MS]);
  });

  it("consumes stable timestamp once when disconnect occurs at >= 15s without prior markStable call", () => {
    const backoff = new SseBackoffController();
    const t0 = 200_000;
    // Escalate delay first via immediate failure
    backoff.markConnected(t0);
    assert.equal(backoff.consumeReconnectDelay(t0 + 100), 1000);
    assert.equal(backoff.currentDelayMs, 2000);

    // Long-lived connection closes at >= 15s without prior timer markStable()
    backoff.markConnected(t0 + 1100);
    const disconnectAt = t0 + 1100 + SSE_STABLE_CONNECTION_MS;
    assert.equal(backoff.consumeReconnectDelay(disconnectAt), 1000);
    // Failed reconnects before next markConnected() must grow 2s -> 4s
    assert.equal(backoff.consumeReconnectDelay(disconnectAt + 1000), 2000);
    assert.equal(backoff.consumeReconnectDelay(disconnectAt + 3000), 4000);
  });
});

describe("deriveJobStatusFromEvent", () => {
  it("normalizes TERMINAL, STATE_CHANGE, PROGRESS, and CANCELLED payloads consistently", () => {
    assert.equal(
      deriveJobStatusFromEvent("TERMINAL", { job_id: "j1", stage: "FAILED", payload: {} }),
      "FAILED"
    );
    assert.equal(
      deriveJobStatusFromEvent("TERMINAL", { job_id: "j1", stage: "CANCELLED", payload: {} }),
      "CANCELLED"
    );
    assert.equal(
      deriveJobStatusFromEvent("TERMINAL", { job_id: "j1", stage: "COMPLETED", payload: { error: "boom" } }),
      "FAILED"
    );
    assert.equal(
      deriveJobStatusFromEvent("TERMINAL", { job_id: "j1", stage: "COMPLETED", payload: {} }),
      "SUCCEEDED"
    );
    assert.equal(
      deriveJobStatusFromEvent("PROGRESS", { job_id: "j1", payload: { progress_pct: 40 } }),
      "RUNNING"
    );
    assert.equal(
      deriveJobStatusFromEvent("STATE_CHANGE", { job_id: "j1", stage: "CANCELLED", payload: {} }),
      "CANCELLED"
    );
  });
});

describe("RemotePollController & normalizePlatformJobEvent", () => {
  it("advances cursor monotonically, ignores empty/duplicate replays, and rejects overlapping or stale polls", () => {
    const ctrl = new RemotePollController<{ event_id: number; event_type: string }>();

    // Poll 1: empty
    const s1 = ctrl.beginPoll();
    assert.equal(s1, 1);
    assert.equal(ctrl.beginPoll(), null); // overlapping poll blocked
    assert.deepEqual(ctrl.finishPoll(s1!, { next_cursor: 0, events: [] }), {
      accepted: true,
      events: [],
    });
    assert.equal(ctrl.currentCursor, 0);

    // Poll 2: receives events 10 and 12 (out of order) -> sorted, cursor=12
    const s2 = ctrl.beginPoll();
    assert.equal(s2, 2);
    const res2 = ctrl.finishPoll(s2!, {
      next_cursor: 12,
      events: [
        { event_id: 12, event_type: "PROGRESS" },
        { event_id: 10, event_type: "STATE_CHANGE" },
      ],
    });
    assert.equal(res2.accepted, true);
    assert.deepEqual(
      res2.events.map((e) => e.event_id),
      [10, 12]
    );
    assert.equal(ctrl.currentCursor, 12);

    // Poll 3: duplicate replay (event_id 10, 12) and backward next_cursor=5 -> filtered & cursor preserved at 12
    const s3 = ctrl.beginPoll();
    const res3 = ctrl.finishPoll(s3!, {
      next_cursor: 5,
      events: [
        { event_id: 10, event_type: "STATE_CHANGE" },
        { event_id: 12, event_type: "PROGRESS" },
        { event_id: 15, event_type: "TERMINAL" },
      ],
    });
    assert.equal(res3.accepted, true);
    assert.deepEqual(
      res3.events.map((e) => e.event_id),
      [15]
    );
    assert.equal(ctrl.currentCursor, 15);

    // Stale seq response cannot move cursor backward or emit events
    const s4 = ctrl.beginPoll();
    assert.deepEqual(ctrl.finishPoll(s4! - 1, { next_cursor: 2, events: [{ event_id: 2, event_type: "PROGRESS" }] }), {
      accepted: false,
      events: [],
    });
    assert.equal(ctrl.currentCursor, 15);
    ctrl.finishPoll(s4!, null);
    assert.equal(ctrl.isPolling, false);
  });

  it("normalizes SSE and poll payloads identically across PROGRESS, SUCCEEDED, FAILED, and CANCELLED", () => {
    const prog = normalizePlatformJobEvent("PROGRESS", {
      job_id: "job_1",
      stage: "FETCHING",
      payload: { progress_pct: 45, current_symbol: "INFY", records_processed: 9, records_total: 20 },
    });
    assert.ok(prog);
    assert.equal(prog.status, "RUNNING");
    assert.equal(prog.progress_pct, 45);
    assert.equal(prog.symbol, "INFY");
    assert.equal(prog.isTerminal, false);

    const succ = normalizePlatformJobEvent(
      "TERMINAL",
      { job_id: "job_1", stage: "COMPLETED", payload: { result: { ok: true } } },
      prog
    );
    assert.ok(succ);
    assert.equal(succ.status, "SUCCEEDED");
    assert.equal(succ.progress_pct, 100);
    assert.equal(succ.isTerminal, true);
    assert.equal(succ.records_processed, 9);

    const fail = normalizePlatformJobEvent("FAILED", {
      job_id: "job_2",
      stage: "FAILED",
      payload: { error: "DB lock" },
    });
    assert.ok(fail);
    assert.equal(fail.status, "FAILED");
    assert.equal(fail.error, "DB lock");
    assert.equal(fail.isTerminal, true);

    const canc = normalizePlatformJobEvent("STATE_CHANGE", {
      job_id: "job_3",
      stage: "CANCELLED",
      payload: {},
    });
    assert.ok(canc);
    assert.equal(canc.status, "CANCELLED");
    assert.equal(canc.message, "Job cancelled");
    assert.equal(canc.isTerminal, true);
  });

  it("preserves opaque SSE Last-Event-IDs (evt-1 -> evt-2) while keeping numeric poll cursor monotonic", () => {
    const ctrl = new RemotePollController<{ event_id?: number }>();
    let lastId: string | null = null;

    // Opaque IDs advance Last-Event-ID verbatim without corrupting numeric poll cursor
    lastId = resolveNextLastEventId(lastId, "evt-1", ctrl);
    assert.equal(lastId, "evt-1");
    assert.equal(ctrl.currentCursor, 0);

    lastId = resolveNextLastEventId(lastId, "evt-2", ctrl);
    assert.equal(lastId, "evt-2");
    assert.equal(ctrl.currentCursor, 0);

    // Numeric backend event_ids advance both poll cursor and Last-Event-ID monotonically
    lastId = resolveNextLastEventId(lastId, "10", ctrl);
    assert.equal(lastId, "10");
    assert.equal(ctrl.currentCursor, 10);

    // Older numeric replay does not move backward
    lastId = resolveNextLastEventId(lastId, "7", ctrl);
    assert.equal(lastId, "10");
    assert.equal(ctrl.currentCursor, 10);

    lastId = resolveNextLastEventId(lastId, "15", ctrl);
    assert.equal(lastId, "15");
    assert.equal(ctrl.currentCursor, 15);
  });
});
