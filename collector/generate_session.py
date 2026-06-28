"""
generate_session.py — Run this script ONCE locally to create a Pyrogram
StringSession, then copy the printed string into a GitHub Secret named
SESSION_STRING. No file is written; the string is only printed to stdout.

Requirements:
    pip install pyrogram==2.0.106 tgcrypto
"""

import asyncio
import sys

from pyrogram import Client


async def main() -> None:
    api_id_input = input("Enter your API_ID (from https://my.telegram.org): ").strip()
    api_hash = input("Enter your API_HASH: ").strip()
    phone_number = input(
        "Enter your phone number (international format, e.g. +98...): "
    ).strip()

    if not api_id_input.isdigit():
        raise SystemExit("API_ID must be numeric.")
    if not api_hash:
        raise SystemExit("API_HASH must not be empty.")
    if not phone_number:
        raise SystemExit("Phone number must not be empty.")

    # in_memory=True keeps auth state in RAM only (no .session file on disk).
    app = Client(
        "session_generator",
        api_id=int(api_id_input),
        api_hash=api_hash,
        phone_number=phone_number,
        in_memory=True,
    )

    print(
        "\nStarting login. Telegram will send you a code "
        "(and a 2FA password if enabled) — answer the prompts.\n"
    )

    await app.start()

    me = await app.get_me()
    print(f"Logged in as @{me.username} (id={me.id}).")

    session_string = await app.export_session_string()
    await app.stop()

    print("\n" + "=" * 70)
    print("YOUR STRING SESSION — copy everything between the dashed lines:")
    print("-" * 70)
    print(session_string)
    print("-" * 70)
    print("Add it to GitHub Secrets as: SESSION_STRING")
    print("Do NOT share this string — it grants full access to your Telegram account.")
    print("=" * 70 + "\n")


if __name__ == "__main__":
    asyncio.run(main())
