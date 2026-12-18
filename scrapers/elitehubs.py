"""EliteHubs (elitehubs.com) PC Components & Hardware Scraper.

Handles single product tracking for PC hardware, SSDs, GPUs, and peripherals
via Shopify's high-speed client-side JSON/JS APIs and HTML fallback.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any, Optional
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup

from .base import BaseScraper, ScrapeError, ScrapeResult

try:
    from curl_cffi import requests as cffi_requests  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover
    cffi_requests = None

logger = logging.getLogger(__name__)


class EliteHubsScraper(BaseScraper):
    platform: str = "elitehubs"
    prefer_js: bool = False
    _rate_limited_until: float = 0.0

    @classmethod
    def _record_rate_limit(cls, headers: Any) -> None:
        raw_retry = headers.get("Retry-After", "180") if headers is not None and hasattr(headers, "get") else "180"
        try:
            retry_after = int(raw_retry)
        except ValueError:
            retry_after = 180
        cls._rate_limited_until = max(cls._rate_limited_until, time.monotonic() + min(600, max(120, retry_after)))

    title_selectors: tuple[str, ...] = (
        "h1.product-meta__title",
        "h1.product__title",
        ".product-title h1",
        "h1",
    )
    price_selectors: tuple[str, ...] = (
        ".price-list .price--highlight",
        ".price-list .price",
        ".price--sale",
        ".product-form__info-item .price",
        ".price .money",
        "span.price",
    )
    out_of_stock_keywords: tuple[str, ...] = (
        "sold out",
        "out of stock",
        "currently unavailable",
        "unavailable",
    )

    async def _fetch_shopify_json(self, endpoint_url: str) -> Optional[dict[str, Any]]:
        """Fetch a Shopify JSON/.js endpoint using Chrome TLS impersonation first to avoid 429 blocks."""
        headers = {
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Accept-Language": "en-IN,en;q=0.9",
        }
        if cffi_requests is not None:
            try:
                resp = await asyncio.to_thread(
                    cffi_requests.get,
                    endpoint_url,
                    impersonate="chrome124",
                    headers=headers,
                    timeout=10.0,
                    allow_redirects=True,
                )
                if resp.status_code == 429:
                    self._record_rate_limit(resp.headers)
                    raise ScrapeError(f"elitehubs: rate limited (HTTP 429) on {endpoint_url}")
                if resp.status_code == 200 and resp.text:
                    return json.loads(resp.text)
                return None
            except ScrapeError:
                raise
            except Exception as exc:
                logger.debug("[elitehubs] curl_cffi failed for %s: %s; trying httpx", endpoint_url, exc)

        async with httpx.AsyncClient(
            follow_redirects=True,
            timeout=8.0,
            headers={"User-Agent": self._random_user_agent(), **headers},
        ) as client:
            r = await client.get(endpoint_url)
            if r.status_code == 429:
                self._record_rate_limit(r.headers)
                raise ScrapeError(f"elitehubs: rate limited (HTTP 429) on {endpoint_url}")
            if r.status_code == 200:
                return r.json()
        return None

    async def scrape(self, url: str) -> ScrapeResult:
        """Fetch and parse an EliteHubs product page."""
        if time.monotonic() < self._rate_limited_until:
            raise ScrapeError(f"elitehubs: in HTTP 429 cooldown for {url}")

        clean_url = url.split("?")[0].rstrip("/")
        handle_match = re.search(r"/products/([a-zA-Z0-9_-]+)", clean_url)
        handle = handle_match.group(1) if handle_match else ""
        fallback_title = handle.replace("-", " ").title() if handle else "EliteHubs Product"

        # 1. Try Shopify's authoritative .js endpoint
        if handle:
            js_url = f"https://elitehubs.com/products/{handle}.js"
            try:
                data = await self._fetch_shopify_json(js_url)
                if isinstance(data, dict):
                    title = data.get("title") or fallback_title
                    is_avail = bool(data.get("available", False))
                    variants = data.get("variants", [])
                    has_avail_variant = any(bool(v.get("available", False)) for v in variants)
                    in_stock = is_avail or has_avail_variant

                    raw_price = data.get("price")
                    if raw_price is None and variants:
                        raw_price = variants[0].get("price")
                    price = (float(raw_price) / 100.0) if raw_price is not None else None

                    return ScrapeResult(
                        title=title,
                        price=price if in_stock else None,
                        in_stock=in_stock,
                        platform=self.platform,
                        url=clean_url,
                    )
            except ScrapeError:
                raise
            except Exception as exc:
                logger.debug("[elitehubs] .js endpoint failed: %s; falling back to .json/HTML", exc)

        # 2. Try .json endpoint fallback
        if handle:
            json_url = f"https://elitehubs.com/products/{handle}.json"
            try:
                payload = await self._fetch_shopify_json(json_url)
                prod = payload.get("product", {}) if isinstance(payload, dict) else {}
                if prod:
                    title = prod.get("title") or fallback_title
                    variants = prod.get("variants", [])
                    in_stock = any(bool(v.get("available", False)) for v in variants) if variants else False
                    price = float(variants[0]["price"]) if variants and variants[0].get("price") else None
                    return ScrapeResult(
                        title=title,
                        price=price if in_stock else None,
                        in_stock=in_stock,
                        platform=self.platform,
                        url=clean_url,
                    )
            except ScrapeError:
                raise
            except Exception as exc:
                logger.debug("[elitehubs] .json endpoint failed: %s; falling back to HTML", exc)

        # 3. HTML scrape fallback via BaseScraper
        html = await self._static_fetch(clean_url)
        if html:
            res = self.parse(html, clean_url)
            if not res.title:
                res.title = fallback_title
            return res

        return ScrapeResult(
            title=fallback_title,
            price=None,
            in_stock=False,
            platform=self.platform,
            url=clean_url,
        )
