import assert from "node:assert/strict";
import { describe, it } from "node:test";
import {
  urlBase64ToUint8Array,
  extractSubscriptionPayload,
  normalizeTestPushResult,
} from "../src/lib/pushHelpers.ts";

describe("Web Push & Service Worker Client Helpers (B-10)", () => {
  it("decodes base64url VAPID key and serializes PushSubscription keys", () => {
    const bytes = urlBase64ToUint8Array("AQAB");
    assert.deepEqual(Array.from(bytes), [1, 0, 1]);

    const fakeSub = {
      endpoint: "https://push.example.test/sub/1",
      getKey(name: "p256dh" | "auth") {
        return name === "p256dh"
          ? new Uint8Array([1, 2, 3]).buffer
          : new Uint8Array([4, 5, 6]).buffer;
      },
    };
    const payload = extractSubscriptionPayload(fakeSub, "NodeTestAgent/1.0");
    assert.equal(payload.endpoint, "https://push.example.test/sub/1");
    assert.equal(payload.keys.p256dh, "AQID");
    assert.equal(payload.keys.auth, "BAUG");
    assert.equal(payload.user_agent, "NodeTestAgent/1.0");
  });

  it("throws when subscription crypto keys are missing", () => {
    const emptySub = {
      endpoint: "https://push.example.test/sub/2",
      getKey() {
        return null;
      },
    };
    assert.throws(() => extractSubscriptionPayload(emptySub), /crypto keys/);
  });

  it("normalizes test push warning, error, and success payloads", () => {
    const warn = normalizeTestPushResult({ status: "warning", result: { total: 0, sent: 0 } });
    assert.equal(warn.success, false);
    assert.equal(warn.total, 0);

    const err = normalizeTestPushResult({
      status: "error",
      result: { total: 1, sent: 0, errors: ["VAPID fail"] },
    });
    assert.equal(err.success, false);
    assert.ok(err.message?.includes("VAPID fail"));

    const ok = normalizeTestPushResult({ status: "ok", result: { total: 1, sent: 1 } });
    assert.equal(ok.success, true);
    assert.equal(ok.sent, 1);
  });
});
