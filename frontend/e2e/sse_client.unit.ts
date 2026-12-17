import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { RobustSSEParser, type ServerSentEvent } from "../src/lib/sseParser.ts";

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
