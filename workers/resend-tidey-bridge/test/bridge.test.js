import { test } from "node:test";
import assert from "node:assert/strict";
import { createHmac } from "node:crypto";

import worker from "../src/index.js";
import {
  MAX_BODY_BYTES,
  buildForwardBody,
  signStandardWebhook,
  verifySvix,
} from "../src/lib.js";

// Fake secrets only. whsec_ + base64 of 24 bytes.
const FAKE_KEY_BYTES = Buffer.from("0123456789abcdef01234567");
const FAKE_SECRET = `whsec_${FAKE_KEY_BYTES.toString("base64")}`;
const FAKE_RESEND_SECRET = `whsec_${Buffer.from("resend-fake-secret-bytes!!").toString("base64")}`;

/** Independent reference implementation using node:crypto. */
function referenceSig(keyBytes, id, ts, body) {
  return createHmac("sha256", keyBytes).update(`${id}.${ts}.${body}`).digest("base64");
}

test("signStandardWebhook matches an independent HMAC and header format", async () => {
  const body = '{"hello":"world"}';
  const now = 1_800_000_000;
  const h = await signStandardWebhook(FAKE_SECRET, "msg_abc", body, now);
  assert.equal(h["webhook-id"], "msg_abc");
  assert.equal(h["webhook-timestamp"], String(now));
  assert.equal(h["webhook-signature"], `v1,${referenceSig(FAKE_KEY_BYTES, "msg_abc", now, body)}`);
});

test("signStandardWebhook accepts a secret without the whsec_ prefix", async () => {
  const bare = FAKE_KEY_BYTES.toString("base64");
  const a = await signStandardWebhook(bare, "id1", "x", 100);
  const b = await signStandardWebhook(FAKE_SECRET, "id1", "x", 100);
  assert.deepEqual(a, b);
});

test("verifySvix accepts a valid signature, including among several", async () => {
  const body = '{"type":"inbox.email.received"}';
  const ts = 1_800_000_000;
  const good = referenceSig(Buffer.from("resend-fake-secret-bytes!!"), "msg_1", ts, body);
  await verifySvix(FAKE_RESEND_SECRET, body, { id: "msg_1", timestamp: String(ts), signature: `v1,${good}` }, ts);
  await verifySvix(
    FAKE_RESEND_SECRET,
    body,
    { id: "msg_1", timestamp: String(ts), signature: `v1,AAAA v1,${good}` },
    ts + 10
  );
});

test("verifySvix rejects bad signature, tampered body, skew, bad timestamp, wrong version", async () => {
  const body = '{"a":1}';
  const ts = 1_800_000_000;
  const good = referenceSig(Buffer.from("resend-fake-secret-bytes!!"), "m", ts, body);
  const h = { id: "m", timestamp: String(ts), signature: `v1,${good}` };

  await assert.rejects(verifySvix(FAKE_RESEND_SECRET, body, { ...h, signature: "v1,AAAA" }, ts), /mismatch/);
  await assert.rejects(verifySvix(FAKE_RESEND_SECRET, body + " ", h, ts), /mismatch/);
  await assert.rejects(verifySvix(FAKE_RESEND_SECRET, body, h, ts + 301), /skew/);
  await assert.rejects(verifySvix(FAKE_RESEND_SECRET, body, { ...h, timestamp: "nope" }, ts), /bad timestamp/);
  await assert.rejects(verifySvix(FAKE_RESEND_SECRET, body, { ...h, signature: `v2,${good}` }, ts), /no v1/);
  await assert.rejects(verifySvix(FAKE_SECRET, body, h, ts), /mismatch/);
});

test("buildForwardBody wraps the event and keeps small payloads intact", () => {
  const event = { type: "inbox.email.received", data: { email_id: "e1", subject: "Hi", from: "a@b.c" } };
  const parsed = JSON.parse(buildForwardBody(event, new Date("2026-12-06T10:00:00Z")));
  assert.equal(parsed.type, "resend.inbox.email.received");
  assert.equal(parsed.occurredAt, "2026-12-06T10:00:00.000Z");
  assert.deepEqual(parsed.data, event);
});

test("buildForwardBody keeps large payloads under 64 KB and drops attachment content", () => {
  const event = {
    type: "inbox.email.received",
    data: {
      email_id: "e1",
      subject: "Big",
      from: "a@b.c",
      html: "x".repeat(500_000),
      text: "y".repeat(500_000),
      attachments: Array.from({ length: 50 }, (_, i) => ({
        filename: `f${i}.pdf`,
        content_type: "application/pdf",
        content: "z".repeat(100_000),
      })),
    },
  };
  const body = buildForwardBody(event);
  assert.ok(new TextEncoder().encode(body).length <= MAX_BODY_BYTES);
  const parsed = JSON.parse(body);
  assert.equal(parsed.data.data.subject, "Big");
  assert.equal(parsed.data.data.attachments?.[0]?.content, undefined);
});

test("buildForwardBody falls back to core fields when metadata alone is too big", () => {
  const event = {
    type: "inbox.email.received",
    data: {
      email_id: "e1",
      subject: "Core",
      from: "a@b.c",
      to: Array.from({ length: 5000 }, (_, i) => `user${i}@example.com`),
    },
  };
  const body = buildForwardBody(event);
  assert.ok(new TextEncoder().encode(body).length <= MAX_BODY_BYTES);
  assert.equal(JSON.parse(body).data.data.subject, "Core");
});

test("buildForwardBody stays under the byte budget with multibyte core fields", () => {
  const cjk = "漢".repeat(8000);
  const emoji = "😀".repeat(8000);
  const event = {
    type: "inbox.email.received",
    data: {
      email_id: "e1",
      from: cjk,
      to: [cjk, emoji, ...Array.from({ length: 100 }, () => cjk)],
      subject: emoji,
      html: cjk,
      text: emoji,
    },
  };
  const body = buildForwardBody(event);
  assert.ok(new TextEncoder().encode(body).length <= MAX_BODY_BYTES);
  assert.equal(JSON.parse(body).data.data.email_id, "e1");
});

// --- Worker handler end to end, with a mocked upstream fetch ---

function makeEnv() {
  return {
    RESEND_WEBHOOK_SECRET: FAKE_RESEND_SECRET,
    OPENBOT_WEBHOOK_URL: "https://openbot.example.test/hooks/abc",
    OPENBOT_WEBHOOK_SECRET: FAKE_SECRET,
  };
}

function svixRequest(bodyObj, { secretBytes = Buffer.from("resend-fake-secret-bytes!!"), id = "msg_test1", ts } = {}) {
  const body = JSON.stringify(bodyObj);
  const timestamp = String(ts ?? Math.floor(Date.now() / 1000));
  return new Request("https://bridge.example.test/", {
    method: "POST",
    headers: {
      "svix-id": id,
      "svix-timestamp": timestamp,
      "svix-signature": `v1,${referenceSig(secretBytes, id, timestamp, body)}`,
    },
    body,
  });
}

async function withMockFetch(impl, fn) {
  const calls = [];
  const original = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    calls.push({ url, init });
    return impl(url, init);
  };
  try {
    await fn(calls);
  } finally {
    globalThis.fetch = original;
  }
}

const EVENT = {
  type: "inbox.email.received",
  data: { email_id: "e1", from: "a@b.c", subject: "BOA-7670 test, no action needed" },
};

test("worker forwards a valid inbox.email.received event with a valid Standard Webhooks signature", async () => {
  await withMockFetch(
    () => new Response("ok", { status: 200 }),
    async (calls) => {
      const res = await worker.fetch(svixRequest(EVENT), makeEnv());
      assert.equal(res.status, 200);
      assert.equal(calls.length, 1);
      const { url, init } = calls[0];
      assert.equal(url, "https://openbot.example.test/hooks/abc");
      assert.equal(init.method, "POST");
      const h = init.headers;
      assert.equal(h["webhook-id"], "msg_test1");
      assert.match(h["webhook-timestamp"], /^\d{10}$/);
      assert.equal(
        h["webhook-signature"],
        `v1,${referenceSig(FAKE_KEY_BYTES, h["webhook-id"], h["webhook-timestamp"], init.body)}`
      );
      const sent = JSON.parse(init.body);
      assert.equal(sent.type, "resend.inbox.email.received");
      assert.ok(!Number.isNaN(Date.parse(sent.occurredAt)));
      assert.deepEqual(sent.data, EVENT);
    }
  );
});

test("worker rejects a bad Resend signature and does not forward", async () => {
  await withMockFetch(
    () => new Response("ok"),
    async (calls) => {
      const res = await worker.fetch(svixRequest(EVENT, { secretBytes: Buffer.from("wrong") }), makeEnv());
      assert.equal(res.status, 400);
      assert.equal(calls.length, 0);
    }
  );
});

test("worker rejects missing Svix headers", async () => {
  const req = new Request("https://bridge.example.test/", { method: "POST", body: "{}" });
  const res = await worker.fetch(req, makeEnv());
  assert.equal(res.status, 400);
});

test("worker acks but does not forward other event types", async () => {
  await withMockFetch(
    () => new Response("ok"),
    async (calls) => {
      const res = await worker.fetch(svixRequest({ type: "email.sent", data: {} }), makeEnv());
      assert.equal(res.status, 200);
      assert.equal(calls.length, 0);
    }
  );
});

test("worker returns 502 when OpenBot answers non-2xx, without leaking upstream body or URL", async () => {
  await withMockFetch(
    () => new Response("secret-diagnostic https://openbot.example.test/hooks/abc", { status: 401 }),
    async () => {
      const res = await worker.fetch(svixRequest(EVENT), makeEnv());
      assert.equal(res.status, 502);
      const text = await res.text();
      assert.equal(JSON.parse(text).upstreamStatus, 401);
      assert.ok(!text.includes("secret-diagnostic"));
      assert.ok(!text.includes("openbot.example.test"));
    }
  );
});

test("worker returns a fixed 502 when the upstream fetch throws, without leaking the URL", async () => {
  await withMockFetch(
    () => {
      throw new Error("connect failed to https://openbot.example.test/hooks/abc");
    },
    async () => {
      const res = await worker.fetch(svixRequest(EVENT), makeEnv());
      assert.equal(res.status, 502);
      const text = await res.text();
      assert.deepEqual(JSON.parse(text), { ok: false, error: "upstream_unreachable" });
      assert.ok(!text.includes("openbot.example.test"));
    }
  );
});

test("worker returns 503 when secrets are missing, GET is ok, other methods 405", async () => {
  const noSecrets = await worker.fetch(svixRequest(EVENT), {});
  assert.equal(noSecrets.status, 503);
  const get = await worker.fetch(new Request("https://bridge.example.test/"), makeEnv());
  assert.equal(get.status, 200);
  const put = await worker.fetch(new Request("https://bridge.example.test/", { method: "PUT" }), makeEnv());
  assert.equal(put.status, 405);
});
