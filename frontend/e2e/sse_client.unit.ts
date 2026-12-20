import assert from "node:assert/strict";
import { describe, it } from "node:test";
import {
  RobustSSEParser,
  SseBackoffController,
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

    // Reaches stable threshold at 15,000ms -> resets to 1000ms
    assert.equal(backoff.markStable(stableStart + SSE_STABLE_CONNECTION_MS), true);
    assert.equal(backoff.currentDelayMs, SSE_INITIAL_BACKOFF_MS);
    assert.equal(backoff.consumeReconnectDelay(stableStart + SSE_STABLE_CONNECTION_MS + 500), 1000);
  });
});
