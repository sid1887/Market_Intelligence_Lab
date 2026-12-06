import crypto from "crypto";
import { NextRequest, NextResponse } from "next/server";

export function getBackendBase(): string {
  const raw =
    process.env.BACKEND_API_URL ||
    process.env.RENDER_BACKEND_URL ||
    "http://127.0.0.1:8000/api/v1";
  const cleaned = raw.replace(/\/+$/, "");
  return cleaned.endsWith("/api/v1") ? cleaned : `${cleaned}/api/v1`;
}

export function constantTimeEqual(a: string, b: string): boolean {
  const aBuf = Buffer.from(a, "utf8");
  const bBuf = Buffer.from(b, "utf8");
  if (aBuf.length !== bBuf.length) {
    return false;
  }
  return crypto.timingSafeEqual(aBuf, bBuf);
}

export function isSameOriginRequest(request: NextRequest): boolean {
  const reqHost = request.nextUrl.host;
  const origin = request.headers.get("origin");
  const referer = request.headers.get("referer");
  if (!origin && !referer) {
    return true;
  }
  try {
    if (origin) return new URL(origin).host === reqHost;
    if (referer) return new URL(referer).host === reqHost;
  } catch {
    return false;
  }
  return false;
}

export async function proxyBffRequest(
  request: NextRequest,
  backendNamespace: string,
  subpath: string
): Promise<NextResponse | Response> {
  try {
    const requiredUiToken = (process.env.MIL_UI_ACCESS_TOKEN || "").trim();
    if (!requiredUiToken) {
      return NextResponse.json(
        { error: "Service Unavailable: BFF access token (MIL_UI_ACCESS_TOKEN) is not configured." },
        { status: 503 }
      );
    }

    const method = request.method.toUpperCase();
    const isMutating = method !== "GET" && method !== "HEAD" && method !== "OPTIONS";
    if (isMutating && !isSameOriginRequest(request)) {
      return NextResponse.json(
        { error: "Forbidden: Cross-origin mutating request rejected." },
        { status: 403 }
      );
    }

    const providedUiToken = (
      request.headers.get("x-mil-access-token") ||
      request.cookies.get("mil_access_token")?.value ||
      ""
    ).trim();

    if (!providedUiToken || !constantTimeEqual(providedUiToken, requiredUiToken)) {
      return NextResponse.json(
        { error: "Unauthorized: Missing or invalid UI access token." },
        { status: 401 }
      );
    }

    const backendBase = getBackendBase();
    const urlObj = new URL(request.url);
    const ns = backendNamespace.replace(/^\/+|\/+$/g, "");
    const cleanSub = subpath.replace(/^\/+/, "");
    const joinedPath = [ns, cleanSub].filter(Boolean).join("/");
    const targetUrl = `${backendBase}/${joinedPath}${urlObj.search}`;

    const headers: Record<string, string> = {
      Accept: "application/json, text/event-stream, application/vnd.openxmlformats-officedocument.spreadsheetml.sheet, */*",
      "ngrok-skip-browser-warning": "true",
      "x-mil-access-token": requiredUiToken,
    };

    // Never forward client-supplied x-api-key; inject server-only MIL_API_KEY exclusively.
    const serverApiKey = (process.env.MIL_API_KEY || "").trim();
    if (serverApiKey) {
      headers["X-API-Key"] = serverApiKey;
    }

    const contentType = request.headers.get("content-type");
    if (contentType) headers["Content-Type"] = contentType;

    let body: ArrayBuffer | undefined = undefined;
    if (isMutating) {
      body = await request.arrayBuffer();
    }

    const backendRes = await fetch(targetUrl, {
      method,
      headers,
      body,
      cache: "no-store",
      signal: AbortSignal.timeout(55_000),
    });

    const outHeaders = new Headers();
    const resContentType = backendRes.headers.get("content-type");
    if (resContentType) outHeaders.set("Content-Type", resContentType);
    const resDisp = backendRes.headers.get("content-disposition");
    if (resDisp) outHeaders.set("Content-Disposition", resDisp);
    outHeaders.set("Cache-Control", "no-store");

    return new NextResponse(backendRes.body, {
      status: backendRes.status,
      headers: outHeaders,
    });
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : "BFF upstream proxy error";
    const isTimeout = err instanceof Error && (err.name === "TimeoutError" || err.name === "AbortError");
    return NextResponse.json({ error: msg }, { status: isTimeout ? 504 : 502 });
  }
}
