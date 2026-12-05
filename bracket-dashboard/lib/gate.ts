import { timingSafeEqual } from "crypto";
import { NextResponse } from "next/server";
import type { NextRequest } from "next/server";

export const COOKIE = "bracket_key";

export function dashboardToken(): string {
  return (process.env.DASHBOARD_TOKEN ?? "").trim();
}

export function keyMatches(presented: string | null | undefined, token: string): boolean {
  if (!presented || !token) return false;
  const left = Buffer.from(presented);
  const right = Buffer.from(token);
  if (left.length !== right.length) return false;
  return timingSafeEqual(left, right);
}

function applyCookie(response: NextResponse, token: string): void {
  response.cookies.set(COOKIE, token, {
    httpOnly: true,
    sameSite: "lax",
    secure: process.env.NODE_ENV === "production",
    path: "/",
    maxAge: 60 * 60 * 24 * 30,
  });
}

export function gateRequest(request: NextRequest): NextResponse {
  const token = dashboardToken();
  if (!token) return new NextResponse("Unauthorized", { status: 401 });

  const key = request.nextUrl.searchParams.get("key");
  const cookie = request.cookies.get(COOKIE)?.value;
  if (key && keyMatches(key, token)) {
    const clean = request.nextUrl.clone();
    clean.searchParams.delete("key");
    const response = NextResponse.redirect(clean);
    applyCookie(response, token);
    return response;
  }
  if (keyMatches(cookie, token)) return NextResponse.next();
  return new NextResponse("Unauthorized", { status: 401 });
}

export function authorizeApi(request: Request): NextResponse | null {
  const token = dashboardToken();
  if (!token) return new NextResponse("Unauthorized", { status: 401 });
  const url = new URL(request.url);
  const cookie = readCookie(request.headers.get("cookie") ?? "", COOKIE);
  if (keyMatches(url.searchParams.get("key"), token) || keyMatches(cookie, token)) {
    return null;
  }
  return new NextResponse("Unauthorized", { status: 401 });
}

function readCookie(header: string, name: string): string | null {
  for (const part of header.split(";")) {
    const [rawKey, ...rest] = part.trim().split("=");
    if (rawKey === name) return decodeURIComponent(rest.join("="));
  }
  return null;
}
