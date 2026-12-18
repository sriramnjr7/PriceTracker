"""Casio Store Bhawar (casiostore.bhawar.com) Scraper.

Handles both single product pages and collection-level discount scans
for G-Shock and Casio watches.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import re
import time
import weakref
from typing import Any, List, Optional
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup

from .base import BaseScraper, ScrapeResult

logger = logging.getLogger(__name__)


class CasioScraper(BaseScraper):
    platform: str = "casio"
    prefer_js: bool = False  # Shopify store with clean JSON & HTML endpoints

    title_selectors: tuple[str, ...] = (
        "h1.product__title",
        ".product-title h1",
        "h1",
        ".product__info-container h1",
    )
    price_selectors: tuple[str, ...] = (
        ".price--on-sale .price-item--sale",
        ".price--silent-off .price-item--sale",
        ".price--on-sale .price-item--last",
        ".price__sale .price-item--sale",
        ".price__sale .price-item--last",
        ".price-item--sale",
        ".price__regular .price-item--regular",
        ".price-item--regular",
        ".price .price-item",
        "span.price-item",
    )
    out_of_stock_keywords: tuple[str, ...] = (
        "sold out",
        "out of stock",
        "currently unavailable",
        "unavailable",
    )

    def _get_product_container(self, soup: BeautifulSoup) -> Any:
        """Find the main product container to avoid capturing related/recommended products."""
        return self._scope_product_container(soup)

    @staticmethod
    def _has_available_variant(product: dict[str, Any]) -> bool:
        """Return True unless product has explicit Shopify variants and all are unavailable."""
        variants = product.get("variants") or []
        if not variants:
            return True
        return any(bool(v.get("available", False)) for v in variants)

    def _parse_silent_price_wrap(self, wrap: Any) -> tuple[Optional[float], Optional[float]]:
        """Extract (sale_or_member_price, mrp) from Bhawar's .silent-price-wrap block."""
        if not wrap or self._is_in_non_product_card(wrap):
            return None, None
        txt = wrap.get_text(" ", strip=True)
        all_vals = [
            float(m.replace(",", ""))
            for m in re.findall(r"(?:₹|Rs\.?|INR)\s*([0-9][0-9,]*(?:\.[0-9]+)?)", txt, re.I)
        ]
        all_vals = [v for v in all_vals if v > 0]
        if not all_vals:
            return None, None

        mrp_match = re.search(r"mrp\s*[:\-]?\s*(?:₹|Rs\.?|INR)\s*([0-9][0-9,]*(?:\.[0-9]+)?)", txt, re.I)
        if mrp_match:
            reg_p = float(mrp_match.group(1).replace(",", ""))
            non_mrp = [v for v in all_vals if abs(v - reg_p) > 0.01]
            sale_p = non_mrp[0] if non_mrp else (all_vals[0] if len(all_vals) > 1 else reg_p)
            return sale_p, reg_p

        if len(all_vals) >= 2:
            return min(all_vals), max(all_vals)
        return all_vals[0], None

    def _extract_stock(self, soup: BeautifulSoup) -> bool:
        """Check primary product purchase button/info strictly within hero container (never related carousels)."""
        container = self._get_product_container(soup)

        # 1. Canonical Shopify Product Form submit button inside product container
        btn_selectors = (
            'button[name="add"], .product-form__submit, button[id*="ProductSubmitButton"], '
            'button.product__submit__add, button.product__submit, button[data-main-add-to-cart-btn], .sticky-add-btn'
        )
        for btn in container.select(btn_selectors):
            if self._is_in_non_product_card(btn):
                continue
            is_disabled = btn.has_attr("disabled") or "disabled" in (btn.get("class") or [])
            btn_text = btn.get_text(" ", strip=True).lower()
            if is_disabled or any(kw in btn_text for kw in self.out_of_stock_keywords):
                return False
            if "add to cart" in btn_text or "buy now" in btn_text or btn.get("name") == "add":
                return True

        # 2. Explicit out-of-stock markers inside clean product info container (strip recommendation blocks first)
        prod_info = None
        for sel in (".product__info-container", ".product-single__meta", ".product-single", ".product", 'form[action*="/cart/add"]'):
            cand = container.select_one(sel)
            if cand and not self._is_in_non_product_card(cand):
                prod_info = cand
                break
        prod_info = prod_info or container
        if prod_info:
            clean_texts = [
                el.get_text(" ", strip=True).lower()
                for el in prod_info.find_all(["div", "span", "p", "button"], recursive=True)
                if not self._is_in_non_product_card(el)
            ] if prod_info is soup else [prod_info.get_text(" ", strip=True).lower()]
            joined = " ".join(clean_texts)
            if any(kw in joined for kw in ("sold out", "out of stock", "currently unavailable")):
                return False

        # 3. Fallback to Schema.org JSON-LD availability
        for script in soup.find_all("script", type=lambda t: t and ("ld+json" in t or "json" in t)):
            txt = script.string or script.get_text() or ""
            if "OutOfStock" in txt:
                return False
            if "InStock" in txt:
                return True

        return super()._extract_stock(container) if container is not soup else True

    def _extract_price(self, soup: BeautifulSoup) -> Optional[float]:
        """Extract selling price strictly from hero product container (never related carousel cards)."""
        container = self._get_product_container(soup)

        # 1. Clean .price box inside product container
        price_box = next(
            (pb for pb in container.select(".price") if not self._is_in_non_product_card(pb)),
            None,
        )
        if price_box:
            pb_classes = price_box.get("class") or []
            if "price--on-sale" in pb_classes or "price--silent-off" in pb_classes:
                for sale_el in price_box.select(".price-item--sale, .price-item--last"):
                    if sale_el.name in ("s", "del") or sale_el.find_parent(("s", "del")):
                        continue
                    val = self.clean_price(sale_el.get_text(" ", strip=True))
                    if val is not None and val > 0:
                        return val

            reg_el = price_box.select_one(".price__regular .price-item--regular, .price-item--regular")
            if reg_el:
                val = self.clean_price(reg_el.get_text(" ", strip=True))
                if val is not None and val > 0:
                    return val

        # 2. Bhawar member/corporate silent-price-wrap inside hero container
        for wrap in container.select(".silent-price-wrap"):
            sale_p, reg_p = self._parse_silent_price_wrap(wrap)
            if sale_p and sale_p > 0:
                return sale_p
            if reg_p and reg_p > 0:
                return reg_p

        # 3. Fallback through price_selectors strictly scoped out of related/card containers
        for selector in self.price_selectors:
            for node in container.select(selector):
                if self._is_in_non_product_card(node) or node.name in ("s", "del") or node.find_parent(("s", "del")):
                    continue
                val = self.clean_price(node.get_text(" ", strip=True))
                if val is not None and val > 0:
                    return val

        return super()._extract_price(container)

    _auth_client: Optional[httpx.AsyncClient] = None
    _loop_auth_clients: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient]" = weakref.WeakKeyDictionary()
    _loop_auth_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = weakref.WeakKeyDictionary()
    _rate_limited_until: float = 0.0
    _silent_probe_cache: dict[str, tuple[float, Optional[dict[str, Any]]]] = {}
    _MAX_SILENT_PROBES_PER_SCAN: int = 20
    _SILENT_MISS_TTL_SECS: float = 900.0
    _SILENT_HIT_TTL_SECS: float = 120.0

    @classmethod
    def is_rate_limited(cls) -> bool:
        return time.monotonic() < cls._rate_limited_until

    @classmethod
    def mark_rate_limited(cls, retry_after_seconds: int = 180) -> None:
        cooldown = min(600, max(180, int(retry_after_seconds)))
        cls._rate_limited_until = max(cls._rate_limited_until, time.monotonic() + cooldown)

    @classmethod
    def _get_auth_lock(cls) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        lock = cls._loop_auth_locks.get(loop)
        if lock is None:
            lock = asyncio.Lock()
            cls._loop_auth_locks[loop] = lock
        return lock

    async def _get_authenticated_client(self) -> httpx.AsyncClient:
        """Maintain one shared authenticated session per event loop on casiostore.bhawar.com."""
        if self._auth_client is not None and not self._auth_client.is_closed:
            return self._auth_client

        loop = asyncio.get_running_loop()
        shared = self._loop_auth_clients.get(loop)
        if shared is not None and not shared.is_closed:
            self._auth_client = shared
            return shared

        async with self._get_auth_lock():
            shared = self._loop_auth_clients.get(loop)
            if shared is not None and not shared.is_closed:
                self._auth_client = shared
                return shared

            email = getattr(self.config, "casio_bhawar_email", "") or os.getenv("CASIO_BHAWAR_EMAIL", "")
            password = getattr(self.config, "casio_bhawar_password", "") or os.getenv("CASIO_BHAWAR_PASSWORD", "")

            headers = {
                "User-Agent": self._random_user_agent(),
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-IN,en;q=0.9",
            }
            client = httpx.AsyncClient(
                follow_redirects=True, timeout=self.config.request_timeout, headers=headers
            )

            if email and password and not self.is_rate_limited():
                try:
                    r_login = await client.get("https://casiostore.bhawar.com/account/login")
                    if r_login.status_code == 429:
                        self.mark_rate_limited(int(r_login.headers.get("Retry-After", "120")))
                    else:
                        post_data = {
                            "form_type": "customer_login",
                            "utf8": "✓",
                            "customer[email]": email,
                            "customer[password]": password,
                        }
                        soup = BeautifulSoup(r_login.text, "html.parser")
                        form = soup.select_one("form[action*='/account/login']")
                        if form:
                            for hidden in form.select("input[type='hidden']"):
                                name = hidden.get("name")
                                val = hidden.get("value", "")
                                if name:
                                    post_data[name] = val

                        r_post = await client.post("https://casiostore.bhawar.com/account/login", data=post_data)
                        if r_post.status_code == 429:
                            self.mark_rate_limited(int(r_post.headers.get("Retry-After", "120")))
                        elif "/account" in str(r_post.url) or "logout" in r_post.text.lower():
                            logger.info("[casio] Persistent member session active for %s", email)
                        else:
                            logger.warning("[casio] Member login returned status %s (%s)", r_post.status_code, r_post.url)
                except Exception as exc:
                    logger.warning("[casio] Member authentication error: %s", exc)

            self._auth_client = client
            self._loop_auth_clients[loop] = client
            return self._auth_client

    async def close(self) -> None:
        """Close authenticated client if open."""
        if self._auth_client and not self._auth_client.is_closed:
            await self._auth_client.aclose()
            self._auth_client = None

    async def _safe_get(
        self,
        client: httpx.AsyncClient,
        url: str,
        headers: Optional[dict[str, str]] = None,
        max_retries: int = 3,
    ) -> Optional[httpx.Response]:
        """Safely fetch a URL, backing off globally on HTTP 429 instead of blocking loops."""
        if self.is_rate_limited():
            return None
        for attempt in range(max_retries):
            try:
                r = await client.get(url, headers=headers)
                if r.status_code == 429:
                    try:
                        retry_after = int(r.headers.get("Retry-After", "60"))
                    except ValueError:
                        retry_after = 60
                    self.mark_rate_limited(retry_after)
                    logger.warning(
                        "[casio] 429 Too Many Requests on %s. Engaging %ds global cooldown.",
                        url,
                        min(300, max(30, retry_after)),
                    )
                    return None
                return r
            except Exception as exc:
                logger.debug("[casio] request error on %s: %s", url, exc)
                if attempt + 1 < max_retries:
                    await asyncio.sleep(1.0)
        return None

    async def scrape(self, url: str) -> ScrapeResult:
        """Fetch and parse a Casio product or collection page."""
        parsed = urlparse(url)
        path = parsed.path.lower()

        # Handle collection URLs
        if "/collections/" in path and "/products/" not in path:
            return await self.scrape_collection(url)

        # Handle single product URLs
        return await self.scrape_product(url)

    async def scrape_product(self, url: str) -> ScrapeResult:
        """Scrape an individual product page using authenticated session for member pricing."""
        handle_match = re.search(r"/products/([a-zA-Z0-9_-]+)", url)
        handle = handle_match.group(1) if handle_match else "casio-watch"
        fallback_title = handle.replace("-", " ").title()

        if self.is_rate_limited():
            return ScrapeResult(
                title=fallback_title,
                price=None,
                in_stock=False,
                platform=self.platform,
                url=url,
            )

        client = await self._get_authenticated_client()

        for attempt in range(self.config.retries):
            try:
                response = await client.get(url)
                if response.status_code == 429:
                    try:
                        retry_after = int(response.headers.get("Retry-After", "60"))
                    except ValueError:
                        retry_after = 60
                    self.mark_rate_limited(retry_after)
                    logger.warning("[casio] 429 Too Many Requests on %s; entering %ds cooldown", url, min(300, max(30, retry_after)))
                    break

                final_path = urlparse(str(response.url)).path.lower()
                # If redirected to homepage or 404, product is not listed / out of stock
                if response.status_code == 404 or "/products/" not in final_path:
                    logger.info("[casio] Product %s is unlisted/redirected (%s)", handle, response.url)
                    return ScrapeResult(
                        title=fallback_title,
                        price=None,
                        in_stock=False,
                        platform=self.platform,
                        url=url,
                    )

                if response.status_code == 200:
                    result = self.parse(response.text, str(response.url))
                    if result.title or result.price:
                        fam, formatted_title = self._classify_casio_watch(result.title or fallback_title, handle=handle)
                        result.title = formatted_title

                        # Authoritative stock verification via Shopify's .js endpoint
                        if result.in_stock and handle:
                            try:
                                js_url = f"https://casiostore.bhawar.com/products/{handle}.js"
                                r_js = await client.get(js_url)
                                if r_js.status_code == 200:
                                    js_data = r_js.json()
                                    is_avail = bool(js_data.get("available", False))
                                    has_avail_variant = any(
                                        bool(v.get("available", False))
                                        for v in js_data.get("variants", [])
                                    )
                                    if not is_avail and not has_avail_variant:
                                        logger.info(
                                            "[casio] Shopify .js reports %s is sold out; overriding in_stock=False",
                                            handle,
                                        )
                                        result.in_stock = False
                                    else:
                                        if result.price is None or result.price <= 0:
                                            avail_variants = [v for v in js_data.get("variants", []) if v.get("available")]
                                            target_v = avail_variants[0] if avail_variants else (js_data.get("variants", [{}])[0] if js_data.get("variants") else {})
                                            raw_p = target_v.get("price") or js_data.get("price")
                                            if raw_p:
                                                canonical_p = float(raw_p) / 100.0 if float(raw_p) > 10000 else float(raw_p)
                                                if canonical_p > 0:
                                                    result.price = canonical_p
                            except Exception as js_err:
                                logger.debug("[casio] Shopify .js check error for %s: %s", handle, js_err)

                        return result

            except Exception as exc:
                logger.warning("[casio] fetch attempt %s failed: %s", attempt + 1, exc)
            if attempt + 1 < self.config.retries:
                await self._polite_delay(backoff=attempt + 1)

        # If all retries fail, return unlisted/unavailable state
        return ScrapeResult(
            title=fallback_title,
            price=None,
            in_stock=False,
            platform=self.platform,
            url=url,
        )

    async def _search_suggest(self, query: str) -> Optional[ScrapeResult]:
        """Query Shopify search suggestions for matching product with strict model validation."""
        search_query = query.replace("casio-", "").replace("-watch", "").replace("-", " ").strip()
        search_url = f"https://casiostore.bhawar.com/search/suggest.json?q={search_query}&resources[type]=product"

        # Extract specific watch series number (e.g. 300 from gbd-300, 2100 from ga-2100)
        series_nums = re.findall(r"\b\d{3,4}\b", query)
        model_prefixes = re.findall(r"[a-zA-Z]{2,4}[- ]?\d{3,4}", query)

        try:
            async with httpx.AsyncClient(timeout=10) as client:
                r = await client.get(search_url, headers={"User-Agent": self._random_user_agent()})
                if r.status_code == 200:
                    data = r.json()
                    products = data.get("resources", {}).get("results", {}).get("products", [])
                    for p in products:
                        p_title = p.get("title", "").lower()
                        p_url = p.get("url", "").split("?")[0].lower()
                        p_combined = f"{p_title} {p_url}"

                        # Strict model validation: Must match the series number (e.g. "300")
                        if series_nums:
                            if not all(num in p_combined for num in series_nums):
                                continue

                        # If full prefix pattern like "gbd-300" exists, ensure prefix matches
                        if model_prefixes:
                            clean_prefix = re.sub(r"[- ]", "", model_prefixes[0].lower())
                            clean_combined = re.sub(r"[- ]", "", p_combined)
                            if clean_prefix not in clean_combined:
                                continue

                        price = float(p.get("price", 0)) if p.get("price") else None
                        return ScrapeResult(
                            title=p.get("title", query),
                            price=price,
                            in_stock=p.get("available", True),
                            platform=self.platform,
                            url=f"https://casiostore.bhawar.com{p.get('url')}",
                        )
        except Exception as exc:
            logger.debug("[casio] search suggest error: %s", exc)
        return None


    async def scrape_collection(self, url: str) -> ScrapeResult:
        """Scrape collection page and find best available deal."""
        parsed = urlparse(url)
        match = re.search(r"/collections/([^/?]+)", parsed.path)
        collection_handle = match.group(1) if match else "casio"
        category_name = collection_handle.replace("-", " ").title()

        deals = await self.scan_collection_deals(collection_handle)
        if deals:
            best_deal = max(deals, key=lambda d: d.get("discount_percent", 0))
            return ScrapeResult(
                title=f"[Category: {category_name}] Best: {best_deal['title']} ({best_deal['discount_percent']:.0f}% OFF)",
                price=best_deal["price"],
                in_stock=True,
                platform=self.platform,
                url=best_deal["url"],
            )

        return ScrapeResult(
            title=f"[Category: {category_name}] (0 active deals currently)",
            price=None,
            in_stock=False,
            platform=self.platform,
            url=url,
        )

    def _classify_casio_watch(
        self, raw_title: str, tags: Optional[List[str]] = None, handle: str = ""
    ) -> tuple[str, str]:
        """Classify a Casio model into its family and generate a normalized brand title."""
        tags = [t.lower() for t in (tags or [])]
        clean_title = raw_title.strip()
        upper_title = clean_title.upper()
        handle_upper = handle.upper()

        # G-Shock patterns (model code prefixes & tags)
        gshock_prefixes = (
            "DW-", "GA-", "GMA-", "GD-", "GBD-", "GBX-", "GM-", "GMD-", "GMW-",
            "GW-", "GWG-", "GST-", "MTG-", "MRG-", "GG-", "GR-", "GLX-", "GCW-",
            "DW", "GA", "GD", "GMA", "GBD", "GM", "GW"
        )
        is_gshock = (
            any(upper_title.startswith(p) for p in gshock_prefixes)
            or any(k in upper_title for k in ["G-SHOCK", "GSHOCK", "BABY-G"])
            or any(k in tags for k in ["g-shock", "gshock", "resin", "master of g", "g-steel", "g-squad"])
            or any(handle_upper.startswith(p) for p in gshock_prefixes)
            or "g-shock" in handle.lower()
        )

        # Edifice patterns
        edifice_prefixes = (
            "EF-", "EFR-", "EFB-", "EFV-", "ECB-", "EQB-", "EQS-", "EFS-", "ERA-", "EMA-",
            "EF", "EFR", "EFB", "EFV", "ECB", "EQB", "EQS"
        )
        is_edifice = (
            any(upper_title.startswith(p) for p in edifice_prefixes)
            or "EDIFICE" in upper_title
            or any(k in tags for k in ["edifice", "10_motorsports"])
            or any(handle_upper.startswith(p) for p in edifice_prefixes)
            or "edifice" in handle.lower()
        )

        # Vintage patterns
        vintage_prefixes = ("A1", "A158", "A168", "A1000", "A700", "AQ-", "B6", "DBC-", "CA-")
        is_vintage = (
            any(upper_title.startswith(p) for p in vintage_prefixes)
            or "VINTAGE" in upper_title
            or any(k in tags for k in ["vintage", "a-1000"])
            or "vintage" in handle.lower()
        )

        if is_gshock:
            family = "G-Shock"
            if not re.search(r"\bg[- ]?shock\b", clean_title, re.I):
                formatted_title = f"Casio G-Shock {clean_title}"
            elif not clean_title.lower().startswith("casio"):
                formatted_title = f"Casio {clean_title}"
            else:
                formatted_title = clean_title
        elif is_edifice:
            family = "Edifice"
            if "edifice" not in clean_title.lower():
                formatted_title = f"Casio Edifice {clean_title}"
            elif not clean_title.lower().startswith("casio"):
                formatted_title = f"Casio {clean_title}"
            else:
                formatted_title = clean_title
        elif is_vintage:
            family = "Vintage"
            if not clean_title.lower().startswith("casio"):
                formatted_title = f"Casio Vintage {clean_title}"
            else:
                formatted_title = clean_title
        else:
            family = "Casio"
            if not clean_title.lower().startswith("casio"):
                formatted_title = f"Casio {clean_title}"
            else:
                formatted_title = clean_title

        return family, formatted_title

    def _best_variant_json_deal(
        self,
        product: dict[str, Any],
        product_url: str,
        min_discount: float,
    ) -> Optional[dict[str, Any]]:
        """Return best available JSON variant discount dict for a Bhawar Shopify product, or None."""
        tags = product.get("tags", [])
        handle = product.get("handle", "")
        fam, title = self._classify_casio_watch(product.get("title", ""), tags, handle)
        best: Optional[dict[str, Any]] = None

        for v in product.get("variants", []):
            if not bool(v.get("available", False)):
                continue
            price = float(v.get("price", 0))
            compare_at = float(v.get("compare_at_price") or price)
            if price > 0 and compare_at > price:
                disc = round(((compare_at - price) / compare_at * 100.0), 1)
                if disc >= min_discount and (best is None or disc > best["discount_percent"]):
                    best = {
                        "title": title,
                        "price": price,
                        "mrp": compare_at,
                        "discount_percent": disc,
                        "in_stock": True,
                        "url": product_url,
                        "family": fam,
                        "is_silent_sale": False,
                    }
        return best

    def _extract_silent_sale_deal(
        self,
        html: str,
        product: dict[str, Any],
        product_url: str,
        min_discount: float,
    ) -> Optional[dict[str, Any]]:
        """Extract a verified member/silent discount strictly from the primary product container."""
        if not self._has_available_variant(product):
            return None

        soup = BeautifulSoup(html, "html.parser")
        if not self._extract_stock(soup):
            return None

        container = self._get_product_container(soup)
        sale_p: Optional[float] = None
        reg_p: Optional[float] = None

        # 1. Primary Bhawar member block (.silent-price-wrap)
        for wrap in container.select(".silent-price-wrap"):
            if self._is_in_non_product_card(wrap):
                continue
            sale_p, reg_p = self._parse_silent_price_wrap(wrap)
            if sale_p is not None:
                break

        # 2. Primary Shopify price block — require explicit sale/silent modifier class
        price_box = next(
            (pb for pb in container.select(".price") if not self._is_in_non_product_card(pb)),
            None,
        )
        if sale_p is None and price_box is not None:
            pb_classes = set(price_box.get("class") or [])
            if "price--on-sale" in pb_classes or "price--silent-off" in pb_classes:
                for el in price_box.select(".price-item--sale, .price-item--last"):
                    if el.name in ("s", "del") or el.find_parent(("s", "del")):
                        continue
                    v = self.clean_price(el.get_text(" ", strip=True))
                    if v and v > 0:
                        sale_p = v
                        break
                for el in price_box.select("s.price-item--regular, del.price-item--regular, .price__regular .price-item--regular, .price-item--regular"):
                    v = self.clean_price(el.get_text(" ", strip=True))
                    if v and v > 0:
                        reg_p = v
                        break

        # 3. Minimal HTML fallback only when neither .silent-price-wrap nor .price box exists in container
        if sale_p is None and price_box is None:
            for el in container.select(".price-item--sale, .price-item--last"):
                if self._is_in_non_product_card(el) or el.name in ("s", "del") or el.find_parent(("s", "del")):
                    continue
                v = self.clean_price(el.get_text(" ", strip=True))
                if v and v > 0:
                    sale_p = v
                    break
            for el in container.select("s.price-item--regular, del.price-item--regular, .price-item--regular"):
                if self._is_in_non_product_card(el):
                    continue
                v = self.clean_price(el.get_text(" ", strip=True))
                if v and v > 0:
                    reg_p = v
                    break

        # Strictly require an observed regular MRP > sale price on the hero product itself.
        if not (sale_p and reg_p and reg_p > sale_p > 0):
            return None

        disc = round(((reg_p - sale_p) / reg_p * 100.0), 1)
        if disc < min_discount:
            return None

        tags = product.get("tags", [])
        handle = product.get("handle", "")
        fam, title = self._classify_casio_watch(product.get("title", ""), tags, handle)
        return {
            "title": title,
            "price": sale_p,
            "mrp": reg_p,
            "discount_percent": disc,
            "in_stock": True,
            "url": product_url,
            "family": fam,
            "is_silent_sale": True,
        }

    async def scan_catalog_deals(self, min_discount: float = 0.0) -> List[dict[str, Any]]:
        """Sweep all pages of the Bhawar catalog plus silent-sale/promotional collections."""
        if self.is_rate_limited():
            return []
        deals_map: dict[str, dict[str, Any]] = {}
        probed_silent_urls: set[str] = set()
        silent_probes_used = 0
        use_probe_cache = not bool(os.getenv("PYTEST_CURRENT_TEST"))
        headers = {"User-Agent": self._random_user_agent()}

        async with httpx.AsyncClient(timeout=20) as client:
            auth_client = await self._get_authenticated_client()
            sem = asyncio.Semaphore(2)

            silent_hubs = [
                "silent-sale",
                "silent-sale-products",
                "limited-sale",
                "silentoffer",
                "corporate-discount",
                "top-5-sku",
                "sale-products",
                "raksha-bandhan-special",
                "promotional-watches",
            ]

            async def _verify_silent_prod(p: dict[str, Any]) -> Optional[dict[str, Any]]:
                nonlocal silent_probes_used
                handle = p.get("handle", "")
                if not handle:
                    return None
                product_url = f"https://casiostore.bhawar.com/products/{handle}"
                if product_url in deals_map:
                    return None

                json_deal = self._best_variant_json_deal(p, product_url, min_discount)
                if json_deal:
                    return json_deal

                if product_url in probed_silent_urls or not self._has_available_variant(p):
                    return None

                tags = p.get("tags", [])
                tags_str = " ".join(str(t).lower() for t in tags)
                is_silent_candidate = (
                    any(k in tags_str for k in ("silent", "cobr", "secret", "member"))
                    or "silent" in p.get("title", "").lower()
                )
                if not is_silent_candidate:
                    return None

                probed_silent_urls.add(product_url)
                now_mono = time.monotonic()
                if use_probe_cache and product_url in self._silent_probe_cache:
                    cached_ts, cached_deal = self._silent_probe_cache[product_url]
                    ttl = self._SILENT_HIT_TTL_SECS if cached_deal else self._SILENT_MISS_TTL_SECS
                    if (now_mono - cached_ts) < ttl:
                        if cached_deal and float(cached_deal.get("discount_percent", 0)) >= min_discount:
                            return dict(cached_deal)
                        return None

                if use_probe_cache and silent_probes_used >= self._MAX_SILENT_PROBES_PER_SCAN:
                    return None
                silent_probes_used += 1

                async with sem:
                    if self.is_rate_limited():
                        return None
                    try:
                        await asyncio.sleep(0.35)
                        resp = await self._safe_get(auth_client, product_url)
                        if resp and resp.status_code == 200:
                            found = self._extract_silent_sale_deal(resp.text, p, product_url, 0.0)
                            if use_probe_cache:
                                self._silent_probe_cache[product_url] = (time.monotonic(), dict(found) if found else None)
                            if found and float(found.get("discount_percent", 0)) >= min_discount:
                                return found
                    except Exception as exc:
                        logger.debug("[casio] silent verify error for %s: %s", product_url, exc)
                return None

            # 1. Sweep dedicated silent/promo hubs with bounded chunking to protect 1GB VM memory
            for hub in silent_hubs:
                if self.is_rate_limited():
                    return list(deals_map.values())
                try:
                    if not os.getenv("PYTEST_CURRENT_TEST"):
                        await asyncio.sleep(0.35)
                    r = await self._safe_get(
                        client,
                        f"https://casiostore.bhawar.com/collections/{hub}/products.json?limit=250",
                        headers=headers,
                    )
                    if r and r.status_code == 200:
                        prods = r.json().get("products", [])
                        for i in range(0, len(prods), 12):
                            if self.is_rate_limited():
                                break
                            chunk = prods[i : i + 12]
                            verified_deals = await asyncio.gather(*(_verify_silent_prod(p) for p in chunk))
                            for vd in verified_deals:
                                if vd and vd["url"] not in deals_map:
                                    deals_map[vd["url"]] = vd
                except Exception as exc:
                    logger.debug("[casio] silent hub %s error: %s", hub, exc)

            # 2. Sweep remaining category collections (skip hubs already scanned above)
            promo_hubs = [
                "g-shock",
                "edifice-watches",
                "casio-vintage",
                "g-shock-new-collection",
                "casio",
            ]
            for hub in promo_hubs:
                if self.is_rate_limited():
                    return list(deals_map.values())
                try:
                    if not os.getenv("PYTEST_CURRENT_TEST"):
                        await asyncio.sleep(0.35)
                    r = await self._safe_get(
                        client,
                        f"https://casiostore.bhawar.com/collections/{hub}/products.json?limit=250",
                        headers=headers,
                    )
                    if r and r.status_code == 200:
                        prods = r.json().get("products", [])
                        silent_candidates = []
                        for p in prods:
                            handle = p.get("handle", "")
                            product_url = f"https://casiostore.bhawar.com/products/{handle}"
                            if not handle or product_url in deals_map:
                                continue

                            json_deal = self._best_variant_json_deal(p, product_url, min_discount)
                            if json_deal:
                                deals_map[product_url] = json_deal
                                continue

                            if product_url in probed_silent_urls or not self._has_available_variant(p):
                                continue
                            tags_str = " ".join(str(t).lower() for t in p.get("tags", []))
                            if any(k in tags_str for k in ("silent", "cobr", "secret", "member")):
                                if len(silent_candidates) < 3:
                                    silent_candidates.append(p)

                        if silent_candidates:
                            v_deals = await asyncio.gather(*(_verify_silent_prod(p) for p in silent_candidates))
                            for vd in v_deals:
                                if vd and vd["url"] not in deals_map:
                                    deals_map[vd["url"]] = vd
                except Exception as exc:
                    logger.debug("[casio] promo hub %s error: %s", hub, exc)

            # 3. Sweep master catalog across all pages for genuine variant discounts
            page = 1
            max_pages = 8
            while page <= max_pages:
                if self.is_rate_limited():
                    return list(deals_map.values())
                try:
                    if not os.getenv("PYTEST_CURRENT_TEST"):
                        await asyncio.sleep(0.35)
                    r = await self._safe_get(
                        client,
                        f"https://casiostore.bhawar.com/collections/all/products.json?limit=250&page={page}",
                        headers=headers,
                    )
                    if not r or r.status_code != 200:
                        break
                    prods = r.json().get("products", [])
                    if not prods:
                        break
                    silent_candidates = []
                    for p in prods:
                        handle = p.get("handle", "")
                        product_url = f"https://casiostore.bhawar.com/products/{handle}"
                        if not handle or product_url in deals_map:
                            continue

                        json_deal = self._best_variant_json_deal(p, product_url, min_discount)
                        if json_deal:
                            deals_map[product_url] = json_deal
                            continue

                        if product_url in probed_silent_urls or not self._has_available_variant(p):
                            continue
                        tags_str = " ".join(str(t).lower() for t in p.get("tags", []))
                        if any(k in tags_str for k in ("silent", "cobr", "secret", "member")):
                            if len(silent_candidates) < 3:
                                silent_candidates.append(p)

                    if silent_candidates:
                        v_deals = await asyncio.gather(*(_verify_silent_prod(p) for p in silent_candidates))
                        for vd in v_deals:
                            if vd and vd["url"] not in deals_map:
                                deals_map[vd["url"]] = vd
                    page += 1
                except Exception as exc:
                    logger.debug("[casio] master catalog page %s scan error: %s", page, exc)
                    break

        return list(deals_map.values())

    async def scan_collection_deals(
        self, collection_handle: str = "g-shock", min_discount: float = 0.0
    ) -> List[dict[str, Any]]:
        """Fetch all products in a collection via paginated JSON with automatic 429 backoff."""
        if self.is_rate_limited():
            return []
        deals_map: dict[str, dict[str, Any]] = {}
        headers = {
            "User-Agent": self._random_user_agent(),
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-IN,en;q=0.9",
        }

        page = 1
        max_pages = 1
        try:
            async with httpx.AsyncClient(timeout=10, follow_redirects=True) as client:
                while page <= max_pages:
                    json_url = f"https://casiostore.bhawar.com/collections/{collection_handle}/products.json?limit=250&page={page}"
                    r = await self._safe_get(client, json_url, headers=headers)
                    if not r or r.status_code != 200:
                        break

                    products = r.json().get("products", [])
                    if not products:
                        break

                    silent_candidates = []
                    for p in products:
                        handle = p.get("handle", "")
                        if not handle:
                            continue
                        product_url = f"https://casiostore.bhawar.com/products/{handle}"
                        if product_url in deals_map:
                            continue

                        json_deal = self._best_variant_json_deal(p, product_url, min_discount)
                        if json_deal:
                            deals_map[product_url] = json_deal
                            continue

                        if min_discount <= 0.0 and self._has_available_variant(p):
                            tags = p.get("tags", [])
                            family, formatted_title = self._classify_casio_watch(p.get("title", ""), tags, handle)
                            for v in p.get("variants", []):
                                if not bool(v.get("available", False)):
                                    continue
                                price = float(v.get("price", 0))
                                compare_at = float(v.get("compare_at_price") or price)
                                if price > 0:
                                    deals_map[product_url] = {
                                        "title": formatted_title,
                                        "price": price,
                                        "mrp": compare_at,
                                        "discount_percent": 0.0,
                                        "in_stock": True,
                                        "url": product_url,
                                        "family": family,
                                    }
                                    break
                        elif self._has_available_variant(p) and any(
                            k in " ".join(str(t).lower() for t in p.get("tags", []))
                            for k in ("silent", "cobr", "secret", "member")
                        ):
                            silent_candidates.append(p)

                    if silent_candidates:
                        top_candidates = silent_candidates[:3]
                        try:
                            auth_client = await asyncio.wait_for(self._get_authenticated_client(), timeout=5.0)
                            sem = asyncio.Semaphore(2)

                            async def _verify_cand(cand: dict[str, Any]) -> Optional[dict[str, Any]]:
                                h = cand.get("handle", "")
                                p_url = f"https://casiostore.bhawar.com/products/{h}"
                                async with sem:
                                    try:
                                        r_prod = await asyncio.wait_for(self._safe_get(auth_client, p_url), timeout=4.0)
                                        if r_prod and r_prod.status_code == 200:
                                            return self._extract_silent_sale_deal(r_prod.text, cand, p_url, min_discount)
                                    except Exception as exc:
                                        logger.debug("[casio] silent verify error for %s: %s", p_url, exc)
                                return None

                            v_deals = await asyncio.gather(*(_verify_cand(c) for c in top_candidates))
                            for vd in v_deals:
                                if vd and vd["url"] not in deals_map:
                                    deals_map[vd["url"]] = vd
                        except Exception as auth_exc:
                            logger.debug("[casio] silent candidate auth probe skipped: %s", auth_exc)

                    page += 1
        except Exception as exc:
            logger.warning("[casio] collection JSON scan failed: %s", exc)

        return list(deals_map.values())
