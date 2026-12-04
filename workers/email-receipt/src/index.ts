/**
 * Cloudflare Email Worker — receives forwarded receipts and sends them to the Tallied API.
 *
 * Setup:
 * 1. Deploy: `wrangler deploy`
 * 2. Set secret: `wrangler secret put EMAIL_WEBHOOK_SECRET`
 * 3. In Cloudflare dashboard → Email Routing → Email Workers, route receipts@yourdomain to this worker
 */

import { DEFAULT_AUTHSERV_IDS, senderIsAuthenticated } from "./auth";

export interface Env {
  TALLIED_API_URL: string;
  EMAIL_WEBHOOK_SECRET: string;
  // Optional, comma-separated: the authserv-ids whose Authentication-Results are trusted
  // (default mx.cloudflare.net, Email Routing's receiving server).
  TRUSTED_AUTHSERV_IDS?: string;
}

export default {
  async email(message: ForwardableEmailMessage, env: Env): Promise<void> {
    const to = message.to;
    const fromEmail = message.from;
    const subject = message.headers.get("subject") || "(no subject)";

    // Read the raw email body
    const rawBody = await new Response(message.raw).text();

    // The envelope sender is only a claim: import nothing unless Cloudflare saw SPF or DKIM
    // pass for that address (auth.ts). Rejected at SMTP time, so no bounce is generated here.
    const trusted = env.TRUSTED_AUTHSERV_IDS ? env.TRUSTED_AUTHSERV_IDS.split(",") : DEFAULT_AUTHSERV_IDS;
    const verdict = senderIsAuthenticated(rawBody, fromEmail, trusted);
    if (!verdict.ok) {
      console.warn(`Receipt refused: ${verdict.reason}`);
      message.setReject("Sender could not be authenticated (SPF or DKIM must pass for the sending address)");
      return;
    }

    // Attribute the receipt to the SMTP envelope sender only. Headers and the
    // body of a forwarded message are under the sender's control and can be forged.
    const forwardedBy = fromEmail;

    // Extract text content from the raw email
    const textContent = extractTextFromRaw(rawBody);

    const payload = {
      from_email: fromEmail,
      forwarded_by: forwardedBy,
      to: to,
      subject: subject,
      text: textContent,
      html: null,
    };

    const response = await fetch(`${env.TALLIED_API_URL}/api/v1/email-import/inbound`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Email-Webhook-Secret": env.EMAIL_WEBHOOK_SECRET,
      },
      body: JSON.stringify(payload),
    });

    if (!response.ok) {
      const body = await response.text();
      console.error(`Tallied API error ${response.status}: ${body}`);
    }
  },
};


function extractTextFromRaw(raw: string): string {
  // For multipart emails, try to find the text/plain part
  const boundaryMatch = raw.match(/boundary="?([^"\s;]+)"?/);
  if (boundaryMatch) {
    const boundary = boundaryMatch[1];
    const parts = raw.split(`--${boundary}`);
    for (const part of parts) {
      if (part.includes("Content-Type: text/plain")) {
        // Extract content after the double newline (header/body separator)
        const bodyStart = part.indexOf("\r\n\r\n") || part.indexOf("\n\n");
        if (bodyStart > -1) {
          return part.slice(bodyStart + 4).trim();
        }
      }
    }
  }

  // Fallback: strip headers and return everything after first blank line
  const bodyStart = raw.indexOf("\r\n\r\n") || raw.indexOf("\n\n");
  if (bodyStart > -1) {
    return raw.slice(bodyStart + 4).trim();
  }
  return raw;
}
