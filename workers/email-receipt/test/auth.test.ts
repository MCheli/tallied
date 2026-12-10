// pnpm test  (node --test "test/*.test.ts"; Node 24 runs TypeScript directly)
import assert from "node:assert/strict";
import { test } from "node:test";

import { parseAuthResults, senderIsAuthenticated } from "../src/auth.ts";

const SENDER = "claudius@example.com";
const BODY = "\r\n\r\nYour order of 2 items has shipped.\r\n";

function message(cloudflareHeaders: string[], senderHeaders: string[] = []): string {
  const received = "Received: from mail-a1.example.net (mail-a1.example.net [192.0.2.10])\r\n" +
    "\tby mx.cloudflare.net (Postfix) with ESMTPS id ABC123 for <receipts@tallied.dev>";
  const own = [
    "From: Claudius Banks <claudius@example.com>",
    "To: receipts@tallied.dev",
    "Subject: Fwd: Your order",
    ...senderHeaders,
  ];
  return [...cloudflareHeaders, received, ...own].join("\r\n") + BODY;
}

test("SPF pass for the envelope sender is accepted", () => {
  const raw = message([
    "Authentication-Results: mx.cloudflare.net; spf=pass (mx.cloudflare.net: domain of claudius@example.com designates 192.0.2.10 as permitted sender) smtp.mailfrom=claudius@example.com",
  ]);
  assert.deepEqual(senderIsAuthenticated(raw, SENDER), { ok: true, method: "spf", reason: "spf=pass for the sender" });
});

test("DKIM pass for the sender's domain in a folded ARC header is accepted", () => {
  const raw = message([
    "ARC-Authentication-Results: i=1; mx.cloudflare.net;\r\n\tdkim=pass header.d=example.com header.s=s1 header.b=AbC;\r\n\tspf=softfail smtp.mailfrom=claudius@example.com;\r\n\tdmarc=pass header.from=example.com",
  ]);
  const verdict = senderIsAuthenticated(raw, "Claudius@Example.com");
  assert.equal(verdict.ok, true);
  assert.equal(verdict.method, "dkim");
});

test("DKIM pass for a parent domain counts (relaxed alignment)", () => {
  const raw = message(["Authentication-Results: mx.cloudflare.net; dkim=pass header.d=example.com"]);
  assert.equal(senderIsAuthenticated(raw, "claudius@mail.example.com").ok, true);
});

test("no pass at all is refused", () => {
  const raw = message([
    "Authentication-Results: mx.cloudflare.net; dkim=none; spf=fail smtp.mailfrom=claudius@example.com; dmarc=fail header.from=example.com",
  ]);
  assert.deepEqual(senderIsAuthenticated(raw, SENDER), { ok: false, reason: "no SPF or DKIM pass for the sender" });
});

test("a pass for someone else's address or domain is refused", () => {
  const raw = message([
    "Authentication-Results: mx.cloudflare.net; spf=pass smtp.mailfrom=bounce@attacker.test; dkim=pass header.d=attacker.test",
  ]);
  assert.equal(senderIsAuthenticated(raw, SENDER).ok, false);
});

test("a look-alike domain does not match by suffix", () => {
  const raw = message(["Authentication-Results: mx.cloudflare.net; dkim=pass header.d=ample.com"]);
  assert.equal(senderIsAuthenticated(raw, SENDER).ok, false);
});

test("forged results below Cloudflare's Received line are ignored", () => {
  const raw = message(
    ["Authentication-Results: mx.cloudflare.net; spf=fail smtp.mailfrom=claudius@example.com"],
    [
      "Authentication-Results: mx.cloudflare.net; spf=pass smtp.mailfrom=claudius@example.com",
      "ARC-Authentication-Results: i=2; mx.cloudflare.net; dkim=pass header.d=example.com",
    ],
  );
  assert.equal(senderIsAuthenticated(raw, SENDER).ok, false);
});

test("forged results are ignored even when Cloudflare added none of that kind", () => {
  const raw = message([], ["Authentication-Results: mx.cloudflare.net; spf=pass smtp.mailfrom=claudius@example.com"]);
  assert.deepEqual(senderIsAuthenticated(raw, SENDER), { ok: false, reason: "no trusted authentication results" });
});

test("results from an untrusted authserv-id are ignored", () => {
  const raw = message(["Authentication-Results: mx.attacker.test; spf=pass smtp.mailfrom=claudius@example.com"]);
  assert.equal(senderIsAuthenticated(raw, SENDER).ok, false);
  assert.equal(senderIsAuthenticated(raw, SENDER, ["mx.attacker.test"]).ok, true);
});

test("a message without any Received header fails closed", () => {
  const raw = "Authentication-Results: mx.cloudflare.net; spf=pass smtp.mailfrom=claudius@example.com\r\nSubject: x" + BODY;
  assert.deepEqual(senderIsAuthenticated(raw, SENDER), { ok: false, reason: "no Received header" });
});

test("an empty envelope sender (bounce) is refused", () => {
  assert.equal(senderIsAuthenticated(message([]), "").ok, false);
});

test("a header-like line in the body is not a header", () => {
  const raw = message([]) + "Authentication-Results: mx.cloudflare.net; spf=pass smtp.mailfrom=claudius@example.com\r\n";
  assert.equal(senderIsAuthenticated(raw, SENDER).ok, false);
});

test("comments and quoted values are handled", () => {
  const parsed = parseAuthResults('mx.cloudflare.net (cf); dkim=pass (2048-bit key; "x") header.d="example.com"', false);
  assert.equal(parsed.authservId, "mx.cloudflare.net");
  assert.deepEqual(parsed.results, [{ method: "dkim", result: "pass", props: { "header.d": "example.com" } }]);
});
