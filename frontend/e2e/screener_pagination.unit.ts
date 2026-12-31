import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { streamRemainingScreenerChunks } from "../src/lib/screenerPagination.ts";

describe("streamRemainingScreenerChunks", () => {
  it("retries a transient chunk error once and completes full merged universe", async () => {
    const firstChunk = [{ symbol: "AAA" }, { symbol: "BBB" }];
    let attempts = 0;

    const result = await streamRemainingScreenerChunks({
      firstChunk,
      total: 4,
      chunkSize: 2,
      delayMs: 0,
      retryDelayMs: 0,
      maxRetriesPerChunk: 1,
      isCancelled: () => false,
      fetchChunk: async (offset) => {
        attempts += 1;
        if (attempts === 1) {
          throw new Error("transient 502");
        }
        assert.equal(offset, 2);
        return [{ symbol: "CCC" }, { symbol: "DDD" }];
      },
    });

    assert.equal(attempts, 2);
    assert.equal(result.chunkFailed, false);
    assert.equal(result.failedAtOffset, null);
    assert.deepEqual(
      result.merged.map((r) => r.symbol),
      ["AAA", "BBB", "CCC", "DDD"]
    );
  });

  it("flags chunkFailed when retries exhaust so caller avoids cache poisoning", async () => {
    const firstChunk = [{ symbol: "SYM1" }, { symbol: "SYM2" }];
    let attempts = 0;

    const result = await streamRemainingScreenerChunks({
      firstChunk,
      total: 5,
      chunkSize: 2,
      delayMs: 0,
      retryDelayMs: 0,
      maxRetriesPerChunk: 1,
      isCancelled: () => false,
      fetchChunk: async () => {
        attempts += 1;
        throw new Error("persistent backend outage");
      },
    });

    assert.equal(attempts, 2);
    assert.equal(result.chunkFailed, true);
    assert.equal(result.failedAtOffset, 2);
    assert.equal(result.expectedTotal, 5);
    assert.deepEqual(
      result.merged.map((r) => r.symbol),
      ["SYM1", "SYM2"]
    );
  });

  it("flags chunkFailed when backend returns empty chunk before expected total", async () => {
    const result = await streamRemainingScreenerChunks({
      firstChunk: [{ symbol: "SYM1" }, { symbol: "SYM2" }],
      total: 4,
      chunkSize: 2,
      delayMs: 0,
      retryDelayMs: 0,
      isCancelled: () => false,
      fetchChunk: async () => [],
    });

    assert.equal(result.chunkFailed, true);
    assert.equal(result.failedAtOffset, 2);
    assert.equal(result.merged.length, 2);
  });

  it("stops safely when cancelled mid-stream", async () => {
    let cancelled = false;
    const result = await streamRemainingScreenerChunks({
      firstChunk: [{ symbol: "SYM1" }],
      total: 4,
      chunkSize: 1,
      delayMs: 0,
      retryDelayMs: 0,
      isCancelled: () => cancelled,
      fetchChunk: async (offset) => {
        if (offset === 1) {
          cancelled = true;
          return [{ symbol: "SYM2" }];
        }
        return [{ symbol: "SYM3" }];
      },
    });

    assert.equal(result.chunkFailed, false);
    assert.equal(result.merged.length, 1);
  });
});
