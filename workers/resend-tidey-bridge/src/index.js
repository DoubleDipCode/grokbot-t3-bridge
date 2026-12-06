/**
 * Resend -> Tidey bridge
 *
 * Verifies the Resend (Svix) signature on `inbox.email.received` webhooks, then forwards the
 * event to Tidey's OpenBot webhook routine, signed per Standard Webhooks.
 *
 * Secrets (set with `wrangler secret put`, never commit values):
 *   RESEND_WEBHOOK_SECRET   Resend/Svix signing secret (whsec_...)
 *   OPENBOT_WEBHOOK_URL     OpenBot routine webhook URL
 *   OPENBOT_WEBHOOK_SECRET  OpenBot Standard Webhooks signing secret (whsec_...)
 */
import { ALLOWED_TYPE, buildForwardBody, signStandardWebhook, verifySvix } from "./lib.js";

const UPSTREAM_TIMEOUT_MS = 10_000;

const json = (obj, status = 200) =>
  new Response(JSON.stringify(obj), { status, headers: { "content-type": "application/json" } });

export default {
  async fetch(request, env) {
    if (request.method === "GET") {
      return new Response("resend-tidey-bridge ok", { status: 200 });
    }
    if (request.method !== "POST") {
      return new Response("Method not allowed", { status: 405 });
    }

    const missing = ["RESEND_WEBHOOK_SECRET", "OPENBOT_WEBHOOK_URL", "OPENBOT_WEBHOOK_SECRET"].filter(
      (k) => !env[k]
    );
    if (missing.length) {
      return new Response(`Missing secrets: ${missing.join(", ")}`, { status: 503 });
    }

    const body = await request.text();
    const id = request.headers.get("svix-id");
    const timestamp = request.headers.get("svix-timestamp");
    const signature = request.headers.get("svix-signature");
    if (!id || !timestamp || !signature) {
      return new Response("Missing Svix headers", { status: 400 });
    }

    try {
      await verifySvix(env.RESEND_WEBHOOK_SECRET, body, { id, timestamp, signature });
    } catch (err) {
      return new Response(`Invalid signature: ${err.message || err}`, { status: 400 });
    }

    let event;
    try {
      event = JSON.parse(body);
    } catch {
      return new Response("Invalid JSON", { status: 400 });
    }

    if (event?.type !== ALLOWED_TYPE) {
      // Ack unrelated events so Resend does not retry.
      return json({ ok: true, skipped: event?.type || "unknown" });
    }

    const forwardBody = buildForwardBody(event);
    // Reuse the Svix message id so Resend retries of one event share one webhook-id (dedupe upstream).
    const signed = await signStandardWebhook(env.OPENBOT_WEBHOOK_SECRET, id, forwardBody);

    let upstream;
    try {
      upstream = await fetch(env.OPENBOT_WEBHOOK_URL.trim(), {
        method: "POST",
        headers: { "content-type": "application/json", ...signed },
        body: forwardBody,
        signal: AbortSignal.timeout(UPSTREAM_TIMEOUT_MS),
      });
    } catch {
      // Fixed code only: exception text can contain the private upstream URL.
      return json({ ok: false, error: "upstream_unreachable" }, 502);
    }

    if (!upstream.ok) {
      // Status only: never echo the upstream body or URL back to the caller.
      return json({ ok: false, error: "upstream_error", upstreamStatus: upstream.status }, 502);
    }

    return json({ ok: true, forwarded: ALLOWED_TYPE, upstreamStatus: upstream.status });
  },
};
