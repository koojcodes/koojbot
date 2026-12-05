import { NextResponse } from "next/server";
import { readScoreboard } from "@/lib/blob";
import { authorizeApi } from "@/lib/gate";
import { mockScoreboard } from "@/lib/mock";

export const dynamic = "force-dynamic";
export const runtime = "nodejs";

export async function GET(request: Request) {
  const denied = authorizeApi(request);
  if (denied) return denied;

  const headers = { "Cache-Control": "private, no-store" };
  const live = await readScoreboard();
  if (live) {
    return NextResponse.json({ ...live, source: "blob" }, { headers });
  }
  if (process.env.NODE_ENV !== "production") {
    return NextResponse.json({ ...mockScoreboard(), source: "mock" }, { headers });
  }
  return NextResponse.json({ error: "scoreboard unavailable" }, { status: 503, headers });
}
