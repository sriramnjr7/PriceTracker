"""Shared scraping machinery.

``BaseScraper`` implements the common retry/delay/fallback dance and a few
DOM-agnostic helpers.  Each platform sub-class only has to declare:

* ``platform``            - slug used in the DB.
* ``prefer_js``           - whether the site needs a real browser first.
* ``title_selectors``     - ordered CSS selectors for the product title.
* ``price_selectors``     - ordered CSS selectors for the selling price.
* ``out_of_stock_keywords`` - substrings that mark a product as sold out.

Two fetch strategies are provided:

* ``_static_fetch`` - plain ``httpx`` GET with rotated user agents. Fast and
  light, but Myntra/Ajio render prices with JavaScript so this returns no
  price for those sites.
* ``_js_fetch``     - headless Chromium via Playwright (optionally hardened
  with ``playwright-stealth``), waits for the price element, then dumps DOM.

``scrape()`` runs the preferred strategy first and transparently falls back to
the other one if no usable price/title could be extracted.  A random 2-5s
delay between attempts keeps us under the sites' rate limits.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import shutil
import signal
import weakref
from abc import ABC
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Optional

import httpx
from bs4 import BeautifulSoup

from config import settings

logger = logging.getLogger(__name__)

_LOOP_BROWSER_SEMS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = weakref.WeakKeyDictionary()
_CHALLENGE_MARKERS = (
    "api-services-support@amazon.com",
    "validatecaptcha",
    "/errors/validatecaptcha",
    "sorry, we just need to make sure you're not a robot",
)


def get_browser_semaphore() -> asyncio.Semaphore:
    """Return a per-event-loop Semaphore(1) so at most one headless browser runs on the 1 GB VM."""
    loop = asyncio.get_running_loop()
    sem = _LOOP_BROWSER_SEMS.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(1)
        _LOOP_BROWSER_SEMS[loop] = sem
    return sem


async def launch_chromium(playwright, headless: bool = True):
    """Launch Playwright Chromium using installed Chrome only when present, with safe VM flags."""
    args = [
        "--disable-blink-features=AutomationControlled",
        "--no-sandbox",
        "--disable-dev-shm-usage",
        "--disable-gpu",
        "--disable-extensions",
    ]
    has_system_chrome = bool(
        shutil.which("google-chrome")
        or os.path.exists("/opt/google/chrome/chrome")
        or os.path.exists(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
    )
    if has_system_chrome:
        try:
            return await playwright.chromium.launch(channel="chrome", headless=headless, args=args)
        except Exception:
            pass
    return await playwright.chromium.launch(headless=headless, args=args)


def cleanup_orphan_browser_drivers(force: bool = False) -> int:
    """Reap leaked patchright/playwright drivers and Chromium descendants of this process."""
    if os.name != "posix" or not os.path.isdir("/proc"):
        return 0
    if not force:
        try:
            sem = get_browser_semaphore()
            if sem.locked():
                return 0
        except RuntimeError:
            pass

    my_pid = os.getpid()
    my_uid = os.getuid() if hasattr(os, "getuid") else -1
    procs: dict[int, tuple[int, int, str]] = {}
    try:
        for entry in os.scandir("/proc"):
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            if pid == my_pid:
                continue
            try:
                uid = entry.stat().st_uid
                with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="ignore") as f:
                    stat_txt = f.read()
                rparen = stat_txt.rfind(")")
                if rparen == -1:
                    continue
                ppid = int(stat_txt[rparen + 2 :].split()[1])
                with open(f"/proc/{pid}/cmdline", "rb") as f:
                    cmd = f.read().replace(b"\x00", b" ").decode("utf-8", errors="ignore")
                procs[pid] = (ppid, uid, cmd)
            except (FileNotFoundError, ProcessLookupError, PermissionError, ValueError, IndexError):
                continue
    except Exception:
        return 0

    driver_tokens = (
        "patchright/driver/node",
        "playwright/driver/node",
        "chrome-headless-shell",
        "/chromium",
        "ms-playwright/",
    )
    roots = [
        pid
        for pid, (ppid, uid, cmd) in procs.items()
        if (ppid == my_pid and any(tok in cmd for tok in driver_tokens))
        or (
            ppid == 1
            and uid == my_uid
            and (
                "ms-playwright/" in cmd
                or ("chrome_crashpad_handler" in cmd and "google-chrome-for-testing" in cmd)
            )
        )
    ]
    if not roots:
        return 0

    # Walk descendants so grandchild Chromium helpers are killed before their driver node,
    # preventing Chromium processes from being reparented to PID 1.
    children_by_ppid: dict[int, list[int]] = {}
    for pid, (ppid, _, _) in procs.items():
        children_by_ppid.setdefault(ppid, []).append(pid)

    ordered_to_kill: list[int] = []
    seen = set(roots)
    frontier = list(roots)
    while frontier:
        ordered_to_kill.extend(frontier)
        next_frontier: list[int] = []
        for parent_pid in frontier:
            for child_pid in children_by_ppid.get(parent_pid, ()):
                if child_pid not in seen:
                    seen.add(child_pid)
                    next_frontier.append(child_pid)
        frontier = next_frontier

    killed = 0
    for pid in reversed(ordered_to_kill):
        try:
            os.kill(pid, signal.SIGKILL)
            killed += 1
        except (ProcessLookupError, PermissionError):
            continue

    if killed:
        logger.warning("Reaped %d orphaned browser/driver process(es) of PID %d", killed, my_pid)
    return killed


@asynccontextmanager
async def browser_session_lock():
    """Serialize headless browser usage (1 at a time) and reap leaked drivers immediately on exit/cancel."""
    sem = get_browser_semaphore()
    async with sem:
        try:
            yield
        finally:
            cleanup_orphan_browser_drivers(force=True)

USER_AGENTS = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:130.0) Gecko/20100101 Firefox/130.0",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
)


class ScrapeError(Exception):
    """Raised when a product page cannot be parsed after all retries."""


@dataclass
class ScrapeResult:
    """Normalised result of a successful scrape."""

    title: str
    price: Optional[float]
    in_stock: bool
    platform: str
    url: str
    effective_price: Optional[float] = None
    offers: Optional[list[str]] = None
    supercoins_earned: Optional[int] = None
    supercoin_ratio: Optional[float] = None
    is_supercoin_deal: bool = False


def _priceish_class(value) -> bool:
    """bs4 helper: match elements whose class attribute mentions 'price'."""
    classes = value if isinstance(value, list) else ([value] if value else [])
    return any("price" in str(cls).lower() for cls in classes)


def is_browser_fallback_disabled() -> bool:
    """Return True when CI/serverless/low-RAM env explicitly disables headless browser fallbacks."""
    return bool(
        os.getenv("CI")
        or os.getenv("GITHUB_ACTIONS")
        or os.getenv("VERCEL")
        or os.getenv("AWS_LAMBDA_FUNCTION_NAME")
        or os.getenv("DISABLE_BROWSER_FALLBACK", "").strip().lower() in ("1", "true", "yes")
    )


_NON_PRODUCT_CARD_TOKENS = (
    "product-recommendations",
    "related-products",
    "related products",
    "recommended-products",
    "card__information",
    "card-information",
    "card-wrapper",
    "card__content",
    "recently-viewed",
    "up-sells",
    "upsell",
    "cross-sell",
    "also-like",
)


class BaseScraper(ABC):
    platform: str = "base"
    prefer_js: bool = False
    title_selectors: tuple[str, ...] = ()
    price_selectors: tuple[str, ...] = ()
    out_of_stock_keywords: tuple[str, ...] = (
        "out of stock",
        "sold out",
        "currently unavailable",
        "not available",
    )

    def __init__(self, config=settings) -> None:
        self.config = config

    # ------------------------------------------------------------- public API
    async def scrape(self, url: str) -> ScrapeResult:
        """Fetch a product page and return a normalised result.

        Tries the preferred strategy first, then falls back to the other.
        Raises :class:`ScrapeError` when both strategies fail.
        """
        order = ("static", "js") if not self.prefer_js else ("js", "static")
        errors: list[str] = []
        for strategy in order:
            html = await (self._js_fetch(url) if strategy == "js" else self._static_fetch(url))
            if html is None:
                errors.append(f"{strategy}: no response")
                continue
            try:
                result = self.parse(html, url)
            except Exception as exc:  # a malformed page should never kill the loop
                errors.append(f"{strategy}: {exc}")
                continue
            if result.price is not None and result.title:
                logger.info(
                    "[%s] %s -> INR %s (%s)",
                    self.platform,
                    result.title[:60],
                    result.price,
                    "in stock" if result.in_stock else "out of stock",
                )
                return result

            # Explicit out of stock with resolved title
            if result.title and result.in_stock is False:
                logger.info(
                    "[%s] %s -> Out of stock (explicit)",
                    self.platform,
                    result.title[:60],
                )
                return result

            if result.title:
                last_candidate = result
            errors.append(f"{strategy}: price missing or unrendered")

        # If price was not found on first strategy, but page title was found across strategies
        if 'last_candidate' in locals() and last_candidate is not None:
            logger.info(
                "[%s] %s -> Unlisted price / Out of stock after trying %s",
                self.platform,
                last_candidate.title[:60],
                order,
            )
            return last_candidate

        raise ScrapeError(
            f"{self.platform}: could not extract product info for {url} ({'; '.join(errors)})"
        )

    # ---------------------------------------------------------------- parsing
    def parse(self, html: str, url: str) -> ScrapeResult:
        soup = BeautifulSoup(html, "html.parser")
        return ScrapeResult(
            title=self._extract_title(soup),
            price=self._extract_price(soup),
            in_stock=self._extract_stock(soup),
            platform=self.platform,
            url=url,
        )

    def _extract_title(self, soup: BeautifulSoup) -> str:
        for selector in self.title_selectors:
            node = soup.select_one(selector)
            if node:
                text = node.get_text(" ", strip=True)
                if text:
                    return text

        # Schema.org Product JSON-LD name
        for script in soup.find_all("script"):
            stype = script.get("type", "")
            if "ld+json" in stype or "json" in stype:
                txt = script.string or script.get_text()
                if not txt or "name" not in txt:
                    continue
                try:
                    data = json.loads(txt)
                    if isinstance(data, list) and data:
                        data = data[0]
                    if isinstance(data, dict) and data.get("@type") == "Product" and data.get("name"):
                        return str(data["name"]).strip()
                except Exception:
                    pass

        # Generic fallback: the OpenGraph title meta tag.
        meta = soup.find("meta", attrs={"property": "og:title"})
        if meta:
            content = (meta.get("content") or "").strip()
            if content:
                return content

        # Page <title> tag
        title_tag = soup.find("title")
        if title_tag:
            text = title_tag.get_text(" ", strip=True)
            if text:
                return text

        return ""

    def _is_in_non_product_card(self, node: Any) -> bool:
        """Return True if node sits inside nav/footer/recommendation/related-product cards rather than hero PDP."""
        curr = node
        depth = 0
        while curr is not None and depth < 30:
            tag = getattr(curr, "name", "")
            if tag in ("body", "html", "[document]"):
                break
            if tag in ("header", "footer", "nav", "aside", "product-recommendations"):
                return True
            if hasattr(curr, "get"):
                cls_val = curr.get("class")
                cls_str = " ".join(cls_val) if isinstance(cls_val, list) else str(cls_val or "")
                id_str = str(curr.get("id") or "")
                combined = f"{tag} {cls_str} {id_str}".lower()
                if any(tok in combined for tok in _NON_PRODUCT_CARD_TOKENS):
                    return True
            curr = getattr(curr, "parent", None)
            depth += 1
        return False

    def _scope_product_container(self, soup: BeautifulSoup) -> Any:
        """Select the main product container on PDP pages to avoid related/upsell contamination."""
        return (
            soup.select_one("product-info")
            or soup.select_one(".product__info-container")
            or soup.select_one(".product__info-wrapper")
            or soup.select_one(".product-single__meta")
            or soup.select_one(".product-single")
            or soup.select_one("form[action*='/cart/add']")
            or soup.select_one(".summary.entry-summary")
            or soup.select_one(".entry-summary")
            or soup
        )

    def _extract_price(self, soup: BeautifulSoup) -> Optional[float]:
        """Extract selling price using Schema.org JSON-LD, platform selectors, and clean fallbacks."""
        # 1. Authoritative: Schema.org Product JSON-LD (supports Amazon, Myntra, Ajio, BigBasket, Casio, etc.)
        for script in soup.find_all("script"):
            stype = script.get("type", "")
            if "ld+json" in stype or "json" in stype:
                txt = script.string or script.get_text()
                if not txt or "offers" not in txt:
                    continue
                try:
                    data = json.loads(txt)
                    if isinstance(data, list) and data:
                        data = data[0]
                    if isinstance(data, dict):
                        offers = data.get("offers")
                        if isinstance(offers, dict) and "price" in offers:
                            val = float(offers["price"])
                            if val > 0:
                                return val
                        elif isinstance(offers, list) and offers:
                            for off in offers:
                                if isinstance(off, dict) and "price" in off:
                                    val = float(off["price"])
                                    if val > 0:
                                        return val
                except Exception:
                    continue

        scoped = self._scope_product_container(soup)

        # 2. Platform CSS Selectors (scoped strictly out of recommendation cards)
        for selector in self.price_selectors:
            for node in scoped.select(selector):
                if self._is_in_non_product_card(node):
                    continue
                value = self.clean_price(node.get_text(" ", strip=True))
                if value is not None and value > 0:
                    return value

        # 3. Last-resort: any clean element whose class mentions 'price' inside product scope
        for node in scoped.find_all(attrs={"class": _priceish_class}):
            if node.name in ("script", "style") or self._is_in_non_product_card(node):
                continue
            value = self.clean_price(node.get_text(" ", strip=True))
            if value is not None and value > 0:
                return value
        return None

    def _extract_stock(self, soup: BeautifulSoup) -> bool:
        """Default stock check: check product container (or body) for 'out of stock' markers."""
        scoped = self._scope_product_container(soup)
        body = scoped.get_text(" ", strip=True).lower()
        return not any(keyword in body for keyword in self.out_of_stock_keywords)

    def _has_scoped_oos_marker(self, soup: BeautifulSoup) -> bool:
        """Check primary product container for out-of-stock keywords, excluding related/upsell sections."""
        container = self._scope_product_container(soup)
        if container is soup:
            fragments = [
                el.get_text(" ", strip=True).lower()
                for el in soup.find_all(["p", "div", "span", "button", "li"])
                if not self._is_in_non_product_card(el)
            ]
            text_lower = " ".join(fragments) if fragments else soup.get_text(" ", strip=True).lower()
        else:
            text_lower = container.get_text(" ", strip=True).lower()
        return any(kw in text_lower for kw in self.out_of_stock_keywords)

    @staticmethod
    def clean_price(text: Optional[str]) -> Optional[float]:
        """Turn display text like 'Rs. 1,29,999.00' or 'Price: ₹1,049' into 1049.0."""
        if not text:
            return None
        text = str(text).replace("\u00a0", " ").strip()
        lower = text.lower()

        # Reject discount badges, cashback, coupons, fee additions, and EMI phrases
        if any(bad in lower for bad in (" off", "/m", "per month", "cashback", "save ", "save₹", "coupon", "fee", "protect", "unlock")):
            return None

        # 1. Prefer explicit currency prefixed number
        m = re.search(r"(?:₹|Rs\.?|INR)\s*([0-9][0-9,]*(?:\.[0-9]+)?)", text, re.I)
        if m:
            try:
                return float(m.group(1).replace(",", ""))
            except ValueError:
                pass
        # 2. Strict fallback: ONLY standalone numeric strings (e.g. "3560" or "3560.00")
        # Prevents pulling model numbers like "360" or "10" from sentences/titles
        if len(text) < 15 and re.match(r"^\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*$", text):
            try:
                return float(text.replace(",", ""))
            except ValueError:
                pass
        return None

    @staticmethod
    def _is_bot_challenge(html: Optional[str], platform: str = "") -> bool:
        """Detect CAPTCHA / JS anti-bot stub responses before wasting parse or fallback cycles."""
        if not html:
            return True
        snippet = html[:6000].lower()
        if any(marker in snippet for marker in _CHALLENGE_MARKERS):
            return True
        if platform == "amazon" and len(html) < 12000:
            has_product_dom = ("id=\"producttitle\"" in snippet) or ("pricetopay" in snippet)
            if ("a-no-js" in snippet or "<title dir=\"ltr\">amazon.in</title>" in snippet) and not has_product_dom:
                return True
        if platform == "myntra" and len(html) < 2500:
            if "site maintenance" in snippet or "oops! something went wrong" in snippet:
                return True
        return False

    # ------------------------------------------------------------ static fetch
    async def _static_fetch(self, url: str) -> Optional[str]:
        """Fetch static page with Scrapling (TLS impersonation) or httpx fallback."""
        is_serverless = bool(os.getenv("VERCEL") or os.getenv("AWS_LAMBDA_FUNCTION_NAME"))
        retries = 2 if is_serverless else int(self.config.retries)
        if self.platform == "amazon":
            retries = min(retries, 2)
        timeout_val = 15 if is_serverless else int(self.config.request_timeout)
        saw_bot_challenge = False

        # 1. Try Scrapling Fetcher with Chrome TLS Impersonation (AGENTS.md specification)
        try:
            from scrapling import Fetcher
            for attempt in range(retries):
                try:
                    response = await asyncio.to_thread(
                        Fetcher.get,
                        url,
                        impersonate="chrome",
                        stealthy_headers=True,
                        timeout=timeout_val,
                        follow_redirects=True,
                    )
                    if response.status == 200:
                        body_html = getattr(response, "html_content", "") or (
                            response.body.decode("utf-8", errors="ignore")
                            if hasattr(response, "body")
                            else ""
                        )
                        if body_html and len(body_html) > 3000:
                            if not self._is_bot_challenge(body_html, self.platform):
                                return body_html
                            saw_bot_challenge = True
                            logger.warning("[%s] Scrapling received bot challenge (attempt %s/%s)", self.platform, attempt + 1, retries)
                        elif body_html and self._is_bot_challenge(body_html, self.platform):
                            saw_bot_challenge = True
                    logger.warning(
                        "[%s] scrapling GET %s -> HTTP %s (len=%s, attempt %s/%s)",
                        self.platform, url, response.status, len(getattr(response, "body", b"") or b""), attempt + 1, retries,
                    )
                    if self.platform in ("amazon", "myntra") and saw_bot_challenge:
                        break
                except Exception as exc:
                    logger.warning("[%s] scrapling fetch error: %s", self.platform, exc)
                if attempt + 1 < retries:
                    await self._polite_delay(backoff=attempt + 1)
        except (ImportError, AttributeError) as exc:
            logger.debug("[%s] Scrapling Fetcher unavailable: %s", self.platform, exc)

        # Plain httpx lacks TLS impersonation and is consistently blocked after a bot/maintenance wall
        if self.platform in ("amazon", "myntra") and saw_bot_challenge:
            return None

        # 2. Fallback to standard httpx GET with realistic browser headers & Google referer
        headers = {
            "User-Agent": self._random_user_agent(),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "en-IN,en;q=0.9,hi;q=0.8",
            "Referer": "https://www.google.com/",
            "Sec-Ch-Ua": '"Not A(Brand";v="99", "Google Chrome";v="125", "Chromium";v="125"',
            "Sec-Ch-Ua-Mobile": "?0",
            "Sec-Ch-Ua-Platform": '"Windows"',
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "cross-site",
            "Sec-Fetch-User": "?1",
            "Upgrade-Insecure-Requests": "1",
        }
        for attempt in range(retries):
            try:
                async with httpx.AsyncClient(
                    follow_redirects=True, timeout=timeout_val
                ) as client:
                    response = await client.get(url, headers=headers)
                if response.status_code == 200 and len(response.text) > 3000:
                    if not self._is_bot_challenge(response.text, self.platform):
                        return response.text
                logger.warning(
                    "[%s] static GET %s -> HTTP %s (len=%s, attempt %s/%s)",
                    self.platform, url, response.status_code, len(response.text), attempt + 1, retries,
                )
                if self.platform in ("amazon", "myntra") and response.status_code == 200 and self._is_bot_challenge(response.text, self.platform):
                    break
            except (httpx.HTTPError, Exception) as exc:
                logger.warning("[%s] static GET failed: %s", self.platform, exc)
            if attempt + 1 < retries:
                await self._polite_delay(backoff=attempt + 1)
        return None

    # ---------------------------------------------------------------- JS fetch
    async def _js_fetch(self, url: str) -> Optional[str]:
        """Render page in headless browser using a single shared Semaphore(1) on constrained VMs."""
        if is_browser_fallback_disabled():
            logger.debug("[%s] Skipping headless browser fetch (CI/serverless/disabled env)", self.platform)
            return None

        js_timeout_ms = min(15000, int(self.config.request_timeout * 1000))

        async with browser_session_lock():
            # 1. Try Scrapling StealthyFetcher (1 attempt to prevent stacked Chromium OOM/leaks)
            try:
                from scrapling import StealthyFetcher
                try:
                    response = await StealthyFetcher.async_fetch(
                        url,
                        headless=self.config.headless,
                        network_idle=True,
                        timeout=js_timeout_ms,
                    )
                    if response.status == 200:
                        body_html = getattr(response, "html_content", "") or (
                            response.body.decode("utf-8", errors="ignore")
                            if hasattr(response, "body")
                            else ""
                        )
                        if body_html and self._is_bot_challenge(body_html, self.platform):
                            logger.warning("[%s] StealthyFetcher hit bot challenge; skipping Playwright fallback", self.platform)
                            return None
                        if body_html and len(body_html) > 5000:
                            return body_html
                except Exception as exc:
                    logger.debug("[%s] scrapling stealth fetch error: %s", self.platform, exc)
            except (ImportError, AttributeError):
                pass

            # 2. Single Playwright fallback with guaranteed browser/context teardown
            stealth = None
            try:
                from playwright_stealth import Stealth
                stealth = Stealth()
            except Exception as exc:  # playwright-stealth missing or incompatible
                logger.info("playwright-stealth unavailable (%s); continuing without it", exc)

            try:
                from playwright.async_api import async_playwright

                async with async_playwright() as p:
                    browser = await launch_chromium(p, headless=self.config.headless)
                    context = None
                    try:
                        loc = self.config.get_location()
                        context = await browser.new_context(
                            user_agent=self._random_user_agent(),
                            locale="en-IN",
                            timezone_id="Asia/Kolkata",
                            viewport={"width": 1366, "height": 900},
                            geolocation={"latitude": loc["lat"], "longitude": loc["lon"]},
                            permissions=["geolocation"],
                        )

                        pincode = loc.get("pincode", "560103")
                        lat_str = str(loc["lat"])
                        lon_str = str(loc["lon"])
                        try:
                            await context.add_cookies([
                                {"name": "_bb_pincode", "value": pincode, "domain": ".bigbasket.com", "path": "/"},
                                {"name": "_bb_cid", "value": "1", "domain": ".bigbasket.com", "path": "/"},
                                {"name": "lat", "value": lat_str, "domain": ".blinkit.com", "path": "/"},
                                {"name": "lon", "value": lon_str, "domain": ".blinkit.com", "path": "/"},
                                {"name": "location_pincode", "value": pincode, "domain": ".blinkit.com", "path": "/"},
                                {"name": "user_pincode", "value": pincode, "domain": ".zeptonow.com", "path": "/"},
                            ])
                        except Exception:
                            pass

                        if stealth is not None:
                            try:
                                await stealth.apply_stealth_async(context)
                            except Exception as exc:  # pragma: no cover
                                logger.debug("stealth apply failed: %s", exc)

                        page = await context.new_page()
                        await page.goto(
                            url,
                            wait_until="domcontentloaded",
                            timeout=js_timeout_ms,
                        )
                        await page.wait_for_timeout(self.config.js_wait_milliseconds)
                        await self._wait_for_price(page)
                        content = await page.content()
                        if content and not self._is_bot_challenge(content, self.platform):
                            return content
                    except Exception as exc:
                        logger.warning("[%s] page interaction issue: %s", self.platform, exc)
                    finally:
                        if context is not None:
                            try:
                                await context.close()
                            except Exception:
                                pass
                        try:
                            await browser.close()
                        except Exception:
                            pass
            except Exception as exc:
                logger.warning("[%s] browser launch/use failed: %s", self.platform, exc)
        return None

    async def _wait_for_price(self, page) -> None:
        """Wait (briefly) for the first price selector to render."""
        for selector in self.price_selectors:
            try:
                await page.wait_for_selector(selector, timeout=8000)
                return
            except Exception:
                continue

    # ---------------------------------------------------------------- helpers
    def _random_user_agent(self) -> str:
        return random.choice(self.config.user_agents)

    async def _polite_delay(self, backoff: int = 1) -> None:
        """Sleep a random 2-5s, scaled by retry backoff, to avoid rate limits."""
        import os
        if os.getenv("VERCEL") or os.getenv("AWS_LAMBDA_FUNCTION_NAME"):
            return
        low, high = self.config.min_delay_seconds, self.config.max_delay_seconds
        await asyncio.sleep(random.uniform(low, high) * backoff)


def is_aws_waf_challenge(status_code: int, headers: Any, html: str) -> bool:
    """Detect AWS WAF JavaScript / proof-of-work anti-bot challenge responses."""
    waf_hdr = ""
    if headers is not None and hasattr(headers, "get"):
        waf_hdr = str(headers.get("x-amzn-waf-action", "")).lower()
    if status_code == 202 and waf_hdr == "challenge":
        return True
    lower = (html or "")[:2500].lower()
    return "awswafcookiedomainlist" in lower or "awswafintegration" in lower