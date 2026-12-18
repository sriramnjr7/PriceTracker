"""Swiggy Instamart Quick-Commerce scraper.

Extracts product title, selling price, MRP, and multi-pincode stock availability
from Swiggy Instamart (instamart.in / swiggy.com) using stateless SSR JSON extraction.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from typing import Any, Optional
from urllib.parse import parse_qs, quote, urlparse

from bs4 import BeautifulSoup
from .base import BaseScraper, ScrapeError, ScrapeResult, is_aws_waf_challenge

try:
    from curl_cffi import requests as cffi_requests  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover
    cffi_requests = None

logger = logging.getLogger(__name__)


def _parse_money_value(val: Any) -> Optional[float]:
    """Convert Instamart protobuf-style Money dicts or scalars into INR float."""
    if isinstance(val, (int, float)):
        return float(val) if float(val) > 0 else None
    if isinstance(val, str):
        cleaned = re.sub(r"[^0-9.]", "", val)
        try:
            num = float(cleaned)
            return num if num > 0 else None
        except ValueError:
            return None
    if isinstance(val, dict):
        units = val.get("units")
        nanos = val.get("nanos", 0) or 0
        if units is None:
            return None
        try:
            total = float(units) + float(nanos) / 1e9
            return round(total, 2) if total > 0 else None
        except (TypeError, ValueError):
            return None
    return None


class InstamartScraper(BaseScraper):
    platform = "instamart"
    prefer_js = False

    title_selectors = (
        "h1[data-testid='item-name']",
        "h1[class*='item-name']",
        "h1[class*='ItemName']",
        "h1",
        "h2",
    )

    price_selectors = (
        "span[data-testid='item-price']",
        "div[data-testid='item-price']",
        "[class*='item-price']",
        "[class*='ItemPrice']",
        "[class*='Price']",
    )

    out_of_stock_keywords = (
        "out of stock",
        "currently unavailable",
        "item unavailable",
    )

    @staticmethod
    def _extract_initial_state(html: str) -> Optional[dict[str, Any]]:
        """Extract window.___INITIAL_STATE___ JSON object from Instamart SSR HTML."""
        if "___INITIAL_STATE___" not in html:
            return None
        soup = BeautifulSoup(html, "html.parser")
        decoder = json.JSONDecoder()
        for script in soup.find_all("script"):
            txt = script.string or script.get_text() or ""
            if "___INITIAL_STATE___" not in txt:
                continue
            m = re.search(r"window\.___INITIAL_STATE___\s*=\s*(\{.*)", txt, re.S)
            if not m:
                continue
            raw_json = m.group(1).strip()
            try:
                data, _ = decoder.raw_decode(raw_json)
                if isinstance(data, dict):
                    return data
            except Exception:
                continue
        return None

    @staticmethod
    def _extract_state_details(state: dict[str, Any]) -> Optional[dict[str, Any]]:
        """Parse title, best variation price, stock, and store status from INITIAL_STATE."""
        product_v2 = state.get("productV2") or {}
        if not isinstance(product_v2, dict) or product_v2.get("inError"):
            return None

        item_data = product_v2.get("itemData")
        if not isinstance(item_data, dict) or not item_data:
            return None

        store_details = state.get("storeDetailsV2") or {}
        primary_store = store_details.get("primaryStore") or {}
        orderability = primary_store.get("orderabilityDetails") or {}
        svc_status = str(orderability.get("serviceabilityStatus") or "")
        serviceable = svc_status != "SERVICEABILITY_STATUS_NON_SERVICEABLE"

        title = str(item_data.get("displayName") or item_data.get("name") or "").strip()
        is_avail = bool(item_data.get("isAvail", True))
        item_in_stock = bool(item_data.get("inStock", False))

        variations = item_data.get("variations") or []
        parsed_vars: list[dict[str, Any]] = []
        for var in variations:
            if not isinstance(var, dict):
                continue
            var_title = str(var.get("displayName") or title or "").strip()
            price_dict = var.get("price") or {}
            price_val = None
            for key in ("offerPrice", "salePrice", "storePrice", "mrp"):
                price_val = _parse_money_value(price_dict.get(key))
                if price_val is not None:
                    break
            inv = var.get("inventory") or {}
            var_in_stock = inv.get("inStock")
            effective_stock = bool(
                serviceable
                and is_avail
                and (bool(var_in_stock) if var_in_stock is not None else item_in_stock)
            )
            parsed_vars.append({
                "title": var_title,
                "price": price_val,
                "in_stock": effective_stock,
            })

        chosen = None
        in_stock_vars = [v for v in parsed_vars if v["in_stock"]]
        if in_stock_vars:
            chosen = min(in_stock_vars, key=lambda v: v["price"] if v["price"] is not None else float("inf"))
        elif parsed_vars:
            chosen = min(parsed_vars, key=lambda v: v["price"] if v["price"] is not None else float("inf"))

        if not chosen:
            return None

        return {
            "title": chosen["title"] or title or "Tracked Product (Instamart)",
            "price": chosen["price"],
            "in_stock": chosen["in_stock"],
            "store_id": store_details.get("storeId"),
            "serviceable": serviceable,
        }

    def parse(self, html: str, url: str) -> ScrapeResult:
        """Parse Instamart SSR state first, then legacy __NEXT_DATA__, then DOM."""
        state = self._extract_initial_state(html)
        if state:
            details = self._extract_state_details(state)
            if details and (details["price"] is not None or not details["in_stock"]):
                return ScrapeResult(
                    title=details["title"],
                    price=details["price"],
                    in_stock=details["in_stock"],
                    platform=self.platform,
                    url=url,
                )

        soup = BeautifulSoup(html, "html.parser")

        # Legacy __NEXT_DATA__ JSON fallback
        next_data_el = soup.find("script", id="__NEXT_DATA__")
        if next_data_el and next_data_el.string:
            try:
                data = json.loads(next_data_el.string)
                page_props = data.get("props", {}).get("pageProps", {})
                item = page_props.get("item") or page_props.get("productDetails", {})
                if item:
                    title = item.get("name") or item.get("display_name")
                    price_info = item.get("price", {})
                    price = price_info.get("offer_price") or price_info.get("store_price") or price_info.get("mrp")
                    if not price and isinstance(price_info, (int, float)):
                        price = price_info
                    if price and price > 1000:
                        price = price / 100.0
                    available = item.get("in_stock", True)
                    if title and price:
                        return ScrapeResult(
                            title=title,
                            price=float(price),
                            in_stock=available,
                            platform=self.platform,
                            url=url,
                        )
            except Exception:
                pass

        res = super().parse(html, url)
        if not res.title or res.title.strip().lower() == "instamart":
            match = re.search(r"/item/([^/?#]+)", url)
            if match:
                slug = match.group(1)
                if not re.match(r"^[A-Z0-9]{8,12}$", slug, re.IGNORECASE):
                    res.title = slug.replace("-", " ").title()
        return res

    def _resolve_target_pincodes(self, url: str) -> list[str]:
        """Resolve delivery pincodes from optional #pincodes= / ?pincodes= or config."""
        parsed = urlparse(url)
        raw_pins: list[str] = []
        for source in (parsed.fragment, parsed.query):
            if "pincodes=" in source:
                qs = parse_qs(source)
                for val in qs.get("pincodes", []):
                    raw_pins.extend(p.strip() for p in val.split(",") if p.strip())

        if not raw_pins:
            raw_pins = (
                self.config.get_quick_commerce_pincodes()
                if hasattr(self.config, "get_quick_commerce_pincodes")
                else [self.config.default_pincode, self.config.backup_pincode]
            )

        deduped: list[str] = []
        for pin in raw_pins:
            clean = str(pin).strip()
            if clean and clean not in deduped:
                deduped.append(clean)
        return deduped or ["560103"]

    def _build_location_cookies(self, pincode: str) -> tuple[dict[str, Any], dict[str, str]]:
        """Build stateless Swiggy userLocation/lat/lng cookies for a pincode."""
        loc = self.config.get_location(pincode)
        lat = float(loc["lat"])
        lon = float(loc["lon"])
        area = str(loc.get("area") or loc.get("city") or pincode)
        city = str(loc.get("city") or area)
        state = str(loc.get("state") or "")
        addr_parts = [p for p in (area, city if city != area else "", state, pincode) if p]
        address = ", ".join(addr_parts)

        user_loc = {
            "lat": lat,
            "lng": lon,
            "address": address,
            "area": area,
            "city": city,
            "originalLocationSource": "swgyUL",
        }
        cookies = {
            "userLocation": quote(json.dumps(user_loc)),
            "lat": f"s%3A{lat}",
            "lng": f"s%3A{lon}",
        }
        return loc, cookies

    def _fetch_pincode_sync(self, fetch_url: str, pincode: str) -> Optional[dict[str, Any]]:
        """Statelessly fetch Instamart SSR state for one pincode (with 1 cold-store retry)."""
        if cffi_requests is None:
            return None

        loc, cookies = self._build_location_cookies(pincode)
        area_label = str(loc.get("area") or loc.get("city") or pincode)
        headers = {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-IN,en;q=0.9",
        }

        max_attempts = 2 if (os.getenv("VERCEL") or os.getenv("AWS_LAMBDA_FUNCTION_NAME")) else 4
        for attempt in range(max_attempts):
            if attempt > 0:
                time.sleep(0.5)
            try:
                resp = cffi_requests.get(
                    fetch_url,
                    impersonate="chrome124",
                    cookies=cookies,
                    headers=headers,
                    timeout=self.config.request_timeout,
                    allow_redirects=True,
                )
            except Exception as exc:
                logger.debug("[instamart] fetch error for pin %s (attempt %s): %s", pincode, attempt + 1, exc)
                continue

            if is_aws_waf_challenge(resp.status_code, resp.headers, resp.text):
                logger.warning("[instamart] AWS WAF challenge encountered on %s (pin %s)", fetch_url, pincode)
                return None

            if resp.status_code != 200 or not resp.text:
                continue

            state = self._extract_initial_state(resp.text)
            if not state:
                continue

            details = self._extract_state_details(state)
            if details:
                details["pincode"] = pincode
                details["label"] = area_label
                return details

        return None

    def _aggregate_pincode_results(
        self,
        results: list[dict[str, Any]],
        url: str,
        target_pincodes: Optional[list[str]] = None,
    ) -> ScrapeResult:
        """Merge multi-pincode Instamart snapshots into a single canonical ScrapeResult."""
        in_stock_hits = [r for r in results if r["in_stock"]]
        if in_stock_hits:
            best = min(
                in_stock_hits,
                key=lambda r: r["price"] if r["price"] is not None else float("inf"),
            )
            agg_in_stock = True
        else:
            best = min(
                results,
                key=lambda r: r["price"] if r["price"] is not None else float("inf"),
            )
            agg_in_stock = False

        base_title = str(best["title"]).strip()
        by_pin = {r["pincode"]: r for r in results}
        ordered_pins = target_pincodes or [r["pincode"] for r in results]
        summary_parts: list[str] = []
        for pin in ordered_pins:
            entry = by_pin.get(pin)
            if entry:
                lbl = entry["label"]
                price_val = entry["price"]
                if entry["in_stock"] and price_val is not None:
                    p_str = f"₹{price_val:,.0f}" if float(price_val).is_integer() else f"₹{price_val:,.2f}"
                    summary_parts.append(f"{pin} {lbl}: {p_str}")
                else:
                    summary_parts.append(f"{pin} {lbl}: OOS")
            else:
                loc = self.config.get_location(pin)
                lbl = str(loc.get("area") or loc.get("city") or pin) if loc.get("pincode") == pin else pin
                summary_parts.append(f"{pin} {lbl}: --")

        annotated_title = (
            f"{base_title} ({' | '.join(summary_parts)})"
            if summary_parts
            else base_title
        )
        return ScrapeResult(
            title=annotated_title,
            price=best["price"],
            in_stock=agg_in_stock,
            platform="instamart",
            url=url,
        )

    async def _probe_pincode_staggered(
        self, fetch_url: str, pincode: str, delay_s: float
    ) -> Optional[dict[str, Any]]:
        if delay_s > 0:
            await asyncio.sleep(delay_s)
        return await asyncio.to_thread(self._fetch_pincode_sync, fetch_url, pincode)

    async def scrape(self, url: str) -> ScrapeResult:
        """Scrape Swiggy Instamart across target pincodes via stateless SSR HTTP requests."""
        fetch_url = url.split("#")[0]
        target_pincodes = self._resolve_target_pincodes(url)

        tasks = [
            self._probe_pincode_staggered(fetch_url, pin, idx * 0.25)
            for idx, pin in enumerate(target_pincodes)
        ]
        probe_outputs = await asyncio.gather(*tasks, return_exceptions=True)
        valid_results = [
            item for item in probe_outputs
            if isinstance(item, dict) and (item.get("price") is not None or not item.get("in_stock"))
        ]

        if valid_results:
            result = self._aggregate_pincode_results(valid_results, url, target_pincodes=target_pincodes)
            logger.info(
                "[%s] %s -> INR %s (%s)",
                self.platform,
                result.title,
                result.price if result.price is not None else "N/A",
                "in stock" if result.in_stock else "out of stock",
            )
            return result

        # Fallback to BaseScraper static/JS pipeline if SSR state probe yielded nothing (or mocked in tests)
        return await super().scrape(fetch_url)
