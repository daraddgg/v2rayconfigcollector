# V2Ray Config Collector & Distributor

A 3-part system that scrapes free VPN configs from a Telegram channel, TCP-tests
them, stores the live ones in Cloudflare D1, and serves them via an HTTP API and
a Telegram bot.

```
GitHub Actions (Python + Pyrogram)   →   Cloudflare Worker + D1   →   Telegram Bot
   scrape @TheFreeConfigs                  REST API / storage          /configs, /stats
   TCP-test (3s, 50 concurrent)            /update, /configs.txt       /country, /update
```

## Project layout

```
project/
├── worker/
│   ├── src/index.js              # Cloudflare Worker (REST + Telegram webhook)
│   └── wrangler.toml             # Worker + D1 binding config
├── collector/
│   ├── collect.py                # GitHub Actions: scrape → TCP-test → POST
│   └── generate_session.py       # Run ONCE locally to make SESSION_STRING
└── .github/workflows/collect.yml # cron every 6h + manual dispatch
```

## Config types handled

`vless://`, `vmess://` (base64 JSON), `trojan://`, `ss://` (SIP002 + legacy).

---

## Setup (do in this order)

### 1. Generate the Pyrogram StringSession (local, once)

You need `api_id` and `api_hash` from <https://my.telegram.org> → API Development Tools.

```bash
pip install pyrogram==2.0.106 tgcrypto
python collector/generate_session.py
```

Enter your `API_ID`, `API_HASH`, and phone number when prompted.
Copy the printed session string. **Do not share it — it grants full access to your Telegram account.**

### 2. Create the D1 database

```bash
wrangler d1 create v2ray-configs-db
```

Copy the `database_id` from the output and paste it into
`worker/wrangler.toml` (replace `REPLACE_WITH_YOUR_D1_ID`).

### 3. Run the migration

```bash
wrangler d1 execute v2ray-configs-db --command "CREATE TABLE IF NOT EXISTS configs (id INTEGER PRIMARY KEY AUTOINCREMENT, raw TEXT NOT NULL UNIQUE, protocol TEXT, host TEXT, port INTEGER, country TEXT, last_tested INTEGER, created_at INTEGER);"
```

### 4. Set Worker secrets

Get a bot token from [@BotFather](https://t.me/BotFather).
Get your numeric Telegram user ID from [@userinfobot](https://t.me/userinfobot).

```bash
cd worker
wrangler secret put BOT_TOKEN
wrangler secret put API_SECRET   # any long random string you choose
wrangler secret put ADMIN_ID
```

### 5. Deploy the Worker

```bash
cd worker
wrangler deploy
```

Note the deployed Worker URL (e.g. `https://v2ray-configs.<you>.workers.dev`).

### 6. Set the Telegram webhook

```bash
curl "https://api.telegram.org/bot<TOKEN>/setWebhook?url=<WORKER_URL>/webhook"
```

### 7. Add GitHub Actions secrets

**Settings → Secrets and variables → Actions → New repository secret:**

| Secret name      | Value                                      |
|------------------|--------------------------------------------|
| `API_ID`         | Telegram API ID (from my.telegram.org)     |
| `API_HASH`       | Telegram API hash                          |
| `SESSION_STRING` | The string printed in step 1               |
| `CF_WORKER_URL`  | Worker URL from step 5 (no trailing slash) |
| `API_SECRET`     | Same value you set in step 4               |

### 8. Trigger the workflow manually

Repo → **Actions → Collect Configs → Run workflow**.
Watch the logs — it shows configs found, TCP pass rate, and upload result.

---

## HTTP API

| Endpoint                    | Description                                     |
|-----------------------------|-------------------------------------------------|
| `GET /configs.txt`          | All configs, one per line (`text/plain`)        |
| `GET /configs`              | All configs as JSON `{ count, configs[] }`      |
| `GET /configs?country=DE`   | Filtered by 2-letter country code               |
| `POST /update`              | Upload new configs (requires `X-API-Secret` header) |

## Telegram bot commands

| Command       | What it does                                           |
|---------------|--------------------------------------------------------|
| `/start`      | Welcome + help                                         |
| `/configs`    | All configs as a downloadable `configs.txt`            |
| `/country XX` | Up to 10 configs for a country (+N more if there are more) |
| `/stats`      | Per-country counts, sorted descending                  |
| `/update`     | Admin only (`ADMIN_ID`); others get "Unauthorized"     |
