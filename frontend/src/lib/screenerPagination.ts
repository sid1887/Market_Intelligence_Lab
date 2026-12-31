/**
 * Bounded paginated streaming helper for /api/v1/screener chunks.
 * Retries transient chunk failures once and prevents partial chunk failures
 * from overwriting cached screener totals with truncated snapshots.
 */

export interface ScreenerChunkStreamResult<TCandidate extends { symbol: string }> {
  merged: TCandidate[];
  chunkFailed: boolean;
  expectedTotal: number;
  failedAtOffset: number | null;
}

export async function streamRemainingScreenerChunks<TCandidate extends { symbol: string }>(params: {
  firstChunk: TCandidate[];
  total: number;
  chunkSize: number;
  fetchChunk: (offset: number, limit: number) => Promise<TCandidate[]>;
  isCancelled: () => boolean;
  onMerged?: (merged: TCandidate[]) => void;
  delayMs?: number;
  retryDelayMs?: number;
  maxRetriesPerChunk?: number;
}): Promise<ScreenerChunkStreamResult<TCandidate>> {
  const {
    firstChunk,
    total,
    chunkSize,
    fetchChunk,
    isCancelled,
    onMerged,
    delayMs = 35,
    retryDelayMs = 250,
    maxRetriesPerChunk = 1,
  } = params;

  const bySymbol = new Map<string, TCandidate>();
  for (const item of firstChunk) {
    bySymbol.set(item.symbol, item);
  }

  let offset = firstChunk.length;
  let chunkFailed = false;
  let failedAtOffset: number | null = null;

  while (offset < total && !isCancelled()) {
    if (delayMs > 0) {
      await new Promise((r) => setTimeout(r, delayMs));
    }
    if (isCancelled()) break;

    let rows: TCandidate[] | null = null;
    for (let attempt = 0; attempt <= maxRetriesPerChunk; attempt++) {
      try {
        rows = await fetchChunk(offset, chunkSize);
        break;
      } catch {
        if (attempt < maxRetriesPerChunk && !isCancelled() && retryDelayMs > 0) {
          await new Promise((r) => setTimeout(r, retryDelayMs));
        }
      }
    }

    if (isCancelled()) break;

    if (rows === null) {
      chunkFailed = true;
      failedAtOffset = offset;
      break;
    }

    if (rows.length === 0) {
      if (offset < total) {
        chunkFailed = true;
        failedAtOffset = offset;
      }
      break;
    }

    for (const item of rows) {
      bySymbol.set(item.symbol, item);
    }
    const merged = Array.from(bySymbol.values());
    onMerged?.(merged);

    offset += rows.length;
    if (rows.length < chunkSize) {
      if (offset < total) {
        chunkFailed = true;
        failedAtOffset = offset;
      }
      break;
    }
  }

  return {
    merged: Array.from(bySymbol.values()),
    chunkFailed,
    expectedTotal: total,
    failedAtOffset,
  };
}
