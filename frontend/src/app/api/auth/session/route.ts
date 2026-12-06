import { NextRequest, NextResponse } from "next/server";
import { constantTimeEqual, isSameOriginRequest } from "@/lib/server/bffProxy";

export const dynamic = "force-dynamic";

export async function GET(request: NextRequest) {
  const required = (process.env.MIL_UI_ACCESS_TOKEN || "").trim();
  if (!required) {
    return NextResponse.json(
      { authenticated: false, configured: false },
      { status: 503 }
    );
  }
  const provided = (
    request.headers.get("x-mil-access-token") ||
    request.cookies.get("mil_access_token")?.value ||
    ""
  ).trim();
  const authenticated = Boolean(provided && constantTimeEqual(provided, required));
  return NextResponse.json({ authenticated, configured: true }, { status: authenticated ? 200 : 401 });
}

export async function POST(request: NextRequest) {
  if (!isSameOriginRequest(request)) {
    return NextResponse.json({ error: "Forbidden: Cross-origin request rejected." }, { status: 403 });
  }
  const required = (process.env.MIL_UI_ACCESS_TOKEN || "").trim();
  if (!required) {
    return NextResponse.json(
      { error: "Service Unavailable: MIL_UI_ACCESS_TOKEN is not configured." },
      { status: 503 }
    );
  }
  let token = "";
  try {
    const body = (await request.json()) as { token?: string };
    token = (body?.token || "").trim();
  } catch {
    token = "";
  }
  if (!token || !constantTimeEqual(token, required)) {
    return NextResponse.json({ error: "Unauthorized: Invalid UI access token." }, { status: 401 });
  }
  const res = NextResponse.json({ authenticated: true }, { status: 200 });
  res.cookies.set("mil_access_token", required, {
    httpOnly: true,
    sameSite: "lax",
    secure: process.env.NODE_ENV === "production",
    path: "/",
    maxAge: 60 * 60 * 24 * 7,
  });
  return res;
}

export async function DELETE(request: NextRequest) {
  if (!isSameOriginRequest(request)) {
    return NextResponse.json({ error: "Forbidden: Cross-origin request rejected." }, { status: 403 });
  }
  const res = NextResponse.json({ authenticated: false }, { status: 200 });
  res.cookies.delete("mil_access_token");
  return res;
}
