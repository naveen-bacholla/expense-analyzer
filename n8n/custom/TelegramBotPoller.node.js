"use strict";

function sanitizeToken(msg) {
  return String(msg || "").replace(/bot[0-9]+:[A-Za-z0-9_-]+/g, "bot[REDACTED]");
}

class TelegramBotPoller {
  constructor() {
    this.description = {
      displayName: "Telegram Bot Poller",
      name: "telegramBotPoller",
      group: ["transform"],
      version: 1,
      description: "Calls Telegram Bot API getUpdates, getWebhookInfo, and deleteWebhook using the configured n8n Telegram API credential without exposing the bot token.",
      defaults: {
        name: "Telegram Bot Poller",
      },
      inputs: ["main"],
      outputs: ["main"],
      credentials: [
        {
          name: "telegramApi",
          required: true,
        },
      ],
      properties: [
        {
          displayName: "Operation",
          name: "operation",
          type: "options",
          noDataExpression: true,
          options: [
            { name: "Get Updates", value: "getUpdates" },
            { name: "Get Webhook Info", value: "getWebhookInfo" },
            { name: "Delete Webhook", value: "deleteWebhook" },
          ],
          default: "getUpdates",
        },
        {
          displayName: "Offset",
          name: "offset",
          type: "number",
          default: 0,
          description: "Telegram update_id offset (0 omits offset parameter)",
          displayOptions: { show: { operation: ["getUpdates"] } },
        },
        {
          displayName: "Timeout (Seconds)",
          name: "timeout",
          type: "number",
          default: 12,
          description: "Telegram long-polling timeout in seconds (0-50)",
          displayOptions: { show: { operation: ["getUpdates"] } },
        },
        {
          displayName: "Limit",
          name: "limit",
          type: "number",
          default: 20,
          description: "Maximum number of updates to retrieve (1-100)",
          displayOptions: { show: { operation: ["getUpdates"] } },
        },
        {
          displayName: "Allowed Updates",
          name: "allowedUpdates",
          type: "string",
          default: "message",
          description: "Comma-separated list of Telegram update types",
          displayOptions: { show: { operation: ["getUpdates"] } },
        },
        {
          displayName: "Drop Pending Updates",
          name: "dropPendingUpdates",
          type: "boolean",
          default: false,
          description: "Whether to drop pending updates when deleting the webhook (keep false to preserve messages)",
          displayOptions: { show: { operation: ["deleteWebhook"] } },
        },
      ],
    };
  }

  async execute() {
    const items = this.getInputData();
    const returnData = [];
    const creds = await this.getCredentials("telegramApi");
    if (!creds || !creds.accessToken) {
      throw new Error("Telegram API credential is missing or has no access token.");
    }
    const baseUrl = String(creds.baseUrl || "https://api.telegram.org").replace(/\/+$/, "");
    const token = String(creds.accessToken).trim();

    for (let i = 0; i < items.length; i++) {
      const operation = this.getNodeParameter("operation", i);
      let endpoint = "";
      let method = "POST";
      let body = null;
      let fetchTimeoutMs = 20000;

      if (operation === "getUpdates") {
        endpoint = "getUpdates";
        const offset = Number(this.getNodeParameter("offset", i, 0) || 0);
        const timeout = Math.max(0, Math.min(50, Number(this.getNodeParameter("timeout", i, 12) || 0)));
        const limit = Math.max(1, Math.min(100, Number(this.getNodeParameter("limit", i, 20) || 20)));
        const allowedRaw = String(this.getNodeParameter("allowedUpdates", i, "message") || "message");
        const allowed = allowedRaw.split(",").map((s) => s.trim()).filter(Boolean);
        body = { timeout, limit };
        if (offset > 0) body.offset = offset;
        if (allowed.length > 0) body.allowed_updates = allowed;
        fetchTimeoutMs = (timeout + 12) * 1000;
      } else if (operation === "getWebhookInfo") {
        endpoint = "getWebhookInfo";
        method = "GET";
        fetchTimeoutMs = 15000;
      } else if (operation === "deleteWebhook") {
        endpoint = "deleteWebhook";
        const dropPending = Boolean(this.getNodeParameter("dropPendingUpdates", i, false));
        body = { drop_pending_updates: dropPending };
        fetchTimeoutMs = 15000;
      } else {
        throw new Error("Unsupported TelegramBotPoller operation: " + operation);
      }

      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), fetchTimeoutMs);
      try {
        const resp = await fetch(`${baseUrl}/bot${token}/${endpoint}`, {
          method,
          headers: body ? { "Content-Type": "application/json" } : undefined,
          body: body ? JSON.stringify(body) : undefined,
          signal: controller.signal,
        });
        const text = await resp.text();
        let parsed;
        try {
          parsed = JSON.parse(text);
        } catch (e) {
          throw new Error(`Telegram API returned non-JSON HTTP ${resp.status}`);
        }
        if (!resp.ok || !parsed.ok) {
          const desc = sanitizeToken(parsed.description || `HTTP ${resp.status}`);
          const code = parsed.error_code || resp.status;
          throw new Error(`Telegram ${endpoint} failed (${code}): ${desc}`);
        }

        if (operation === "getUpdates") {
          const updates = Array.isArray(parsed.result) ? parsed.result : [];
          returnData.push({
            json: {
              ok: true,
              operation,
              update_count: updates.length,
              updates,
              polled_at: new Date().toISOString(),
            },
            pairedItem: { item: i },
          });
        } else if (operation === "getWebhookInfo") {
          const r = parsed.result || {};
          returnData.push({
            json: {
              ok: true,
              operation,
              url: r.url || "",
              has_custom_certificate: Boolean(r.has_custom_certificate),
              pending_update_count: Number(r.pending_update_count || 0),
              last_error_date: r.last_error_date || null,
              last_error_message: sanitizeToken(r.last_error_message || ""),
              max_connections: r.max_connections || null,
              checked_at: new Date().toISOString(),
            },
            pairedItem: { item: i },
          });
        } else {
          returnData.push({
            json: {
              ok: true,
              operation,
              result: parsed.result,
              description: sanitizeToken(parsed.description || ""),
              drop_pending_updates: Boolean(body && body.drop_pending_updates),
              executed_at: new Date().toISOString(),
            },
            pairedItem: { item: i },
          });
        }
      } catch (err) {
        const cleanMsg = sanitizeToken(err && err.message ? err.message : String(err));
        if (this.continueOnFail()) {
          returnData.push({
            json: { ok: false, operation, error: cleanMsg, failed_at: new Date().toISOString() },
            pairedItem: { item: i },
          });
        } else {
          throw new Error(cleanMsg);
        }
      } finally {
        clearTimeout(timer);
      }
    }
    return [returnData];
  }
}

module.exports = { TelegramBotPoller };
