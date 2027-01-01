"use strict";

function sanitize(message, token) {
  let s = String(message || "Telegram request failed");
  if (token) s = s.split(token).join("[REDACTED]");
  return s.replace(/bot[0-9]+:[A-Za-z0-9_-]+/g, "bot[REDACTED]");
}

function convertKeyboard(keyboard) {
  if (typeof keyboard === "string") {
    try { keyboard = JSON.parse(keyboard); }
    catch (e) { throw new Error("Invalid inline keyboard JSON"); }
  }
  if (!keyboard) return { inline_keyboard: [] };
  const rows = keyboard.rows;
  if (!Array.isArray(rows)) throw new Error("Invalid inline keyboard: rows are missing");
  const inline = [];
  for (const entry of rows) {
    const row = [];
    for (const button of entry?.row?.buttons || []) {
      const extra = button.additionalFields || {};
      const out = { text: String(button.text || ""), ...extra };
      if (!out.text) throw new Error("Inline button text is empty");
      if (out.callback_data !== undefined) {
        const size = Buffer.byteLength(String(out.callback_data), "utf8");
        if (size < 1 || size > 64) throw new Error("Inline button callback data must be 1-64 bytes");
      }
      row.push(out);
    }
    if (row.length) inline.push(row);
  }
  return { inline_keyboard: inline };
}

class TelegramDynamicKeyboard {
  constructor() {
    this.description = {
      displayName: "Telegram Dynamic Keyboard",
      name: "telegramDynamicKeyboard",
      group: ["output"],
      version: 1,
      description: "Sends Telegram messages or photos with a dynamically generated inline keyboard.",
      defaults: { name: "Telegram Dynamic Keyboard" },
      inputs: ["main"],
      outputs: ["main"],
      credentials: [{ name: "telegramApi", required: true }],
      properties: [
        {
          displayName: "Operation",
          name: "operation",
          type: "options",
          noDataExpression: true,
          options: [
            { name: "Send Message", value: "sendMessage" },
            { name: "Send Photo", value: "sendPhoto" },
          ],
          default: "sendMessage",
        },
        { displayName: "Chat ID", name: "chatId", type: "string", default: "" },
        {
          displayName: "Text", name: "text", type: "string", default: "",
          displayOptions: { show: { operation: ["sendMessage"] } },
        },
        {
          displayName: "Caption", name: "caption", type: "string", default: "",
          displayOptions: { show: { operation: ["sendPhoto"] } },
        },
        {
          displayName: "Binary Property", name: "binaryPropertyName", type: "string", default: "chart",
          displayOptions: { show: { operation: ["sendPhoto"] } },
        },
        {
          displayName: "Keyboard JSON",
          name: "keyboardJson",
          type: "string",
          default: "",
          description: "JSON object containing the keyboard rows",
        },
      ],
    };
  }

  async execute() {
    const items = this.getInputData();
    const output = [];
    const creds = await this.getCredentials("telegramApi");
    if (!creds || !creds.accessToken) throw new Error("Telegram API credential is missing");
    const token = String(creds.accessToken).trim();
    const base = String(creds.baseUrl || "https://api.telegram.org").replace(/\/+$/, "");

    for (let i = 0; i < items.length; i++) {
      try {
        const operation = this.getNodeParameter("operation", i);
        const chatId = String(this.getNodeParameter("chatId", i) || "");
        if (!chatId) throw new Error("Chat ID is missing");
        const markup = convertKeyboard(this.getNodeParameter("keyboardJson", i, ""));
        let body;
        let headers;
        if (operation === "sendPhoto") {
          const property = this.getNodeParameter("binaryPropertyName", i, "chart");
          const buffer = await this.helpers.getBinaryDataBuffer(i, property);
          const caption = String(this.getNodeParameter("caption", i, "") || "");
          if (caption.length > 1024) throw new Error("Telegram photo caption exceeds 1024 characters");
          body = new FormData();
          body.append("chat_id", chatId);
          body.append("caption", caption);
          body.append("reply_markup", JSON.stringify(markup));
          body.append("photo", new Blob([buffer], { type: "image/png" }), "dashboard.png");
        } else if (operation === "sendMessage") {
          headers = { "Content-Type": "application/json" };
          body = JSON.stringify({
            chat_id: chatId,
            text: String(this.getNodeParameter("text", i) || ""),
            parse_mode: "HTML",
            disable_web_page_preview: true,
            reply_markup: markup,
          });
        } else {
          throw new Error("Unsupported Telegram operation");
        }
        const response = await fetch(base + "/bot" + token + "/" + operation, {
          method: "POST",
          headers,
          body,
          signal: AbortSignal.timeout(30000),
        });
        const result = await response.json();
        if (!response.ok || !result.ok) {
          throw new Error("Telegram " + operation + " failed (" + response.status + "): " + (result.description || "unknown error"));
        }
        output.push({ json: result, pairedItem: { item: i } });
      } catch (error) {
        const message = sanitize(error.message, token);
        if (this.continueOnFail()) {
          output.push({ json: { error: message }, pairedItem: { item: i } });
          continue;
        }
        throw new Error(message);
      }
    }
    return [output];
  }
}

module.exports = { TelegramDynamicKeyboard };
