import { NextRequest } from "next/server";
import { proxyBffRequest } from "@/lib/server/bffProxy";

export const dynamic = "force-dynamic";
export const maxDuration = 60;

export async function GET(request: NextRequest, context: { params: { path?: string[] } }) {
  const subpath = context.params.path ? context.params.path.join("/") : "";
  return proxyBffRequest(request, "push", subpath);
}

export async function POST(request: NextRequest, context: { params: { path?: string[] } }) {
  const subpath = context.params.path ? context.params.path.join("/") : "";
  return proxyBffRequest(request, "push", subpath);
}

export async function DELETE(request: NextRequest, context: { params: { path?: string[] } }) {
  const subpath = context.params.path ? context.params.path.join("/") : "";
  return proxyBffRequest(request, "push", subpath);
}
