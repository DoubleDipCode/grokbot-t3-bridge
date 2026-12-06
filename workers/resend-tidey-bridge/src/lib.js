/**
 * Pure helpers for the Resend -> OpenBot bridge.
 * No Worker-only APIs beyond Web Crypto, fetch-free, so Node's test runner can import them.
 */

export const ALLOWED_TYPE = "inbox.email.received";
export const FORWARD_TYPE = "resend.inbox.email.received";

/** OpenBot webhook bodies must stay under 64 KB. Leave headroom. */
export const MAX_BODY_BYTES = 60 * 1024;
const MAX_STRING_CHARS = 8000;
const SVIX_MAX_SKEW_SECONDS = 300;

const encoder = new TextEncoder();

export function decodeWhsec(secret) {
  const trimmed = String(secret).trim();
  const raw = trimmed.startsWith("whsec_") ? trimmed.slice("whsec_".length) : trimmed;
  const bin = atob(raw);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

export function bufferToBase64(buf) {
  const bytes = new Uint8Array(buf);
  let s = "";
  for (const b of bytes) s += String.fromCharCode(b);
  return btoa(s);
}

export function timingSafeEqual(a, b) {
  if (a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

/** base64(HMAC-SHA256("<id>.<timestamp>.<body>")) keyed with the decoded whsec_ secret. */
export async function hmacSignature(secret, id, timestamp, body) {
  const key = await crypto.subtle.importKey(
    "raw",
    decodeWhsec(secret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"]
  );
  const mac = await crypto.subtle.sign("HMAC", key, encoder.encode(`${id}.${timestamp}.${body}`));
  return bufferToBase64(mac);
}

/**
 * Verify a Resend (Svix) signature. Throws on failure.
 * Svix and Standard Webhooks use the same scheme, only the header prefix differs.
 */
export async function verifySvix(secret, body, headers, nowSeconds = Math.floor(Date.now() / 1000)) {
  const ts = Number(headers.timestamp);
  if (!Number.isFinite(ts)) throw new Error("bad timestamp");
  if (Math.abs(nowSeconds - ts) > SVIX_MAX_SKEW_SECONDS) throw new Error("timestamp skew");

  const expected = await hmacSignature(secret, headers.id, headers.timestamp, body);
  const candidates = headers.signature.split(" ").flatMap((part) => {
    const [version, value] = part.split(",", 2);
    return version === "v1" && value ? [value] : [];
  });
  if (!candidates.length) throw new Error("no v1 signature");
  if (!candidates.some((c) => timingSafeEqual(c, expected))) throw new Error("mismatch");
}

/** Build Standard Webhooks headers for an outgoing body. */
export async function signStandardWebhook(secret, id, body, nowSeconds = Math.floor(Date.now() / 1000)) {
  const timestamp = String(nowSeconds);
  const sig = await hmacSignature(secret, id, timestamp, body);
  return {
    "webhook-id": id,
    "webhook-timestamp": timestamp,
    "webhook-signature": `v1,${sig}`,
  };
}

function byteLength(s) {
  return encoder.encode(s).length;
}

function truncateString(s) {
  return s.length > MAX_STRING_CHARS ? `${s.slice(0, MAX_STRING_CHARS)}…[truncated ${s.length - MAX_STRING_CHARS} chars]` : s;
}

function trimValue(v) {
  if (typeof v === "string") return truncateString(v);
  if (Array.isArray(v)) return v.map(trimValue);
  if (v && typeof v === "object") {
    const out = {};
    for (const [k, val] of Object.entries(v)) out[k] = trimValue(val);
    return out;
  }
  return v;
}

/** Drop attachment content, keep its metadata. */
function trimAttachments(list) {
  if (!Array.isArray(list)) return list;
  return list.map((a) => {
    if (!a || typeof a !== "object") return a;
    const { content, data, base64, raw, ...rest } = a;
    return trimValue(rest);
  });
}

/**
 * Trim the Resend event so the forwarded body fits under MAX_BODY_BYTES.
 * First pass: truncate long strings and drop attachment content.
 * Fallback passes: drop html, then text, then raw/headers, then everything but core fields.
 */
export function trimEventForForward(event) {
  const copy = JSON.parse(JSON.stringify(event));
  if (copy.data && typeof copy.data === "object") {
    if ("attachments" in copy.data) copy.data.attachments = trimAttachments(copy.data.attachments);
  }
  return trimValue(copy);
}

export function buildForwardBody(event, now = new Date()) {
  const wrap = (data) =>
    JSON.stringify({ type: FORWARD_TYPE, occurredAt: now.toISOString(), data });

  let data = trimEventForForward(event);
  let body = wrap(data);
  const dropOrder = ["html", "raw", "headers", "text"];
  for (const field of dropOrder) {
    if (byteLength(body) <= MAX_BODY_BYTES) break;
    if (data.data && typeof data.data === "object" && field in data.data) {
      delete data.data[field];
      body = wrap(data);
    }
  }
  // Last resort: core fields only, with per-string caps shrunk until the UTF-8 byte size fits.
  // The final cap is small enough that 20 four-byte-per-char addresses plus the other fields
  // always stay far below MAX_BODY_BYTES.
  const d = event?.data || {};
  for (const cap of [2000, 500, 100, 20]) {
    if (byteLength(body) <= MAX_BODY_BYTES) break;
    data = {
      type: event?.type,
      created_at: event?.created_at,
      data: {
        email_id: cut(d.email_id ?? d.id ?? null, cap),
        inbox_id: cut(d.inbox_id ?? null, cap),
        thread_id: cut(d.thread_id ?? null, cap),
        from: cut(d.from ?? null, cap),
        to: cut(d.to ?? null, cap),
        subject: cut(d.subject ?? null, cap),
        created_at: cut(d.created_at ?? null, cap),
        truncated: true,
      },
    };
    body = wrap(data);
  }
  return body;
}

/** Cap every string at `cap` chars and every array at 20 entries, recursively. */
function cut(v, cap) {
  if (typeof v === "string") return v.length > cap ? v.slice(0, cap) : v;
  if (Array.isArray(v)) return v.slice(0, 20).map((x) => cut(x, cap));
  if (v && typeof v === "object") {
    return Object.fromEntries(Object.entries(v).slice(0, 20).map(([k, x]) => [k, cut(x, cap)]));
  }
  return v;
}
