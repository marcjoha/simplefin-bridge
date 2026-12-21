from __future__ import annotations

import base64
import binascii
import logging
import re
import time
from collections.abc import Callable
from decimal import Decimal, InvalidOperation
from pathlib import Path

import pyotp

from simplefin_bridge.models import format_sek
from simplefin_bridge.sources.base import (
    Source,
    SourceAuthError,
    SourceError,
    load_json_secret,
    prompt_secret_text,
    prompt_text,
)
from simplefin_bridge.sources.registry import SOURCE_SPECS

log = logging.getLogger("simplefin-bridge.avanza")

AVANZA_ORG = SOURCE_SPECS["avanza"].org
AVANZA_URL = AVANZA_ORG.url
TIMEOUT_MS = 30_000


def parse_avanza_sek(raw_text: str) -> Decimal:
    """Parse Avanza's Swedish formatted SEK value (e.g. '1 234 567,89\\xa0krkronor')."""
    # Keep digits, decimal separators and minus signs (including Unicode minus \u2212);
    # drop spaces, NBSPs and 'kr'/'kronor' (Avanza's DOM includes a screen-reader suffix).
    cleaned = re.sub(r"[^\d,.\-\u2212]", "", raw_text).replace("\u2212", "-").replace(",", ".")
    if not cleaned:
        raise SourceError(f"Empty Avanza balance text: {raw_text!r}")
    try:
        return Decimal(cleaned)
    except InvalidOperation as exc:
        raise SourceError(f"Could not parse Avanza balance text: {raw_text!r}") from exc


def normalize_totp_secret(totp_secret: str) -> str:
    """Normalize and validate a Base32 TOTP secret (accepts spaces and unpadded seeds)."""
    normalized = totp_secret.replace(" ", "").strip().upper()
    # base64.b32decode requires input length to be a multiple of 8; pad unpadded seeds with '='.
    padded = normalized + "=" * ((-len(normalized)) % 8)
    try:
        decoded = base64.b32decode(padded, casefold=False)
    except (binascii.Error, ValueError) as exc:
        raise SourceAuthError("Invalid Avanza TOTP secret (must be Base32)") from exc
    if not decoded:
        raise SourceAuthError("Invalid Avanza TOTP secret (must be Base32)")
    return normalized


def _scrub_secrets(text: str, secrets_to_redact: tuple[str, ...]) -> str:
    redacted = text
    for secret in secrets_to_redact:
        if secret:
            redacted = redacted.replace(secret, "[REDACTED]")
    return redacted


def generate_totp_safe(
    totp_secret: str,
    min_remaining_seconds: int = 3,
    *,
    clock: Callable[[], float] = time.time,
    sleeper: Callable[[float], None] = time.sleep,
) -> str:
    """Generate a TOTP code for a normalized secret, waiting past the 30s boundary if needed."""
    remaining = 30.0 - (clock() % 30.0)
    if remaining < min_remaining_seconds:
        sleeper(remaining + 0.5)
    return pyotp.TOTP(totp_secret).at(int(clock()))


class AvanzaSource(Source):
    source_id = "avanza"
    org = AVANZA_ORG

    def __init__(self, secret_file: Path, *, headless: bool = True) -> None:
        self._secret_file = secret_file
        self._headless = headless

    def _load_credentials(self) -> tuple[str, str, str]:
        data = load_json_secret(self._secret_file, ("username", "password", "totp_secret"))
        totp_secret = normalize_totp_secret(str(data["totp_secret"]))
        return str(data["username"]), str(data["password"]), totp_secret

    def _scrape_total_sek(self, username: str, password: str, totp_secret: str) -> Decimal:
        # Lazy import so validation helpers and tests can import this module without Playwright.
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
        from playwright.sync_api import sync_playwright

        totp_code = ""
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=self._headless)
            try:
                page = browser.new_page()
                page.set_default_timeout(TIMEOUT_MS)

                log.info("Navigating to Avanza")
                page.goto(AVANZA_URL, wait_until="domcontentloaded")

                # Cookie banner is optional depending on region/session
                try:
                    page.get_by_role("button", name="Godkänn alla cookies").click(timeout=5_000)
                except PlaywrightTimeoutError:
                    log.debug("Cookie consent banner not shown; continuing")

                page.get_by_role("button", name="Logga in", exact=True).click()
                page.get_by_role("button", name="Användarnamn och lösenord").click()
                page.get_by_role("textbox", name="Användarnamn").fill(username)
                page.get_by_role("textbox", name="Lösenord").fill(password)
                page.get_by_role("button", name="Logga in").click()

                # Only post-submit 2FA/navigation timeouts open the circuit breaker as auth errors;
                # earlier timeouts (page load, login form) fall through as transient SourceErrors.
                try:
                    totp_input = page.get_by_role("textbox", name="Mata in koden som visas i din")
                    totp_input.wait_for(state="visible")
                    totp_code = generate_totp_safe(totp_secret)
                    totp_input.fill(totp_code)
                    page.get_by_role("link", name="Min ekonomi").click()
                except PlaywrightTimeoutError as exc:
                    raise SourceAuthError(
                        "Avanza login or 2FA verification did not reach 'Min ekonomi'"
                    ) from exc

                page.locator("[data-analytics-label='Totalt värde']").click()
                tag = page.locator("aza-total-values-breakdown").locator("aza-numerical").first
                raw_text = tag.text_content()
                if raw_text is None:
                    raise SourceError("Avanza total balance element returned empty text")
                return parse_avanza_sek(raw_text)
            except PlaywrightError as exc:
                safe_msg = _scrub_secrets(str(exc), (password, totp_secret, username, totp_code))
                raise SourceError(f"Avanza Playwright error: {safe_msg}") from exc
            finally:
                browser.close()

    def fetch_total(self) -> Decimal:
        username, password, totp_secret = self._load_credentials()
        total_sek = self._scrape_total_sek(username, password, totp_secret)
        log.info("Fetched Avanza total balance (%s SEK)", format_sek(total_sek))
        return total_sek


def build_source(secret_file: Path, *, headed: bool = False) -> Source:
    return AvanzaSource(secret_file=secret_file, headless=not headed)


def prompt_secret() -> dict[str, str]:
    """Interactively prompt for and validate Avanza credentials."""
    username = prompt_text("Avanza username: ").strip()
    password = prompt_secret_text("Avanza password: ")
    raw_totp = prompt_secret_text("Avanza TOTP secret (base32): ")
    if not username or not password or not raw_totp:
        raise SourceError("All Avanza fields are required.")
    return {
        "username": username,
        "password": password,
        "totp_secret": normalize_totp_secret(raw_totp),
    }
