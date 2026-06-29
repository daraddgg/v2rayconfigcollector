"""
collect.py — Runs inside GitHub Actions under Python 3.11.

Flow:
    1. Connect to Telegram as a user (StringSession, no interactive login).
    2. Read the last 200 messages from @TheFreeConfigs.
    3. Extract vless/vmess/trojan/ss configs.
    4. Parse protocol, host, port, and country from each config.
    5. TCP-connect test each (host, port) with a 3s timeout (max 50 concurrent).
    6. POST all passing configs to CF_WORKER_URL/update with X-API-Secret.

Requirements: pyrogram==2.0.106, tgcrypto, requests
"""

import asyncio
import base64
import binascii
import json
import os
import re
import sys

import requests
from pyrogram import Client

CHANNELS = ["@TheFreeConfigs", "@v2rayNG_Matsuri", "@freev2rayssr", "@v2ray_configs", "@PrivateVPNs"]
MESSAGE_LIMIT = 100  # per channel
TCP_TIMEOUT = 3        # seconds, exact
TCP_CONCURRENCY = 50   # max simultaneous TCP connections

# Regional indicator pair → flag emoji
FLAG_EMOJI_RE = re.compile("[\U0001F1E6-\U0001F1FF]{2}")


def decode_b64(s: str) -> str:
    """Tolerant base64 (standard and urlsafe) with missing padding."""
    s = s.strip()
    padding = "=" * (-len(s) % 4)
    try:
        return base64.urlsafe_b64decode(s + padding).decode("utf-8", "ignore")
    except (binascii.Error, ValueError):
        try:
            return base64.b64decode(s + padding).decode("utf-8", "ignore")
        except (binascii.Error, ValueError):
            return ""


def extract_configs(text: str) -> list:
    """Pull all config URIs out of a message (handles wrapped lines and code blocks)."""
    if not text:
        return []
    # Strip markdown code block markers (```undefined, ```vless, ``` etc.)
    text = re.sub(r"```[a-zA-Z]*", " ", text)
    text = re.sub(r"```", " ", text)
    # Collapse whitespace so a config wrapped across lines becomes one token
    flat = re.sub(r"\s+", " ", text)
    found = []
    for m in re.finditer(r"(vless|vmess|trojan|ss)://[^\s]+", flat, flags=re.IGNORECASE):
        candidate = m.group(0).rstrip(".,;)")
        if len(candidate) > len(m.group(1)) + 4:
            found.append(candidate)
    return found


def flag_to_code(flag: str) -> str:
    """Convert a regional-indicator pair (e.g. the DE flag emoji) into 'DE'."""
    if len(flag) != 2:
        return ""
    a, b = ord(flag[0]), ord(flag[1])
    if 0x1F1E6 <= a <= 0x1F1FF and 0x1F1E6 <= b <= 0x1F1FF:
        return chr(a - 0x1F1E6 + ord("A")) + chr(b - 0x1F1E6 + ord("A"))
    return ""


def extract_country(config: str) -> str:
    """Look for a country code in remarks (#...) or anywhere in the URI."""
    remarks = config.split("#", 1)[1] if "#" in config else ""
    search = remarks or config

    # Bracketed: [DE]
    bracket = re.search(r"\[([A-Z]{2})\]", search.upper())
    if bracket:
        return bracket.group(1)

    # Flag emoji
    flag = FLAG_EMOJI_RE.search(search)
    if flag:
        code = flag_to_code(flag.group(0))
        if code:
            return code

    # Standalone 2-letter code in remarks
    m = re.search(r"\b([A-Z]{2})\b", remarks.upper())
    if m:
        return m.group(1)

    return "unknown"


def _strip_fragment(uri: str) -> str:
    return uri.split("#", 1)[0]


def parse_host_port(config: str):
    """Return (host, port) or (None, None) if parsing fails."""
    protocol = config.split("://", 1)[0].lower()
    body = _strip_fragment(config).split("://", 1)[1]

    if protocol == "vmess":
        data = decode_b64(body)
        if not data:
            return None, None
        try:
            obj = json.loads(data)
        except json.JSONDecodeError:
            return None, None
        host = obj.get("add") or obj.get("address")
        port = obj.get("port")
        try:
            port = int(port)
        except (TypeError, ValueError):
            port = None
        return (host or None), port

    if protocol == "ss":
        # SIP002: ss://BASE64@host:port  or  legacy: ss://BASE64(method:pass@host:port)
        if "@" in body:
            after_at = body.rsplit("@", 1)[1]
        else:
            decoded = decode_b64(body)
            if "@" in decoded:
                after_at = decoded.rsplit("@", 1)[1]
            else:
                return None, None
        after_at = after_at.split("?", 1)[0]
        return _split_host_port(after_at)

    # vless, trojan: scheme://uuid@host:port?params
    if "@" in body:
        after_at = body.rsplit("@", 1)[1]
        after_at = after_at.split("?", 1)[0]
        return _split_host_port(after_at)

    return None, None


def _split_host_port(chunk: str):
    chunk = chunk.strip().rstrip("/")
    if not chunk:
        return None, None
    # IPv6 literal: [2001:db8::1]:443
    m = re.match(r"^\[(.+)\]:(\d+)$", chunk)
    if m:
        return m.group(1), int(m.group(2))
    if ":" in chunk:
        host, _, port = chunk.rpartition(":")
        try:
            return host, int(port)
        except ValueError:
            return None, None
    return None, None


async def tcp_ok(host: str, port: int, semaphore: asyncio.Semaphore) -> bool:
    """Return True if TCP connection opens within TCP_TIMEOUT seconds."""
    if not host or not port or not (0 < port <= 65535):
        return False
    async with semaphore:
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port), timeout=TCP_TIMEOUT
            )
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            return True
        except Exception:
            return False


def build_record(config: str) -> dict:
    protocol = config.split("://", 1)[0].lower()
    host, port = parse_host_port(config)
    country = extract_country(config)
    return {
        "raw": config,
        "protocol": protocol,
        "host": host or "",
        "port": port or 0,
        # Always store as uppercase so DB queries are consistent
        "country": country.upper() if country != "unknown" else "unknown",
    }


async def scrape_configs(client: Client) -> list:
    """Return deduplicated list of raw config strings from multiple channels."""
    raw_configs = []
    seen = set()
    for channel in CHANNELS:
        try:
            count = 0
            async for msg in client.get_chat_history(channel, limit=MESSAGE_LIMIT):
                text = msg.text or msg.caption or ""
                for cfg in extract_configs(text):
                    key = cfg.strip()
                    if key and key not in seen:
                        seen.add(key)
                        raw_configs.append(key)
                        count += 1
            print(f"      {channel}: {count} config(s) found")
        except Exception as e:
            print(f"      {channel}: skipped ({e})")
    return raw_configs


async def main() -> None:
    for var in ("API_ID", "API_HASH", "SESSION_STRING", "CF_WORKER_URL", "API_SECRET"):
        if not os.environ.get(var):
            raise SystemExit(f"Missing required env var: {var}")

    api_id = int(os.environ["API_ID"])
    api_hash = os.environ["API_HASH"]
    session_string = os.environ["SESSION_STRING"]
    worker_url = os.environ["CF_WORKER_URL"].rstrip("/")
    api_secret = os.environ["API_SECRET"]

    app = Client(
        "collector",
        api_id=api_id,
        api_hash=api_hash,
        session_string=session_string,
        in_memory=True,
    )

    print(f"[1/4] Scraping {len(CHANNELS)} channels ({MESSAGE_LIMIT} msgs each)...")
    async with app:
        raw_configs = await scrape_configs(app)
    print(f"      Found {len(raw_configs)} unique config(s).")

    records = [build_record(c) for c in raw_configs]
    testable = [r for r in records if r["host"] and r["port"]]
    skipped = len(records) - len(testable)
    if skipped:
        print(f"      Skipped {skipped} config(s) with unparseable host/port.")

    print(f"[2/4] TCP-testing {len(testable)} config(s) "
          f"(timeout={TCP_TIMEOUT}s, concurrency={TCP_CONCURRENCY})...")

    semaphore = asyncio.Semaphore(TCP_CONCURRENCY)
    tasks = [tcp_ok(r["host"], r["port"], semaphore) for r in testable]
    results = await asyncio.gather(*tasks)

    passing = [rec for rec, ok in zip(testable, results) if ok]
    print(f"      {len(passing)}/{len(testable)} config(s) passed TCP.")

    if not passing:
        print("[3/4] No passing configs — nothing to send.")
        print("[4/4] Done.")
        return

    print(f"[3/4] POSTing {len(passing)} config(s) to {worker_url}/update ...")
    resp = requests.post(
        f"{worker_url}/update",
        json={"configs": passing},
        headers={
            "X-API-Secret": api_secret,
            "Content-Type": "application/json",
        },
        timeout=60,
    )
    if resp.status_code != 200:
        print(f"      ERROR: worker returned {resp.status_code}: {resp.text}", file=sys.stderr)
        raise SystemExit(1)

    print(f"      Worker response: {resp.text}")
    print("[4/4] Done.")


if __name__ == "__main__":
    asyncio.run(main())
