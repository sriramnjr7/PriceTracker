"""Universal Steal Deal & Pricing Error Radar Engine.

Orchestrates multi-category sniper scans, master clearance feeds, coupon glitch
detection, negative keyword filtering, 24-hour de-duplication, and instant WhatsApp alerts.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import re
from typing import Any, List, Optional

from brand_validator import BrandValidator, BrandStatus
from config import Settings, settings
from database import Database, get_database
from notifier import Notifier
from radar_rules import DEFAULT_RADAR_RULES, SUPERCOIN_CATEGORY_RULES, RadarRule
from scrapers import get_scraper, normalize_product_url
from scrapers.base import cleanup_orphan_browser_drivers

logger = logging.getLogger("radar")


class StealRadar:
    """Autonomous Universal Deal & Pricing Error Radar."""

    def __init__(self, config: Settings = settings, db: Optional[Any] = None, notifier: Optional[Notifier] = None):
        self.config = config
        self.db = db or get_database(config)
        self.notifier = notifier or Notifier(config)
        self.brand_validator = BrandValidator(allow_unknown=False)
        self._scan_casio_catalog_cache: Optional[tuple[float, list[dict[str, Any]]]] = None
        self._pass_notified_deals: dict[str, float] = {}

    async def init(self) -> None:
        await self.db.initialize()

    async def close(self) -> None:
        await self.db.close()

    async def scan_rule(
        self,
        rule: RadarRule,
        exclude_platforms: Optional[list[str]] = None,
        only_platforms: Optional[list[str]] = None,
    ) -> List[dict[str, Any]]:
        """Execute a single radar rule across its configured platforms."""
        found_deals: List[dict[str, Any]] = []

        for platform in rule.platforms:
            if exclude_platforms and platform in exclude_platforms:
                continue
            if only_platforms and platform not in only_platforms:
                continue
                
            try:
                if platform == "amazon":
                    scraper = get_scraper("amazon", self.config)
                    custom_url = rule.search_url_template.get("amazon") if rule.search_url_template else None
                    deals = await scraper.scan_deals(
                        query=rule.query,
                        min_discount=rule.min_discount,
                        max_price=rule.max_price,
                        min_mrp=rule.min_mrp,
                        negative_keywords=rule.negative_keywords,
                        custom_url=custom_url,
                        brand=rule.brand,
                        brands=getattr(rule, "brands", None),
                        apply_discount_facet=getattr(rule, "apply_discount_facet", True),
                    )
                    found_deals.extend(deals)

                elif platform == "flipkart":
                    scraper = get_scraper("flipkart", self.config)
                    custom_url = rule.search_url_template.get("flipkart") if rule.search_url_template else None
                    if rule.brand and rule.brand.lower() == "casio":
                        fk_item = await self.db.get_product_by_url("https://www.flipkart.com/watches/~cs-fd7790a150c832e3c1dfaa90be003c4c/pr?sid=r18%2Cf13&marketplace=FLIPKART&restrictLocale=true&BU=Mixed&p%5B%5D=facets.brand%255B%255D%3DCASIO")
                        if fk_item and not fk_item.is_active:
                            logger.info("[radar] Skipping Casio Flipkart sweep: [Category: Casio Flipkart] is PAUSED in dashboard.")
                            continue

                    deals = await scraper.scan_deals(
                        query=rule.query,
                        min_discount=rule.min_discount,
                        max_price=rule.max_price,
                        min_mrp=rule.min_mrp,
                        negative_keywords=rule.negative_keywords,
                        custom_url=custom_url,
                        brand=rule.brand,
                        brands=getattr(rule, "brands", None),
                        apply_discount_facet=getattr(rule, "apply_discount_facet", True),
                    )
                    found_deals.extend(deals)

                elif platform == "myntra":
                    scraper = get_scraper("myntra", self.config)
                    custom_url = rule.search_url_template.get("myntra") if rule.search_url_template else None
                    if rule.brand and rule.brand.lower() == "casio":
                        myntra_item = await self.db.get_product_by_url("https://www.myntra.com/watches?f=Brand%3ACASIO")
                        if myntra_item and not myntra_item.is_active:
                            logger.info("[radar] Skipping Casio Myntra sweep: [Category: Casio Myntra] is PAUSED in dashboard.")
                            continue

                    deals = await scraper.scan_deals(
                        query=rule.query,
                        min_discount=rule.min_discount,
                        max_price=rule.max_price,
                        min_mrp=rule.min_mrp,
                        negative_keywords=rule.negative_keywords,
                        custom_url=custom_url,
                        brand=rule.brand,
                        brands=getattr(rule, "brands", None),
                        apply_discount_facet=getattr(rule, "apply_discount_facet", True),
                    )
                    found_deals.extend(deals)

                elif platform == "bigbasket":
                    scraper = get_scraper("bigbasket", self.config)
                    custom_url = rule.search_url_template.get("bigbasket") if rule.search_url_template else None
                    deals = await scraper.scan_deals(
                        query=rule.query,
                        min_discount=rule.min_discount,
                        max_price=rule.max_price,
                        min_mrp=rule.min_mrp,
                        negative_keywords=rule.negative_keywords,
                        custom_url=custom_url,
                    )
                    found_deals.extend(deals)

                elif platform == "casio":
                    from scrapers.casio import CasioScraper
                    casio_scraper = CasioScraper(self.config)
                    
                    # 1. Direct product tracking via exact URL(s)
                    custom_url_raw = rule.search_url_template.get("casio") if rule.search_url_template else None
                    if custom_url_raw and "/products/" in custom_url_raw:
                        deals = []
                        target_urls = [u.strip() for u in custom_url_raw.split(",") if u.strip()]
                        for custom_url in target_urls:
                            result = await casio_scraper.scrape(custom_url)
                            if result and result.in_stock and result.price is not None:
                                if rule.max_price is not None and result.price > rule.max_price:
                                    continue
                                mrp = rule.min_mrp or (result.price if rule.max_price is None else 12995.0)
                                disc = round(((mrp - result.price) / mrp * 100.0), 1) if mrp > result.price else 0.0
                                deals.append({
                                    "title": result.title,
                                    "price": result.price,
                                    "mrp": mrp,
                                    "discount_percent": disc,
                                    "url": result.url,
                                    "in_stock": result.in_stock,
                                })
                    else:

                        # 2. Comprehensive Catalog & Silent Sales Scanning (deduplicated per scan_all pass)
                        cached = self._scan_casio_catalog_cache
                        if cached is not None and cached[0] <= rule.min_discount:
                            all_casio_deals = [
                                dict(d) for d in cached[1]
                                if float(d.get("discount_percent") or 0) >= rule.min_discount
                            ]
                        else:
                            all_casio_deals = await casio_scraper.scan_catalog_deals(min_discount=rule.min_discount)
                            if self._scan_casio_catalog_cache is None or rule.min_discount < self._scan_casio_catalog_cache[0]:
                                self._scan_casio_catalog_cache = (rule.min_discount, [dict(d) for d in all_casio_deals])
                        q_lower = rule.query.lower() if rule.query else ""
                        c_raw_low = (custom_url_raw or "").lower()
                        req_kws_low = [k.lower() for k in (rule.required_keywords or [])]

                        # Detect target sub-brand/family from query, collection URL slug, or required keywords
                        target_family = None
                        if any("g-shock" in s or "gshock" in s for s in [q_lower, c_raw_low] + req_kws_low):
                            target_family = "G-Shock"
                        elif any("edifice" in s for s in [q_lower, c_raw_low] + req_kws_low):
                            target_family = "Edifice"
                        elif any("vintage" in s for s in [q_lower, c_raw_low] + req_kws_low):
                            target_family = "Vintage"
                        elif any("enticer" in s for s in [q_lower, c_raw_low] + req_kws_low):
                            target_family = "Enticer"

                        specific_keywords = [
                            w for w in q_lower.split()
                            if len(w) > 2 and w not in ("watch", "watches", "casio", "drops", "steals", "sale")
                        ]

                        if target_family or specific_keywords:
                            deals = []
                            for d in all_casio_deals:
                                title_low = d.get("title", "").lower()
                                fam = d.get("family")
                                # Family match (e.g. G-Shock, Edifice)
                                if target_family and (fam == target_family or target_family.lower() in title_low):
                                    deals.append(d)
                                    continue
                                # Keyword match
                                if specific_keywords and any(kw in title_low for kw in specific_keywords):
                                    deals.append(d)
                                    continue
                        else:
                            deals = all_casio_deals

                    for d in deals:
                        d["effective_price"] = d["price"]
                        d["coupon_text"] = None
                        d["platform"] = "casio"
                        # CRITICAL: Since this is the official Casio store, all products are Casio.
                        # We MUST set this so the BrandValidator doesn't reject it as UNKNOWN.
                        d["scraped_brand"] = "Casio"
                    found_deals.extend(deals)

                # Polite delay between platform queries
                await asyncio.sleep(random.uniform(1.0, 2.5))
            except Exception as exc:
                logger.warning("[radar] error scanning rule '%s' on %s: %s", rule.name, platform, exc)

        # Apply confidence-based brand validation (replaces simple substring matching)
        target_brands = []
        if rule.brand:
            target_brands.append(rule.brand)
        if getattr(rule, "brands", None):
            target_brands.extend(rule.brands)

        if target_brands:
            validated_deals = []
            for d in found_deals:
                is_trusted = d.get("platform") == "casio"

                bv_result = self.brand_validator.validate(
                    scraped_brand=d.get("scraped_brand"),
                    title=d["title"],
                    target_brands=target_brands,
                    is_trusted_store=is_trusted,
                )
                d["brand_validation"] = {
                    "status": bv_result.brand_status.value,
                    "scraped_brand": bv_result.scraped_brand,
                    "normalized_brand": bv_result.normalized_brand,
                    "target_brand": bv_result.target_brand,
                    "confidence_score": bv_result.confidence_score,
                    "filter_reason": bv_result.filter_reason,
                    "compatibility_phrase": bv_result.matched_compatibility_phrase,
                }

                # Independent check: must contain at least one required keyword if specified
                has_req = False
                if is_trusted:
                    # casiostore.bhawar.com is the official Casio store; all products are 100% genuine Casio
                    has_req = True
                elif rule.required_keywords:
                    title_lower = d["title"].lower()
                    has_req = any(k.lower() in title_lower for k in rule.required_keywords)
                else:
                    has_req = True

                if bv_result.brand_status == BrandStatus.VERIFIED and has_req:
                    validated_deals.append(d)
                else:
                    logger.info(
                        "[BRAND FILTER] %s '%s' (brand=%s, target=%s, score=%s) — %s",
                        bv_result.brand_status.value,
                        d["title"][:50],
                        bv_result.scraped_brand or "(none)",
                        bv_result.target_brand,
                        bv_result.confidence_score,
                        bv_result.filter_reason,
                    )
            found_deals = validated_deals
        elif rule.required_keywords:
            req_deals = []
            for d in found_deals:
                title_lower = d["title"].lower()
                if any(k.lower() in title_lower for k in rule.required_keywords):
                    req_deals.append(d)
            found_deals = req_deals

        # Apply negative keywords filter if specified (word boundary on short words to prevent 'pin' matching 'pink')
        if rule.negative_keywords:
            neg_patterns = [
                re.compile(rf"\b{re.escape(k.lower())}\b") if len(k) <= 4 else re.compile(re.escape(k.lower()))
                for k in rule.negative_keywords if k.strip()
            ]
            found_deals = [
                d for d in found_deals
                if not any(pat.search(d["title"].lower()) for pat in neg_patterns)
            ]

        # Apply price ceiling filter if specified
        if rule.max_price is not None:
            found_deals = [
                d for d in found_deals
                if d.get("effective_price", d["price"]) <= rule.max_price
            ]

        # Apply price floor filter if specified (bypassed for Casio platform since Bhawar contains only watches)
        if rule.min_price is not None:
            found_deals = [
                d for d in found_deals
                if d.get("platform") == "casio" or d.get("effective_price", d["price"]) >= rule.min_price
            ]

        return found_deals

    async def process_and_notify_deals(
        self,
        rule: RadarRule,
        exclude_platforms: Optional[list[str]] = None,
        only_platforms: Optional[list[str]] = None,
    ) -> int:
        """Execute a rule and route valid steal deals to the notification channel."""
        logger.info("[radar] Executing rule '%s' across platforms: %s", rule.name, rule.platforms)
        deals = await self.scan_rule(
            rule,
            exclude_platforms=exclude_platforms,
            only_platforms=only_platforms,
        )

        alerts_sent = 0
        has_channel = bool(
            (self.config.telegram_bot_token and self.config.telegram_chat_id)
            or (self.config.whatsapp_phone and self.config.whatsapp_api_key)
        )

        for deal in deals:
            raw_url = deal["url"]
            try:
                url = normalize_product_url(raw_url, platform=deal.get("platform"))
            except Exception:
                url = raw_url.strip().rstrip("/")
            eff_price = deal.get("effective_price", deal["price"])
            mrp = deal.get("mrp", eff_price)
            disc = deal.get("discount_percent", 0.0)
            coupon = deal.get("coupon_text")

            # 0. Same-pass cross-rule dedup guard (allows further >= ₹2 drop in same pass)
            if url in self._pass_notified_deals and eff_price >= (self._pass_notified_deals[url] - 2.0):
                continue

            # 1. Dynamic price-aware 24-hour de-duplication cache (allows immediate re-alerting on further drops >= ₹2)
            if await self.db.is_deal_recently_notified(url, hours=24, current_price=eff_price):
                continue

            # 2. Fast instant deal alert (zero latency, no AI bottleneck so deals don't sell out)
            sc_earned = deal.get("supercoins_earned")
            sc_ratio = deal.get("supercoin_ratio")
            if sc_ratio is None and sc_earned and deal.get("price"):
                sc_ratio = round(sc_earned / deal["price"], 4)
            is_sc = bool(deal.get("is_supercoin_deal") or ((sc_ratio or 0) >= 0.70))

            coupon_line = f"\n🎟️ *Coupon:* {coupon} (Apply on page!)" if coupon else ""
            sc_line = f"\n🪙 *SuperCoins Earned:* {sc_earned} ({round(sc_ratio * 100)}% back)" if (is_sc and sc_earned and sc_ratio) else ""
            deal_badge = "🪙 SUPERCOIN 70%+ LOOT DEAL" if is_sc else ("🔥 STEAL DEAL" if disc < 80 else "🚨 PRICING GLITCH / CLEARANCE")
            brand_tag = deal.get("scraped_brand") or "(verified)"

            disc_line = f"🪙 *SuperCoin Return:* {round((sc_ratio or 0) * 100)}% BACK IN COINS (Cash Discount: {disc:.1f}% OFF)\n" if is_sc else f"📉 *Discount:* {disc:.1f}% OFF (Target: >={rule.min_discount}%)\n"

            msg = (
                f"{deal_badge} [{rule.category.upper()}] {deal_badge}\n"
                f"🏷️ *Rule:* {rule.name}\n"
                f"📦 *Item:* {deal['title']}\n"
                f"🏭 *Brand:* {brand_tag}\n"
                f"💰 *Deal Price:* ₹{eff_price:g} (MRP: ₹{mrp:g}){coupon_line}{sc_line}\n"
                f"{disc_line}"
                f"🏪 *Platform:* {deal.get('platform', 'Retailer').title()}\n"
                f"🛒 *BUY NOW:* {url}"
            )

            # Send alert via Telegram/WhatsApp if configured
            if has_channel:
                sent = await self.notifier.send_message(msg)
                if sent:
                    await self.db.log_deal_alert(
                        product_url=url,
                        title=deal["title"],
                        price=deal["price"],
                        effective_price=eff_price,
                        discount_percent=disc,
                        coupon_text=coupon or (f"🪙 {round(sc_ratio*100)}% SuperCoins Back" if is_sc and sc_ratio else None),
                        platform=deal.get("platform"),
                        supercoins_earned=sc_earned,
                        supercoin_ratio=sc_ratio,
                    )
                    self._pass_notified_deals[url] = eff_price
                    alerts_sent += 1
                    logger.info("[radar] Dispatched steal alert for %s at ₹%s", deal["title"][:40], eff_price)
                await asyncio.sleep(0.3)
            else:
                # Mark in log without sending HTTP call
                await self.db.log_deal_alert(
                    product_url=url,
                    title=deal["title"],
                    price=deal["price"],
                    effective_price=eff_price,
                    discount_percent=disc,
                    coupon_text=coupon or (f"🪙 {round(sc_ratio*100)}% SuperCoins Back" if is_sc and sc_ratio else None),
                    platform=deal.get("platform"),
                    supercoins_earned=sc_earned,
                    supercoin_ratio=sc_ratio,
                )

        return alerts_sent

    async def scan_all(
        self,
        category_filter: Optional[str] = None,
        min_discount_override: Optional[float] = None,
        exclude_platforms: Optional[list[str]] = None,
        only_platforms: Optional[list[str]] = None,
    ) -> int:
        """Run a full scan across all rules."""
        await self.init()
        total_alerts = 0
        rules = [r for r in DEFAULT_RADAR_RULES if r.is_active]

        # Include active SuperCoin category surveillance rules
        for sc_rule in SUPERCOIN_CATEGORY_RULES:
            if sc_rule.is_active and not any(r.name == sc_rule.name for r in rules):
                rules.append(sc_rule)

        # Load custom rules from DB
        custom_db_rules = await self.db.get_custom_rules(active_only=True)
        for cr in custom_db_rules:
            rules.append(
                RadarRule(
                    name=cr["name"],
                    category=cr.get("category") or "Custom",
                    query=cr["query"],
                    platforms=[p.strip() for p in (cr.get("platforms") or "amazon").split(",")],
                    min_discount=float(cr.get("min_discount") or 70.0),
                    max_price=float(cr["max_price"]) if cr.get("max_price") is not None else None,
                    min_mrp=float(cr["min_mrp"]) if cr.get("min_mrp") is not None else None,
                    negative_keywords=[k.strip() for k in (cr.get("negative_keywords") or "").split(",") if k.strip()],
                    required_keywords=[w.strip().lower() for w in cr["query"].split() if len(w) > 2],
                )
            )

        logger.info("Launching Universal Steal Radar across %d active rule categories...", len(rules))

        # Run lowest-min_discount Casio rules first so one scan_catalog_deals(50%) covers stricter >=70% rules
        rules = sorted(rules, key=lambda r: (0 if "casio" in r.platforms else 1, float(r.min_discount or 0.0)))
        self._scan_casio_catalog_cache = None
        self._pass_notified_deals = {}

        try:
            for rule in rules:
                if category_filter and category_filter.lower() not in rule.category.lower() and category_filter.lower() not in rule.name.lower():
                    continue

                if min_discount_override is not None:
                    rule.min_discount = min_discount_override

                # Skip rule completely if we are isolating platforms and this rule doesn't run on any of them
                if only_platforms and not any(p in only_platforms for p in rule.platforms):
                    continue

                logger.info("Scanning [%s] %s (>= %s%% on %s)...", rule.category, rule.name, rule.min_discount, ", ".join(rule.platforms))
                alerts_sent = await self.process_and_notify_deals(
                    rule,
                    exclude_platforms=exclude_platforms,
                    only_platforms=only_platforms,
                )
                total_alerts += alerts_sent

                # Polite jitter between rule categories to blend in naturally (bypassed in serverless to save CPU)
                import os
                if not (os.getenv("VERCEL") or os.getenv("AWS_LAMBDA_FUNCTION_NAME")):
                    await asyncio.sleep(random.uniform(1.0, 2.5))
        finally:
            self._scan_casio_catalog_cache = None
            self._pass_notified_deals = {}
            cleanup_orphan_browser_drivers()

        logger.info("Radar scan complete. Dispatched %d new alert(s).", total_alerts)
        return total_alerts
