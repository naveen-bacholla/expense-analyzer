# Expense Analyzer

An end-to-end personal finance automation. It pulls bank transactions, categorises them, tracks weekly and monthly budgets, and serves an interactive dashboard inside Telegram.

Built as a personal project and run with Docker on an Oracle Cloud VM.

## What it does

- **Automatic bank sync.** WF-10 calls the Enable Banking open-banking API (Deutsche Bank) on a schedule at **06:00, 11:00, 16:00 and 21:00** and normalises new transactions. Bank statements can also be imported by sending a Deutsche Bank CSV export to the Telegram bot.
- **Categorisation with a learning rule engine.** Transactions are matched against category rules, checked for duplicates and own-account transfers, and flagged for review when unclear. When you confirm or correct a category in Telegram, `/confirmrule` stores the decision as a learned rule so similar transactions are categorised the same way next time.
- **Budget tracking and alerts.** Weekly and monthly budgets (defaults €30 per week and €130 per month, focused on food spending) are tracked, with warning and critical thresholds and alerts sent to Telegram.
- **Telegram dashboard.** A chart image plus inline buttons let you drill down from a period total to categories and then to individual transactions, switch between today, this week, this month, last month or a custom date range, and step through a review queue.
- **Reports and extras.** Excel export, recurring-payment detection, spending splits with friends, manual expense entry and proactive digests.
- **Error handling.** A shared error workflow sends a Telegram alert when a workflow fails.

Only the configured Telegram chat is authorised to use the bot.

## Architecture

```mermaid
flowchart LR
    EB[Enable Banking API<br/>Deutsche Bank] -->|transactions| WF10[WF-10 Enable Banking Sync<br/>06:00 / 11:00 / 16:00 / 21:00]
    CSV[Deutsche Bank CSV<br/>sent in Telegram] --> WF02[WF-02 CSV Importer]
    TG[Telegram user] <-->|messages and button taps| WF03P[WF-03P Polling Hub<br/>every 2 s]
    WF03P --> WF03H[WF-03H Update Processor]
    WF03H --> WF02
    WF10 --> WF04[WF-04 Investigation Engine<br/>normalise, dedupe, categorise]
    WF02 --> WF04
    WF03H --> WF04
    WF04 <--> DT[(n8n Data Tables<br/>transactions, rules, settings)]
    WF04 -->|classify| API[FastAPI service<br/>learning engine, charts, budgets]
    WF03H -->|dashboard, review, splits, confirmrule| API
    API --> SQL[(SQLite<br/>app_state)]
    WF03H --> WF05B[WF-05B Budget Monitor]
    WF03H --> WF05[WF-05 Excel Reporting]
    WF03H -->|chart and drill-down| TG
    WF09[WF-09 Digest and Alerts] --> TG
    WF06[WF-06 Error Handling] --> TG
```

n8n and the FastAPI service run as two containers on a private Docker network. The FastAPI endpoints require an `X-API-Key` header. Telegram updates are fetched by polling, so the VM does not need a public webhook.

## Workflows

| File | Workflow | Purpose |
|---|---|---|
| `workflows/WF-10_Enable_Banking_Sync.json` | WF-10 Enable Banking Sync | Scheduled bank sync (06:00, 11:00, 16:00, 21:00); fetches and normalises transactions, then hands them to WF-04. |
| `workflows/WF-02_Deutsche_Bank_CSV_Importer.json` | WF-02 Deutsche Bank CSV Importer | Parses an 18-column Deutsche Bank CSV export and passes the rows to WF-04. |
| `workflows/WF-04_Transaction_Investigation_Engine.json` | WF-04 Transaction Investigation Engine | Normalises, deduplicates, detects own transfers (keyed HMAC of IBANs), applies category rules, calls the FastAPI classifier and queues unclear items for review. |
| `workflows/WF-03P_Telegram_Polling_Hub.json` | WF-03P Telegram Polling Hub | Polls Telegram `getUpdates` every 2 seconds and forwards each update to WF-03H. |
| `workflows/WF-03H_Telegram_Update_Processor.json` | WF-03H Telegram Update Processor | Main bot logic: commands, category confirmations and `/confirmrule`, budgets, dashboard chart and drill-down buttons, review queue, splits, bank connect/sync, CSV upload. |
| `workflows/WF-05B_Weekly_Budget_Monitor.json` | WF-05B Weekly Budget Monitor | Calculates budget usage against the weekly and monthly limits and prepares alerts. |
| `workflows/WF-05_Excel_Reporting.json` | WF-05 Excel Reporting | Builds a multi-sheet Excel workbook and sends it via Telegram. |
| `workflows/WF-09_Proactive_Telegram_Digest_and_Alerts.json` | WF-09 Proactive Digest & Alerts | Checks every 15 minutes for due notifications and digests and delivers them to Telegram. |
| `workflows/WF-06_Error_Handling_and_Recovery.json` | WF-06 Error Handling and Recovery | Error workflow for the others; logs the failure and sends a Telegram alert. |
| `workflows/inactive/WF-01_Gmail_Transaction_Ingestion.json` | WF-01 Gmail Ingestion (inactive) | Earlier ingestion path that read bank notification emails; replaced by Enable Banking. |
| `workflows/inactive/WF-03_Telegram_Hub_webhook_legacy.json` | WF-03 Telegram Hub (inactive) | Earlier webhook-based Telegram entry point; replaced by polling (WF-03P). |
| `workflows/inactive/WF-07_Gemini_AI_Classifier.json` | WF-07 Gemini Classifier (inactive) | Optional AI second opinion on categories. |
| `workflows/inactive/WF-08_AI_Merchant_Research.json` | WF-08 AI Merchant Research (inactive) | Placeholder for provider-independent merchant research. |

`n8n/custom/` contains two custom n8n nodes used by the workflows: `TelegramBotPoller` (calls `getUpdates` with the stored Telegram credential) and `TelegramDynamicKeyboard` (sends messages or photos with inline keyboards built at runtime).

## Tech stack

- **n8n** (workflow automation, Data Tables for transactions, rules and settings)
- **Python** and **FastAPI** (classification, learning rules, budgets, dashboard chart rendering with Matplotlib, review queue, splits)
- **SQLite** (application state for the FastAPI service; n8n stores its own data in SQLite)
- **Docker** and Docker Compose
- **Oracle Cloud** VM (Always Free tier Arm instance)
- **Enable Banking API** (open banking / PSD2 access to Deutsche Bank)
- **Telegram Bot API** (chat interface, inline keyboards, charts)
- REST APIs between n8n and the FastAPI service

## Repository layout

```text
workflows/            n8n workflow exports (inactive/ = disabled legacy or optional workflows)
n8n/custom/           custom n8n nodes
n8n/datatables/       Data Table schema, example settings and seed category rules
app/                  FastAPI service
schemas/              JSON schemas for the analysis API
pilot/, automation/   review/pilot manager and automation policy used by the API
tests/                pytest suite with synthetic fixtures
Dockerfile            image for the FastAPI service
docker-compose.yml    n8n + FastAPI
.env.example          required environment variables
```

## Setup

### 1. VM and Docker

1. Create an Oracle Cloud VM (Ubuntu or Oracle Linux) and install Docker with the Compose plugin.
2. Clone this repository on the VM.

### 2. Environment variables

```bash
cp .env.example .env
# set ENGINE_API_KEY to a long random string: openssl rand -hex 32
# set ENABLE_BANKING_APP_ID to your Enable Banking application id
mkdir -p secrets/enablebanking data/app_state
cp /path/to/your/enablebanking-private-key.pem secrets/enablebanking/enablebanking.pem
chmod 600 secrets/enablebanking/enablebanking.pem
```

### 3. Start the containers

```bash
docker compose up -d --build
docker compose ps
```

Open the n8n editor through an SSH tunnel (`ssh -L 5678:127.0.0.1:5678 <user>@<vm>`) at http://localhost:5678.

### 4. Enable Banking

1. Register an application at Enable Banking and download its RSA private key (saved in step 2).
2. Put your application id in `.env` as `ENABLE_BANKING_APP_ID`, and replace `YOUR_ENABLE_BANKING_APP_ID` in `workflows/WF-10_Enable_Banking_Sync.json` and `workflows/WF-03H_Telegram_Update_Processor.json` (the private key path is `/run/secrets/enablebanking/enablebanking.pem`).
3. In Telegram, use the bank connect command to get the authorisation link, log in at the bank, and paste the redirect URL back to the bot so the session is stored.

### 5. Telegram bot

1. Create a bot with [@BotFather](https://t.me/BotFather) and copy the token.
2. In n8n, create a **Telegram API** credential with that token.
3. Find your chat id and put it in the `settings` Data Table as `authorized_telegram_chat_id`.

### 6. Import the workflows into n8n

1. Create the n8n **Data Tables** listed in `n8n/datatables/schema.json` (column names and types). Add the rows from `n8n/datatables/settings.example.json` to `settings` and `n8n/datatables/category_rules.seed.json` to `category_rules`.
2. Create the other credentials: **Header Auth** (name `X-API-Key`, value = `ENGINE_API_KEY`) and **Crypto** (HMAC secret for IBAN hashing).
3. Import the workflows, keeping their ids so the "Execute Workflow" references still match, for example:
   ```bash
   docker compose exec n8n n8n import:workflow --separate --input=/workflows
   ```
4. In each workflow, reselect the credentials (placeholders `YOUR_TELEGRAM_CREDENTIAL`, `YOUR_ENGINE_API_KEY_CREDENTIAL`, `YOUR_IBAN_HMAC_CREDENTIAL`) and point each Data Table node at your tables (placeholders such as `YOUR_TRANSACTIONS_TABLE_ID`).
5. Set WF-06 as the error workflow if it is not already linked, then publish/activate WF-10, WF-02, WF-04, WF-03P, WF-03H, WF-05, WF-05B, WF-09 and WF-06.

### 7. Tests

```bash
pip install -r requirements.txt
pytest -q
```

## Privacy

This repository contains **no personal financial data**: no transactions, account numbers, IBANs, chat ids, bot tokens, API keys or private keys. Credential references, Data Table ids and the Enable Banking application id in the workflow exports were replaced with placeholders such as `YOUR_TELEGRAM_CHAT_ID`. Databases, exports, logs and backups are excluded through `.gitignore`. The test fixtures use synthetic data.
