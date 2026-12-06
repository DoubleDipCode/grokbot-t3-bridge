# resend-tidey-bridge

Cloudflare Worker (`https://resend-tidey-bridge.doubledipcode.workers.dev`) that receives Resend
`inbox.email.received` webhooks and forwards them to Tidey's OpenBot webhook routine
"Resend anton@atollhq.com triage".

1. Verifies the inbound Resend (Svix) signature with `RESEND_WEBHOOK_SECRET` (rejects with 400 on failure, 5 min clock skew).
2. Acks other event types with 200 and does not forward them.
3. Forwards `{"type":"resend.inbox.email.received","occurredAt":<ISO>,"data":<Resend event>}` to OpenBot,
   signed per [Standard Webhooks](https://www.standardwebhooks.com/): `webhook-id` (the Svix message id, so retries dedupe),
   `webhook-timestamp` (unix seconds), `webhook-signature: v1,<base64 HMAC-SHA256 of "<id>.<ts>.<body>">`,
   keyed with the base64-decoded `whsec_` secret.
4. Keeps the body under 60 KB: long strings are truncated, attachment content is dropped, then `html`, `raw`, `headers`, `text` are dropped in turn, with a core-fields fallback.

Returns 502 if OpenBot answers non-2xx or times out (10 s), so Resend retries.

## Secrets

Set from files, never on a command line:

```sh
npx wrangler@latest secret put OPENBOT_WEBHOOK_URL    --name resend-tidey-bridge < path/to/url-file
npx wrangler@latest secret put OPENBOT_WEBHOOK_SECRET --name resend-tidey-bridge < path/to/whsec-file
```

`RESEND_WEBHOOK_SECRET` is the Resend webhook signing secret (already set). The old
`GROKBOT_WEBHOOK_URL` / `GROKBOT_WEBHOOK_KEY` secrets were removed on 2026-12-06.

## Develop

```sh
npm test       # Node 20+, no dependencies
npx wrangler@latest deploy
```
