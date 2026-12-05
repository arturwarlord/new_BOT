"""Verify Bitget Classic USDT-Futures API credentials using read-only requests only.

This check never places, modifies, or cancels orders. It deliberately suppresses
balances, open-position details, and raw exchange error bodies from Actions logs.
"""
from __future__ import annotations

import os
import re
import sys
from typing import Callable

from bot.broker import BitgetBroker

_REQUIRED_SECRETS = (
    "BITGET_API_KEY",
    "BITGET_API_SECRET",
    "BITGET_API_PASSPHRASE",
)


def _safe_failure(stage: str, exc: Exception) -> str:
    """Return a redacted diagnostic; never echo raw exchange responses."""
    message = str(exc).lower()
    status_match = re.search(r"HTTP\s+(\d{3})", str(exc), flags=re.IGNORECASE)
    code_match = re.search(
        r"""['"]code['"]\s*:\s*['"]([^'"]+)['"]""",
        str(exc),
        flags=re.IGNORECASE,
    )
    status = status_match.group(1) if status_match else None
    code = code_match.group(1) if code_match else None

    if "signature" in message or "passphrase" in message or status == "401":
        reason = (
            "Bitget rejected authentication. Check that the three GitHub secret "
            "names are exact and that the saved API Key, Secret Key, and Passphrase "
            "belong to the same key."
        )
    elif (
        status == "403"
        or "permission" in message
        or "whitelist" in message
        or "forbidden" in message
    ):
        reason = (
            "Bitget denied access. Check the key's read-only Futures permissions, "
            "IP restrictions, and whether this key can access the Classic Futures API."
        )
    elif "no usdt futures account" in message:
        reason = (
            "The API key authenticated, but no USDT-M Futures account was returned. "
            "Check the account type and whether USDT-M Futures is enabled."
        )
    else:
        reason = (
            "The request failed. Check the Bitget account/API mode and retry; "
            "the raw response is hidden to avoid exposing account information in logs."
        )

    metadata = []
    if status:
        metadata.append(f"HTTP {status}")
    if code:
        metadata.append(f"Bitget code {code}")
    suffix = f" ({', '.join(metadata)})" if metadata else ""
    return f"FAIL: {stage}. {reason}{suffix}"


def check_connection(
    broker: BitgetBroker,
    emit: Callable[[str], None] = print,
) -> int:
    """Check only authenticated GET endpoints; return a process exit code."""
    try:
        # Calls GET /api/v2/mix/account/accounts. Do not print the returned balance.
        broker.equity()
    except Exception as exc:
        emit(_safe_failure("futures account read", exc))
        return 1

    emit("PASS: authenticated futures account read (balance hidden).")

    try:
        # Calls GET /api/v2/mix/position/all-position. Do not print position details.
        broker.position("BTCUSDT")
    except Exception as exc:
        emit(_safe_failure("futures positions read", exc))
        return 1

    emit("PASS: authenticated futures positions read (details hidden).")
    emit("PASS: read-only connection check completed; no orders were sent.")
    return 0


def main() -> int:
    missing = [name for name in _REQUIRED_SECRETS if not os.environ.get(name)]
    if missing:
        print(
            "FAIL: missing GitHub Actions secrets: "
            + ", ".join(missing)
            + ". Add them under Settings → Secrets and variables → Actions."
        )
        return 2

    try:
        # demo=False is intentional: this checks the regular account's read-only API.
        # check_connection uses only equity() and position(), both GET-only methods.
        broker = BitgetBroker(demo=False)
    except Exception:
        print(
            "FAIL: could not initialize Bitget client. Check the three required "
            "GitHub Actions secret names; credential values are never printed."
        )
        return 2

    return check_connection(broker)


if __name__ == "__main__":
    sys.exit(main())
