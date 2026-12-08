/** Liveness check for hosting platforms. Not behind the dashboard password. */
export const dynamic = "force-dynamic";

export function GET() {
  return Response.json({ ok: true });
}
