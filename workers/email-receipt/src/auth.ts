/**
 * Sender authentication for forwarded receipts (#194).
 *
 * Tallied attributes a receipt to the SMTP envelope sender (the address the user registered on
 * Settings → Email Receipts). The envelope sender is just a claim: Cloudflare Email Routing only
 * rejects mail that fails the claimed domain's DMARC policy, and many mailbox domains publish
 * p=none, so a forged sender would otherwise be imported into that user's household.
 *
 * Before importing, the worker therefore requires SPF or DKIM to have passed *for the envelope
 * sender itself*, as recorded by Cloudflare's own receiving server in an Authentication-Results or
 * ARC-Authentication-Results header:
 *   - spf=pass with smtp.mailfrom equal to the envelope sender (or its domain), or
 *   - dkim=pass with header.d equal to the envelope sender's domain (or a parent of it), and the
 *     message's single From: address equal to the envelope sender.
 *
 * Only headers Cloudflare added count. A receiving server prepends its headers, so they sit above
 * its own Received: line; everything below that line came from the sender and may be forged
 * (including fake Authentication-Results naming mx.cloudflare.net). So only results headers above
 * the first Received: header, whose authserv-id is trusted, are read. No Received: header, or no
 * trusted result, means not authenticated: the check fails closed.
 */

export const DEFAULT_AUTHSERV_IDS = ["mx.cloudflare.net"];

export interface AuthVerdict {
  ok: boolean;
  method?: "spf" | "dkim";
  reason: string;
}

interface ResInfo {
  method: string;
  result: string;
  props: Record<string, string>;
}

/** Header fields in order, unfolded, names lowercased. Stops at the blank line ending the header. */
export function parseHeaders(raw: string): Array<[string, string]> {
  const end = raw.search(/\r?\n\r?\n/);
  const block = end === -1 ? raw : raw.slice(0, end);
  const fields: Array<[string, string]> = [];
  for (const line of block.split(/\r?\n/)) {
    if (/^[ \t]/.test(line) && fields.length > 0) {
      fields[fields.length - 1][1] += " " + line.trim();
      continue;
    }
    const colon = line.indexOf(":");
    if (colon <= 0) continue;
    fields.push([line.slice(0, colon).trim().toLowerCase(), line.slice(colon + 1).trim()]);
  }
  return fields;
}

function stripComments(value: string): string {
  // RFC 8601 comments are parenthesised (and may nest); they carry no results.
  let out = "";
  let depth = 0;
  for (const ch of value) {
    if (ch === "(") depth++;
    else if (ch === ")" && depth > 0) depth--;
    else if (depth === 0) out += ch;
  }
  return out;
}

/** The authserv-id and results of one (ARC-)Authentication-Results value. */
export function parseAuthResults(value: string, arc: boolean): { authservId: string; results: ResInfo[] } {
  const parts = stripComments(value).split(";").map((p) => p.trim()).filter(Boolean);
  if (arc && parts.length > 0 && /^i=\d+$/i.test(parts[0])) parts.shift();
  const authservId = (parts.shift() || "").split(/\s+/)[0].toLowerCase();
  const results: ResInfo[] = [];
  for (const part of parts) {
    const tokens = part.split(/\s+/);
    const head = tokens.shift() || "";
    const eq = head.indexOf("=");
    if (eq <= 0) continue;
    const props: Record<string, string> = {};
    for (const token of tokens) {
      const i = token.indexOf("=");
      if (i > 0) props[token.slice(0, i).toLowerCase()] = token.slice(i + 1).replace(/^"|"$/g, "").toLowerCase();
    }
    results.push({ method: head.slice(0, eq).toLowerCase(), result: head.slice(eq + 1).toLowerCase(), props });
  }
  return { authservId, results };
}

function domainOf(address: string): string {
  return address.slice(address.lastIndexOf("@") + 1);
}

/**
 * The single address of the message's From: header, lowercased, or "" when there is not exactly one
 * From: header holding exactly one plain address (several headers, an address list, a group or
 * anything unparseable all give "", so the DKIM path fails closed).
 */
export function headerFromAddress(fields: Array<[string, string]>): string {
  const froms = fields.filter(([name]) => name === "from");
  if (froms.length !== 1) return "";
  // Display names may hold anything, quoted or in comments; only what is left can be the address.
  const value = stripComments(froms[0][1].replace(/"(?:[^"\\]|\\.)*"/g, "")).trim();
  const angled = value.match(/<[^<>]*>/g);
  if (angled && angled.length !== 1) return "";
  const address = (angled ? angled[0].slice(1, -1) : value).trim().toLowerCase();
  return /^[^\s<>,;:@"()]+@[^\s<>,;:@"()]+$/.test(address) ? address : "";
}

function matches(result: ResInfo, sender: string, headerFrom: string): "spf" | "dkim" | null {
  if (result.result !== "pass") return null;
  const domain = domainOf(sender);
  if (result.method === "spf") {
    const mailfrom = result.props["smtp.mailfrom"] || "";
    if (mailfrom === sender || mailfrom === domain) return "spf";
  }
  // A DKIM signature speaks for the signing domain's own account that wrote the message (its From:),
  // not for whatever envelope sender the message is later delivered with. So it only counts when the
  // From: address is the envelope sender itself.
  if (result.method === "dkim" && headerFrom === sender) {
    const d = result.props["header.d"] || "";
    if (d && (domain === d || domain.endsWith("." + d))) return "dkim";
  }
  return null;
}

/** Whether Cloudflare recorded an SPF or DKIM pass for `envelopeFrom` in the raw message. */
export function senderIsAuthenticated(
  raw: string,
  envelopeFrom: string,
  trustedAuthservIds: string[] = DEFAULT_AUTHSERV_IDS,
): AuthVerdict {
  const sender = envelopeFrom.trim().toLowerCase();
  if (!sender.includes("@")) return { ok: false, reason: "no envelope sender" };
  const trusted = trustedAuthservIds.map((id) => id.trim().toLowerCase()).filter(Boolean);
  const fields = parseHeaders(raw);
  const boundary = fields.findIndex(([name]) => name === "received");
  if (boundary === -1) return { ok: false, reason: "no Received header" };

  const headerFrom = headerFromAddress(fields);
  let sawTrusted = false;
  for (const [name, value] of fields.slice(0, boundary)) {
    const arc = name === "arc-authentication-results";
    if (!arc && name !== "authentication-results") continue;
    const { authservId, results } = parseAuthResults(value, arc);
    if (!trusted.includes(authservId)) continue;
    sawTrusted = true;
    for (const result of results) {
      const method = matches(result, sender, headerFrom);
      if (method) return { ok: true, method, reason: `${method}=pass for the sender` };
    }
  }
  return { ok: false, reason: sawTrusted ? "no SPF or DKIM pass for the sender" : "no trusted authentication results" };
}
