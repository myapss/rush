/**
 * Password-protects the whole dashboard (pages and the /api proxy) with HTTP
 * Basic auth once DASHBOARD_PASSWORD is set. Needed before the dashboard is
 * given a public URL (e.g. on Railway): it can approve and post comments.
 *
 * On Railway the dashboard refuses to serve at all without a password, so a
 * forgotten variable never leaves it open to the internet.
 */
import { timingSafeEqual } from "node:crypto";
import { NextResponse } from "next/server";
import type { NextRequest } from "next/server";

function same(a: string, b: string): boolean {
  const x = Buffer.from(a);
  const y = Buffer.from(b);
  return x.length === y.length && timingSafeEqual(x, y);
}

function challenge(): NextResponse {
  return new NextResponse("Authentication required", {
    status: 401,
    headers: { "WWW-Authenticate": 'Basic realm="Research agent", charset="UTF-8"' },
  });
}

export function proxy(request: NextRequest) {
  const password = process.env.DASHBOARD_PASSWORD;
  const user = process.env.DASHBOARD_USER || "admin";
  if (!password) {
    if (process.env.RAILWAY_ENVIRONMENT_NAME) {
      return new NextResponse("Set DASHBOARD_PASSWORD on this service before using it.", {
        status: 503,
      });
    }
    return NextResponse.next();
  }
  const header = request.headers.get("authorization") ?? "";
  if (!header.startsWith("Basic ")) return challenge();
  let decoded = "";
  try {
    decoded = Buffer.from(header.slice(6), "base64").toString("utf8");
  } catch {
    return challenge();
  }
  const sep = decoded.indexOf(":");
  if (sep < 0) return challenge();
  const ok = same(decoded.slice(0, sep), user) && same(decoded.slice(sep + 1), password);
  return ok ? NextResponse.next() : challenge();
}

export const config = {
  // Everything except build assets and the health check.
  matcher: ["/((?!_next/static|_next/image|favicon.ico|healthz).*)"],
};
