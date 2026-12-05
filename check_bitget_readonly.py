"""Verify Bitget Classic USDT-Futures access and live prerequisites using GET-only calls.

This check never places, modifies, or cancels orders. It deliberately suppresses
balances, open-position details, and raw exchange error bodies from Actions logs.
"""
from __future__ import annotations

import json
import os
import re
import sys
from typing import Callable, Iterable

from bot.broker import BitgetBroker

_REQUIRED_SECRETS = (
    "BITGET_API_KEY",
    "BITGET_API_SECRET",
    "BITGET_API_PASSPHRASE",
)
_EXPECTED_MARGIN_MODE = "crossed"
_EXPECTED_POSITION_MODE = "one_way_mode"


def _safe_failure(stage: str, exc: Exception) -> str:
    """Return a redacted diagnostic; never echo raw exchange responses."""
    message = str(exc).lower()
    status_match = re.search(r"HTTP\\s+(\\d{3})", str(exc), flags=re.IGNORECASE)
    code_match = re.search(
        r"""['"]code['"]\\s*:\\s*['"]([^'"]+)['"]""",
        str(exc),
        flags=re.IGNORECASE,
    )
    status = status_match.group(1) if status_match else None
    code = code_match.group(1) if code_match else None

    if "signature" in message or "passphrase" in message or status == "401":
        reason = (
            "Bitget rejected authentication. Check that the three configured "
            "credential values belong to the same API key."
        )
    elif (
        status == "403"
        or "permission" in message
        or "whitelist" in message
        or "forbidden" in message
    ):
        reason = (
            "Bitget denied access. Check this key's read-only Futures permissions, "
            "IP restrictions, and API account mode."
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


def _load_managed_symbols(path: str = "config/portfolio.json") -> list[str]:
    with open(path, encoding="utf-8") as file:
        portfolio = json.load(file)
    symbols = list(dict.fromkeys(
        str(sleeve["symbol"]).upper()
        for sleeve in portfolio.get("sleeves", [])
        if sleeve.get("symbol")
    ))
    if not symbols:
        raise ValueError("portfolio has no managed symbols")
    return symbols


def check_connection(
    broker: BitgetBroker,
    emit: Callable[[str], None] = print,
    symbols: Iterable[str] = ("BTCUSDT",),
) -> int:
    """Check only authenticated GET endpoints; return a process exit code."""
    symbols = tuple(dict.fromkeys(str(symbol).upper() for symbol in symbols))
    if not symbols:
        emit("FAIL: no managed futures symbols were supplied.")
        return 2

    try:
        # Calls GET /api/v2/mix/account/accounts. Do not print the returned balance.
        broker.equity()
    except Exception as exc:
        emit(_safe_failure("futures account read", exc))
        return 1

    emit("PASS: authenticated futures account read (balance hidden).")

    try:
        # Verify the same Classic account mode expected by BitgetBroker before any order.
        for symbol in symbols:
            settings = broker.account_settings(symbol)
            if settings.get("marginMode") != _EXPECTED_MARGIN_MODE:
                emit(
                    "FAIL: futures account settings are incompatible with this bot. "
                    "Expected cross margin for every managed market."
                )
                return 1
            if settings.get("posMode") != _EXPECTED_POSITION_MODE:
                emit(
                    "FAIL: futures account settings are incompatible with this bot. "
                    "Expected one-way position mode for every managed market."
                )
                return 1
    except Exception as exc:
        emit(_safe_failure("futures account mode read", exc))
        return 1

    emit(
        f"PASS: cross margin and one-way mode confirmed for {len(symbols)} managed markets."
    )

    try:
        # GET /api/v2/mix/position/all-position; do not print position details.
        open_managed_positions = sum(
            broker.position(symbol) is not None for symbol in symbols
        )
    except Exception as exc:
        emit(_safe_failure("futures positions read", exc))
        return 1

    if open_managed_positions:
        emit(
            "FAIL: existing positions were found in one or more bot-managed markets. "
            "Reconcile them before starting the bot; no position details are printed."
        )
        return 1

    emit("PASS: no existing positions in the bot-managed markets.")
    emit("PASS: read-only preflight completed; no orders or account settings were changed.")
    return 0


def main() -> int:
    missing = [name for name in _REQUIRED_SECRETS if not os.environ.get(name)]
    if missing:
        print(
            "FAIL: missing configured API credentials: "
            + ", ".join(missing)
            + "."
        )
        return 2

    try:
        # demo=False is intentional: this checks the regular account's read-only API.
        broker = BitgetBroker(demo=False)
        symbols = _load_managed_symbols()
    except Exception:
        print(
            "FAIL: could not initialize Bitget client or load the configured portfolio. "
            "Credential values are never printed."
        )
        return 2

    return check_connection(broker, symbols=symbols)


if __name__ == "__main__":
    sys.exit(main())
