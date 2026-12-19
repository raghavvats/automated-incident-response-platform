import { NextRequest } from "next/server";

const PLATFORM_URL = process.env.PLATFORM_URL ?? "http://localhost:8000";

async function proxy(req: NextRequest, { params }: { params: Promise<{ path: string[] }> }) {
  const { path } = await params;
  const url = `${PLATFORM_URL}/api/${path.join("/")}${req.nextUrl.search}`;
  const init: RequestInit = {
    method: req.method,
    headers: { "content-type": req.headers.get("content-type") ?? "application/json" },
    cache: "no-store",
  };
  if (req.method !== "GET" && req.method !== "HEAD") init.body = await req.text();
  try {
    const resp = await fetch(url, init);
    return new Response(await resp.text(), {
      status: resp.status,
      headers: { "content-type": resp.headers.get("content-type") ?? "application/json" },
    });
  } catch (err) {
    return Response.json({ detail: `platform unreachable: ${String(err)}` }, { status: 502 });
  }
}

export const GET = proxy;
export const POST = proxy;
export const dynamic = "force-dynamic";
