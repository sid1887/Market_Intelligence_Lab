import { NextRequest, NextResponse } from "next/server";

export function getBackendBase(): string {
  const raw =
    process.env.BACKEND_API_URL ||
    process.env.RENDER_BACKEND_URL ||
    process.env.NEXT_PUBLIC_API_URL ||
    "http://127.0.0.1:8000/api/v1";
  const cleaned = raw.replace(/\/+$/, "");
  return cleaned.endsWith("/api/v1") ? cleaned : `${cleaned}/api/v1`;
}

export async function proxyBffRequest(
  request: NextRequest,
  backendNamespace: string,
  subpath: string,
  options: { requireUiTokenOnAll?: boolean } = {}
): Promise<NextResponse | Response> {
  try {
    const backendBase = getBackendBase();
    const urlObj = new URL(request.url);
    const targetUrl = `${backendBase}/${backendNamespace}/${subpath}${urlObj.search}`;

    const headers: Record<string, string> = {
      Accept: "application/json, text/event-stream, application/vnd.openxmlformats-officedocument.spreadsheetml.sheet, */*",
      "ngrok-skip-browser-warning": "true",
    };

    const method = request.method;
    const requiredUiToken = (process.env.MIL_UI_ACCESS_TOKEN || "").trim();
    const isMutating = method !== "GET" && method !== "HEAD";
    const isSensitive =
      options.requireUiTokenOnAll ||
      subpath.startsWith("tradebook/") ||
      subpath.startsWith("trader-dna");

    if (requiredUiToken) {
      const providedUiToken =
        request.headers.get("x-mil-access-token") ||
        request.cookies.get("mil_access_token")?.value ||
        "";
      if (providedUiToken !== requiredUiToken) {
        return NextResponse.json(
          { error: "Unauthorized: Missing or invalid UI access token." },
          { status: 401 }
        );
      }
    } else if (process.env.NODE_ENV === "production" && (isMutating || isSensitive)) {
      const reqHost = request.nextUrl.host;
      const origin = request.headers.get("origin");
      const referer = request.headers.get("referer");
      let sameOrigin = false;
      try {
        if (origin && new URL(origin).host === reqHost) sameOrigin = true;
        else if (!origin && referer && new URL(referer).host === reqHost) sameOrigin = true;
      } catch {
        sameOrigin = false;
      }
      const clientKey = (request.headers.get("x-api-key") || "").trim();
      const serverApiKey = (process.env.MIL_API_KEY || "").trim();
      if (!sameOrigin && (!serverApiKey || clientKey !== serverApiKey)) {
        return NextResponse.json(
          { error: "Forbidden: Cross-origin unauthenticated request rejected." },
          { status: 403 }
        );
      }
    }

    const serverApiKey = (process.env.MIL_API_KEY || "").trim();
    if (serverApiKey) {
      headers["X-API-Key"] = serverApiKey;
    } else {
      const clientKey = request.headers.get("x-api-key");
      if (clientKey) headers["X-API-Key"] = clientKey;
    }

    const contentType = request.headers.get("content-type");
    if (contentType) headers["Content-Type"] = contentType;

    let body: ArrayBuffer | undefined = undefined;
    if (method !== "GET" && method !== "HEAD") {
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
