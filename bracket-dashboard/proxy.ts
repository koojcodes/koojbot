import type { NextRequest } from "next/server";
import { gateRequest } from "@/lib/gate";

export function proxy(request: NextRequest) {
  return gateRequest(request);
}

export const config = {
  matcher: ["/((?!_next/static|_next/image|favicon.ico|robots.txt).*)"],
};
