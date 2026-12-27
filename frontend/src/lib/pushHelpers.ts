/**
 * Pure Web Push client helpers (B-10), free of Next.js / directory imports
 * so they can be tested directly under Node ESM and used in pushNotifications.ts.
 */

export function urlBase64ToUint8Array(base64String: string): Uint8Array {
  const padding = "=".repeat((4 - (base64String.length % 4)) % 4);
  const base64 = (base64String + padding).replace(/-/g, "+").replace(/_/g, "/");

  const decodeBase64 =
    typeof window !== "undefined" && typeof window.atob === "function"
      ? window.atob
      : (s: string) => Buffer.from(s, "base64").toString("binary");
  const rawData = decodeBase64(base64);
  const outputArray = new Uint8Array(rawData.length);

  for (let i = 0; i < rawData.length; ++i) {
    outputArray[i] = rawData.charCodeAt(i);
  }
  return outputArray;
}

export function extractSubscriptionPayload(
  subscription: { endpoint: string; getKey(name: "p256dh" | "auth"): ArrayBuffer | null },
  userAgent: string = typeof navigator !== "undefined" ? navigator.userAgent : "unknown"
): { endpoint: string; keys: { p256dh: string; auth: string }; user_agent: string } {
  const rawKey = subscription.getKey("p256dh");
  const rawAuth = subscription.getKey("auth");
  if (!rawKey || !rawAuth) {
    throw new Error("Unable to extract subscription crypto keys.");
  }
  const encodeBase64 =
    typeof btoa === "function"
      ? (buf: ArrayBuffer) => btoa(String.fromCharCode.apply(null, Array.from(new Uint8Array(buf))))
      : (buf: ArrayBuffer) => Buffer.from(new Uint8Array(buf)).toString("base64");
  return {
    endpoint: subscription.endpoint,
    keys: {
      p256dh: encodeBase64(rawKey),
      auth: encodeBase64(rawAuth),
    },
    user_agent: userAgent,
  };
}

export function normalizeTestPushResult(res: {
  status: string;
  message?: string;
  result?: { sent?: number; total?: number; failed?: number; errors?: string[] };
}): { success: boolean; message?: string; total?: number; sent?: number } {
  const total = res.result?.total ?? 0;
  const sent = res.result?.sent ?? 0;

  if (res.status === "warning" || total === 0) {
    return {
      success: false,
      total,
      sent,
      message:
        res.message ||
        "No active push subscriptions registered on server. Tap 'Enable Mobile Push Notifications' to register this device.",
    };
  }
  if (res.status === "error" || sent === 0) {
    const errDetail = res.result?.errors?.join("; ") || res.message || "Failed to deliver push notification.";
    return { success: false, total, sent, message: errDetail };
  }
  return {
    success: true,
    total,
    sent,
    message: res.message || `Delivered test alert to ${sent} of ${total} device(s).`,
  };
}
