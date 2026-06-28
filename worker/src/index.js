/**
 * Cloudflare Worker — V2Ray config backend + Telegram bot webhook.
 *
 * Plain JavaScript, no npm packages, Web APIs only (fetch/Request/Response).
 * Storage: D1 binding named `DB` (table `configs`).
 *
 * Env vars: BOT_TOKEN, API_SECRET, ADMIN_ID, DB (D1 binding)
 */

const CORS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
  "Access-Control-Allow-Headers": "Content-Type, X-API-Secret",
};

// ---------- helpers ----------

function json(body, status = 200, extra = {}) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json", ...CORS, ...extra },
  });
}

function txt(body, status = 200) {
  return new Response(body, {
    status,
    headers: { "Content-Type": "text/plain; charset=utf-8", ...CORS },
  });
}

async function tg(token, method, payload) {
  const res = await fetch(`https://api.telegram.org/bot${token}/${method}`, {
    method: "POST",
    body: payload,
  });
  return res.json();
}

async function sendText(token, chatId, message) {
  const form = new FormData();
  form.append("chat_id", String(chatId));
  form.append("text", message);
  form.append("disable_web_page_preview", "true");
  return tg(token, "sendMessage", form);
}

// ---------- REST endpoints ----------

async function getConfigsTxt(db) {
  const { results } = await db.prepare(
    "SELECT raw FROM configs ORDER BY last_tested DESC"
  ).all();
  const body = (results || []).map((r) => r.raw).join("\n");
  return txt(body || "");
}

async function getConfigsJson(db, url) {
  const country = url.searchParams.get("country");
  let rows;
  if (country) {
    // Always compare uppercase to match how collector stores it
    rows = await db
      .prepare("SELECT * FROM configs WHERE UPPER(country) = ? ORDER BY last_tested DESC")
      .bind(country.toUpperCase())
      .all();
  } else {
    rows = await db.prepare("SELECT * FROM configs ORDER BY last_tested DESC").all();
  }
  const configs = rows.results || [];
  return json({ count: configs.length, configs });
}

async function postUpdate(db, env, request) {
  if (request.headers.get("X-API-Secret") !== env.API_SECRET) {
    return json({ error: "forbidden" }, 403);
  }

  let body;
  try {
    body = await request.json();
  } catch {
    return json({ error: "invalid json" }, 400);
  }

  const configs = Array.isArray(body?.configs) ? body.configs : [];
  if (configs.length === 0) {
    return json({ inserted: 0 });
  }

  const now = Math.floor(Date.now() / 1000);

  // INSERT ... ON CONFLICT: update everything EXCEPT created_at (preserve first-seen time)
  const stmt = db.prepare(
    `INSERT INTO configs (raw, protocol, host, port, country, last_tested, created_at)
     VALUES (?, ?, ?, ?, ?, ?, ?)
     ON CONFLICT(raw) DO UPDATE SET
       protocol    = excluded.protocol,
       host        = excluded.host,
       port        = excluded.port,
       country     = excluded.country,
       last_tested = excluded.last_tested`
  );

  const batch = configs
    .filter((c) => c && typeof c.raw === "string" && c.raw.trim())
    .map((c) =>
      stmt.bind(
        c.raw.trim(),
        c.protocol || null,
        c.host || null,
        Number.isFinite(Number(c.port)) ? Number(c.port) : null,
        (c.country || "unknown").toUpperCase(),
        now,
        now  // created_at: only inserted once, never overwritten by ON CONFLICT
      )
    );

  if (batch.length === 0) return json({ inserted: 0 });

  await db.batch(batch);
  return json({ inserted: batch.length });
}

// ---------- Telegram webhook ----------

async function postWebhook(env, request) {
  let update;
  try {
    update = await request.json();
  } catch {
    return json({ ok: false }, 400);
  }

  const msg = update.message;
  if (!msg || !msg.text) {
    return json({ ok: true });
  }

  const chatId = msg.chat?.id;
  const rawText = msg.text.trim();
  // Strip bot username suffix: /start@MyBot → /start
  const cleaned = rawText.replace(/^(\/\w+)@\w+/, "$1");
  const [commandRaw, ...rest] = cleaned.split(/\s+/);
  const command = commandRaw.replace(/^\/+/, "").toLowerCase();
  const args = rest.join(" ").trim();

  const db = env.DB;
  const token = env.BOT_TOKEN;

  if (command === "start") {
    await sendText(
      token, chatId,
      "👋 Welcome to the V2Ray Configs bot.\n\n" +
      "I collect and test free VPN configs every 6 hours and serve the live ones.\n\n" +
      "Commands:\n" +
      "  /configs — download all current configs as a .txt file\n" +
      "  /country XX — list configs for a country (e.g. /country DE)\n" +
      "  /stats — see config counts per country\n" +
      "  /update — (admin only) manual update reminder"
    );
    return json({ ok: true });
  }

  if (command === "configs") {
    const { results } = await db
      .prepare("SELECT raw FROM configs ORDER BY last_tested DESC")
      .all();
    const lines = (results || []).map((r) => r.raw);
    if (lines.length === 0) {
      await sendText(token, chatId, "No configs available yet. Try again later.");
      return json({ ok: true });
    }
    const file = lines.join("\n");
    const form = new FormData();
    form.append("chat_id", String(chatId));
    form.append("caption", `📦 ${lines.length} verified config(s)`);
    form.append(
      "document",
      new Blob([file], { type: "text/plain" }),
      "configs.txt"
    );
    await tg(token, "sendDocument", form);
    return json({ ok: true });
  }

  if (command === "country") {
    const code = args.toUpperCase();
    if (!/^[A-Z]{2}$/.test(code)) {
      await sendText(
        token, chatId,
        "Usage: /country XX  (2-letter code, e.g. /country DE)"
      );
      return json({ ok: true });
    }
    const { results } = await db
      .prepare("SELECT raw FROM configs WHERE UPPER(country) = ? ORDER BY last_tested DESC LIMIT 11")
      .bind(code)
      .all();
    const rows = results || [];
    if (rows.length === 0) {
      await sendText(token, chatId, `No configs found for country ${code}.`);
      return json({ ok: true });
    }
    const shown = rows.slice(0, 10).map((r) => r.raw).join("\n");
    const extra = rows.length > 10 ? `\n\n...and ${rows.length - 10} more. Use /configs to download all.` : "";
    await sendText(token, chatId, `🌍 Configs for ${code}:\n\n${shown}${extra}`);
    return json({ ok: true });
  }

  if (command === "stats") {
    const { results } = await db
      .prepare(
        "SELECT UPPER(country) as country, COUNT(*) as cnt FROM configs GROUP BY UPPER(country) ORDER BY cnt DESC"
      )
      .all();
    const rows = results || [];
    if (rows.length === 0) {
      await sendText(token, chatId, "No configs in the database yet.");
      return json({ ok: true });
    }
    const total = rows.reduce((s, r) => s + r.cnt, 0);
    const lines = rows.map((r) => `• ${r.country}: ${r.cnt}`).join("\n");
    await sendText(token, chatId, `📊 Stats (total: ${total})\n\n${lines}`);
    return json({ ok: true });
  }

  if (command === "update") {
    const isAdmin = String(msg.from?.id) === String(env.ADMIN_ID);
    await sendText(
      token, chatId,
      isAdmin
        ? "✅ To trigger a manual update, go to your GitHub repo → Actions → Collect Configs → Run workflow."
        : "🚫 Unauthorized."
    );
    return json({ ok: true });
  }

  await sendText(token, chatId, "Unknown command. Type /start for help.");
  return json({ ok: true });
}

// ---------- router ----------

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    const path = url.pathname;
    const method = request.method;

    if (method === "OPTIONS") {
      return new Response(null, { status: 204, headers: CORS });
    }

    try {
      if (path === "/configs.txt" && method === "GET") {
        return await getConfigsTxt(env.DB);
      }
      if (path === "/configs" && method === "GET") {
        return await getConfigsJson(env.DB, url);
      }
      if (path === "/update" && method === "POST") {
        return await postUpdate(env.DB, env, request);
      }
      if (path === "/webhook" && method === "POST") {
        await postWebhook(env, request);
        return new Response("OK", { status: 200, headers: CORS });
      }
      return json({ error: "not found" }, 404);
    } catch (err) {
      return json({ error: "internal", message: String(err) }, 500);
    }
  },
};
