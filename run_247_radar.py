"""24/7 Autonomous Deal Radar & Telegram Interactive Assistant Daemon.

Runs continuous multi-platform deal monitoring and listens for Telegram
user commands (/track, /list, /status, and natural language tracking).
"""

import asyncio
import logging
import os
import re
import sys
from datetime import datetime, timedelta, timezone
import httpx

workspace_dir = os.path.dirname(os.path.abspath(__file__))
if workspace_dir not in sys.path:
    sys.path.insert(0, workspace_dir)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from config import settings
from radar import StealRadar
from scrapers.base import cleanup_orphan_browser_drivers
from scrapers.casio import CasioScraper
from telegram_bot import TelegramAssistant
from tracker import Tracker

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler("radar_daemon.log", encoding="utf-8"),
    ],
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("radar_daemon")


async def deal_radar_loop(radar: StealRadar, interval_seconds: int = 180):
    """Dedicated deal radar loop for Casio Bhawar, Flipkart Watches, Beauty, Perfumes & SuperCoins (70%+ OFF)."""
    await asyncio.sleep(6)  # Stagger startup so concurrent loops don't spike RAM on 1GB VMs
    cycle_count = 0
    while True:
        cycle_count += 1
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        print(f"\n[{now_str}] ⚡ Starting Universal Deals & SuperCoins Scan #{cycle_count} (Casio, Watches, Beauty, Perfumes)...")
        try:
            alerts = await asyncio.wait_for(
                radar.scan_all(only_platforms=["casio", "flipkart", "myntra"]),
                timeout=240.0,
            )
            print(f"[{now_str}] ✅ Universal Deals Scan #{cycle_count} completed. ({alerts} alert(s) dispatched)")
        except asyncio.TimeoutError:
            logger.warning("Deal radar scan #%s timed out after 240s; resuming next cycle.", cycle_count)
        except Exception as exc:
            logger.error("Error during deal radar scan #%s: %s", cycle_count, exc)
        finally:
            cleanup_orphan_browser_drivers()

        if cycle_count % 20 == 1:
            sb_url, sb_headers = _get_supabase_rest_creds()
            if sb_url and sb_headers:
                await _prune_stale_daemon_logs(sb_url, sb_headers)
                if cycle_count % 120 == 1:
                    await _prune_stale_price_logs(sb_url, sb_headers)

        print(f"⚡ Sleeping {interval_seconds}s until next deal scan...\n")
        await asyncio.sleep(interval_seconds)


# Alias for backward compatibility
casio_deal_radar_loop = deal_radar_loop


async def manual_tracker_loop(tracker: Tracker, interval_seconds: int = 120):
    """Checks custom products manually added by the user via Telegram Bot."""
    await asyncio.sleep(12)  # Stagger startup to prevent simultaneous scraper/Chromium RAM spikes
    cycle_count = 0
    while True:
        cycle_count += 1
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        print(f"\n[{now_str}] 📋 Checking Manual Telegram Tracked Products Cycle #{cycle_count}...")
        try:
            tracked_alerts = await asyncio.wait_for(tracker.run_once(), timeout=360.0)
            print(f"[{now_str}] ✅ Manual Track Cycle #{cycle_count} completed. ({tracked_alerts} custom alert(s))")
        except asyncio.TimeoutError:
            logger.warning("Manual tracker cycle #%s timed out after 360s; continuing next cycle.", cycle_count)
        except Exception as exc:
            logger.error("Error during manual tracker cycle #%s: %s", cycle_count, exc)
        finally:
            cleanup_orphan_browser_drivers()

        print(f"💤 Sleeping {interval_seconds}s until next manual tracker pass...\n")
        await asyncio.sleep(interval_seconds)


def _is_shippable_log_line(line: str, logger_name: str = "") -> bool:
    """Exclude noisy HTTP/1.1 200 transport noise when shipping daemon logs to Supabase."""
    low = line.lower()
    if "httpx" in logger_name.lower() and "429" not in low and "error" not in low:
        return False
    if "http request: " in low and "200 ok" in low:
        return False
    return True


def _get_supabase_rest_creds() -> tuple[str, dict[str, str]] | tuple[None, None]:
    supabase_url = (getattr(settings, "supabase_url", None) or os.getenv("SUPABASE_URL", "")).rstrip("/")
    supabase_key = getattr(settings, "supabase_key", None) or os.getenv("SUPABASE_KEY")
    if not supabase_url or not supabase_key:
        return None, None
    return supabase_url, {
        "apikey": supabase_key,
        "Authorization": f"Bearer {supabase_key}",
        "Content-Type": "application/json",
    }


async def _prune_stale_daemon_logs(supabase_url: str, headers: dict[str, str]) -> None:
    """Delete cloud daemon/VIP logs older than 24 hours to prevent custom_radar_rules bloat."""
    # Use trailing Z rather than +00:00 because unencoded '+' is decoded as space by PostgREST.
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.delete(
                f"{supabase_url}/rest/v1/custom_radar_rules?name=in.(DAEMON_LOG,VIP_LOG)&created_at=lt.{cutoff}",
                headers=headers,
            )
            if resp.status_code >= 400:
                logger.warning("Stale log prune returned HTTP %s: %s", resp.status_code, resp.text[:160])
    except Exception as prune_exc:
        logger.debug("Stale log prune note: %s", prune_exc)


async def _prune_stale_price_logs(
    supabase_url: str, headers: dict[str, str], keep_days: int = 30
) -> None:
    """Delete price_logs history older than keep_days to prevent unbounded PostgreSQL growth."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=keep_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.delete(
                f"{supabase_url}/rest/v1/price_logs?timestamp=lt.{cutoff}",
                headers=headers,
            )
            if resp.status_code >= 400:
                logger.warning("Stale price_logs prune returned HTTP %s: %s", resp.status_code, resp.text[:160])
    except Exception as prune_exc:
        logger.debug("Stale price_logs prune note: %s", prune_exc)


async def supabase_log_shipper_loop(interval_seconds: int = 15):
    """Continuously flush new radar daemon log entries to Supabase so Vercel UI sees them in real-time."""
    supabase_url, headers = _get_supabase_rest_creds()
    if not supabase_url or not headers:
        return

    log_path = "radar_daemon.log"
    last_pos = 0
    if os.path.exists(log_path):
        try:
            last_pos = max(0, os.path.getsize(log_path) - 80000)
        except Exception:
            last_pos = 0

    pat_std = re.compile(
        r"^(?P<timestamp>\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}[,\.]\d{3})\s+\[(?P<level>[A-Z]+)\]\s+(?P<logger>[^:]+):\s+(?P<message>.*)$"
    )
    pat_bracket = re.compile(
        r"^\[(?P<timestamp>\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})\]\s+(?P<message>.*)$"
    )
    ticks = 0

    while True:
        try:
            await asyncio.sleep(interval_seconds)
            ticks += 1
            if ticks % 240 == 1:
                await _prune_stale_daemon_logs(supabase_url, headers)
            if not os.path.exists(log_path):
                continue

            current_size = os.path.getsize(log_path)
            if current_size < last_pos:
                last_pos = 0

            if current_size == last_pos:
                continue

            read_bytes = min(current_size - last_pos, 200000)
            with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
                f.seek(last_pos)
                chunk = f.read(read_bytes)
                last_pos = f.tell()

            lines = [l.strip() for l in chunk.splitlines() if l.strip()]
            if not lines:
                continue

            batch = []
            for l in lines[-60:]:
                m1 = pat_std.match(l)
                m2 = pat_bracket.match(l)
                if m1:
                    d = m1.groupdict()
                    if not _is_shippable_log_line(l, d["logger"]):
                        continue
                    batch.append({
                        "name": "DAEMON_LOG",
                        "category": d["level"].upper(),
                        "platforms": d["logger"].strip()[:50],
                        "query": d["message"][:1000],
                        "negative_keywords": l[:1500],
                        "is_active": False,
                    })
                elif m2:
                    d = m2.groupdict()
                    if not _is_shippable_log_line(l):
                        continue
                    lvl = "WARNING" if "warn" in l.lower() else "INFO"
                    batch.append({
                        "name": "DAEMON_LOG",
                        "category": lvl,
                        "platforms": "radar",
                        "query": d["message"][:1000],
                        "negative_keywords": l[:1500],
                        "is_active": False,
                    })

            if batch:
                async with httpx.AsyncClient(timeout=8.0) as client:
                    await client.post(f"{supabase_url}/rest/v1/custom_radar_rules", headers=headers, json=batch)

        except Exception as exc:
            logger.debug("Supabase log shipper tick error: %s", exc)


async def flush_daemon_logs_to_supabase():
    """Perform a one-time flush of recent daemon logs directly to Supabase."""
    supabase_url = getattr(settings, "supabase_url", None) or os.getenv("SUPABASE_URL", "").rstrip("/")
    supabase_key = getattr(settings, "supabase_key", None) or os.getenv("SUPABASE_KEY")
    if not supabase_url or not supabase_key:
        return

    headers = {
        "apikey": supabase_key,
        "Authorization": f"Bearer {supabase_key}",
        "Content-Type": "application/json",
    }
    log_path = "radar_daemon.log"
    if not os.path.exists(log_path):
        return
    try:
        with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
            lines = [l.strip() for l in f.readlines() if l.strip()]
        if not lines:
            return
        pat_std = re.compile(
            r"^(?P<timestamp>\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}[,\.]\d{3})\s+\[(?P<level>[A-Z]+)\]\s+(?P<logger>[^:]+):\s+(?P<message>.*)$"
        )
        batch = []
        for l in lines[-35:]:
            m1 = pat_std.match(l)
            if m1:
                d = m1.groupdict()
                if not _is_shippable_log_line(l, d["logger"]):
                    continue
                batch.append({
                    "name": "DAEMON_LOG",
                    "category": d["level"].upper(),
                    "platforms": d["logger"].strip()[:50],
                    "query": d["message"][:1000],
                    "negative_keywords": l[:1500],
                    "is_active": False,
                })
        if batch:
            async with httpx.AsyncClient(timeout=8.0) as client:
                await client.post(f"{supabase_url}/rest/v1/custom_radar_rules", headers=headers, json=batch)

        # DISK IO BUDGET PROTECTION: Auto-prune cloud logs older than 24 hours to prevent database bloat
        await _prune_stale_daemon_logs(supabase_url, headers)
    except Exception as exc:
        logger.debug("Final Supabase log flush error: %s", exc)


VIP_WATCHES = [
    {
        "id": 111,
        "name": "CASIO G-SHOCK GBD-300-1DR",
        "url": "https://www.flipkart.com/casio-gbd-300-1dr-g-shock-digital-watch-men/p/itmd46dfdac5b669?pid=WATH6HSUVHVMZVPW",
        "target_price": 13000.0,
        "default_price": 11725.0,
        "mrp": 12995,
        "tag": "gbd-300-1dr",
        "platform": "flipkart",
        "is_active": True,
    },
    {
        "id": 117,
        "name": "CASIO GBD-200LM-1DR G-SHOCK Luminescent Camouflage",
        "url": "https://www.flipkart.com/casio-gbd-200lm-1dr-g-shock-dial-luminescent-camouflage-resin-strap-digital-watch-men/p/itme88c68d4590ae?pid=WATGUGJRFGGGEKGR",
        "target_price": 7500.0,
        "offer_target_price": 7000.0,
        "default_price": 8208.0,
        "mrp": 12995,
        "tag": "watgugjrfgggekgr",
        "platform": "flipkart",
        "is_active": False,
    },
    {
        "id": 58,
        "name": "CASIO G-SHOCK GBD-H2000-1A9 G-SQUAD",
        "url": "https://casiostore.bhawar.com/products/casio-g-shock-gbd-h2000-1a9-g-squad-digital-sports-watch",
        "target_price": 14000.0,
        "default_price": 13499.0,
        "mrp": 44995,
        "tag": "gbd-h2000",
        "platform": "casio",
        "is_active": False,
    },
    {
        "id": 5,
        "name": "CASIO G-SHOCK GBD-300-9DR",
        "url": "https://casiostore.bhawar.com/products/casio-g-shock-gbd-300-9dr-watch",
        "target_price": 4000.0,
        "default_price": 3495.0,
        "mrp": 11495,
        "tag": "gbd-300-9dr",
        "platform": "casio",
        "is_active": False,
    },
]


async def ship_vip_log_to_supabase(watch: dict, status_str: str, price: float, http_code: int, detail: str = ""):
    """Instantly flush a structured VIP probe log into Supabase for Vercel/UI live view."""
    # DISK IO OPTIMIZATION: Only ship to Supabase when IN_STOCK or deal met!
    # Out-of-stock ticks are recorded in local log to protect Supabase Disk IO budget.
    is_deal = status_str == "IN_STOCK" and (
        price <= watch.get("target_price", 0)
        or (watch.get("offer_target_price") and price <= watch["offer_target_price"])
    )
    if status_str != "IN_STOCK" and not is_deal:
        return
    supabase_url = getattr(settings, "supabase_url", None) or os.getenv("SUPABASE_URL", "").rstrip("/")
    supabase_key = getattr(settings, "supabase_key", None) or os.getenv("SUPABASE_KEY")
    if not supabase_url or not supabase_key:
        return
    now_stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    is_deal = status_str == "IN_STOCK" and (
        price <= watch.get("target_price", 0)
        or (watch.get("offer_target_price") and price <= watch["offer_target_price"])
    )
    payload = [
        {
            "name": "VIP_LOG",
            "category": status_str,
            "platforms": watch.get("tag", "vip"),
            "query": f"{watch['name']} -> {status_str} (Price: ₹{price:g}, Target: ₹{watch['target_price']:g})",
            "negative_keywords": f"{now_stamp} [VIP SNIPER] {watch['name']} -> {status_str} [HTTP {http_code}] (Price: ₹{price:g} / Target: ₹{watch['target_price']:g}) {detail}".strip(),
            "is_active": False,
        },
        {
            "name": "DAEMON_LOG",
            "category": "CRITICAL" if is_deal else "INFO",
            "platforms": "vip.sniper",
            "query": f"[VIP WATCH] {watch['name']} -> {status_str} (Target: ₹{watch['target_price']:g})",
            "negative_keywords": f"{now_stamp} [INFO] vip.sniper: {watch['name']} -> {status_str} (Price: ₹{price:g}, Target: ₹{watch['target_price']:g}, HTTP {http_code})",
            "is_active": False,
        },
    ]
    headers = {
        "apikey": supabase_key,
        "Authorization": f"Bearer {supabase_key}",
        "Content-Type": "application/json",
    }
    try:
        async with httpx.AsyncClient(timeout=4.0) as client:
            await client.post(f"{supabase_url}/rest/v1/custom_radar_rules", headers=headers, json=payload)
    except Exception as exc:
        logger.debug("Failed to ship VIP log to Supabase: %s", exc)


async def probe_vip_watches(tracker: Tracker) -> int:
    """Perform a single instantaneous probe of all VIP target watches (GBD-H2000 & GBD-300-9DR).
    
    Zero deduplication: dispatches Telegram alert on every cycle while either watch is in stock.
    Returns the count of alerts dispatched.
    """
    import httpx
    from scrapers import get_scraper

    import random
    from scrapers.base import USER_AGENTS

    alerts_sent = 0

    # Fetch DB product states for dynamic runtime pause/unpause toggles
    db_products = []
    try:
        db_products = await tracker.db.get_products(active_only=False)
    except Exception as exc:
        logger.debug("[VIP Sniper] DB get_products error: %s", exc)

    for idx, watch in enumerate(VIP_WATCHES):
        target_url = watch["url"]
        platform = watch.get("platform") or ("flipkart" if "flipkart.com" in target_url else "casio")
        # Dynamically check DB is_active state so user pause/unpause toggles take effect immediately!
        db_prod = next(
            (
                p
                for p in db_products
                if p.id == watch.get("id")
                or (p.platform == platform and watch.get("tag") in (p.url or "").lower())
            ),
            None,
        )
        is_active = db_prod.is_active if db_prod is not None else watch.get("is_active", True)
        if not is_active:
            continue
        if idx > 0:
            await asyncio.sleep(1.2)
        in_stock = False
        deal_price = watch["default_price"]
        r_status = 0
        detail_msg = ""

        try:
            eff_price = None
            offers = []
            if platform == "flipkart":
                scraper = get_scraper("flipkart", tracker.config)
                res = await scraper.scrape(target_url)
                in_stock = bool(res.in_stock)
                if res.price and res.price > 0:
                    deal_price = res.price
                eff_price = getattr(res, "effective_price", None)
                offers = getattr(res, "offers", []) or []
                r_status = 200 if res.price else 0
                eff_str = f" (Eff: ₹{eff_price:g})" if eff_price and eff_price < deal_price else ""
                detail_msg = f"Flipkart in_stock={in_stock} (₹{deal_price:g}{eff_str})"
            else:
                if CasioScraper.is_rate_limited():
                    logger.debug("[VIP Sniper] Skipping %s during global Casio 429 cooldown", watch["name"])
                    continue
                js_url = f"{target_url}.js"
                ua = random.choice(USER_AGENTS) if USER_AGENTS else "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
                headers = {
                    "User-Agent": ua,
                    "Accept": "application/json, text/javascript, */*; q=0.01",
                    "Accept-Language": "en-IN,en;q=0.9",
                }

                async with httpx.AsyncClient(timeout=8, follow_redirects=True) as client:
                    r = await client.get(js_url, headers=headers)
                    r_status = r.status_code
                    if r.status_code == 200:
                        try:
                            data = r.json()
                            is_avail = bool(data.get("available", False))
                            variants = data.get("variants", [])
                            if is_avail or any(bool(v.get("available", False)) for v in variants):
                                in_stock = True
                                for v in variants:
                                    if v.get("price"):
                                        p_val = float(v["price"]) / 100.0 if float(v["price"]) > 100000 else float(v["price"])
                                        if p_val > 0:
                                            deal_price = p_val
                                            break
                            detail_msg = f"Available: {is_avail}"
                        except Exception as parse_e:
                            detail_msg = f"JSON parse note: {parse_e}"
                    elif r.status_code == 404:
                        r_html = await client.get(target_url, headers=headers)
                        r_status = r_html.status_code
                        if r_html.status_code == 200 and "404" not in r_html.text[:300].lower():
                            in_stock = True
                            detail_msg = "Product un-redirected HTML 200"
                        else:
                            detail_msg = "Unlisted / Awaiting restock drop"
                    elif r.status_code == 429:
                        raw_ra = r.headers.get("Retry-After", "180") if hasattr(r.headers, "get") else "180"
                        try:
                            retry_after = int(raw_ra)
                        except ValueError:
                            retry_after = 180
                        CasioScraper.mark_rate_limited(max(180, retry_after))
                        detail_msg = f"Rate limited (HTTP 429) - cooldown {min(600, max(180, retry_after))}s"

                # Verify price via scraper if in stock
                if in_stock:
                    try:
                        scraper = get_scraper("casio", tracker.config)
                        res = await scraper.scrape(target_url)
                        if res.price and res.price > 0:
                            deal_price = res.price
                    except Exception:
                        pass

            base_target = watch["target_price"]
            offer_target = watch.get("offer_target_price")
            base_met = (base_target is None or deal_price <= base_target)
            offer_met = bool(offer_target and eff_price is not None and eff_price <= offer_target)

            is_target_met = in_stock and (base_met or offer_met)
            status_str = "IN_STOCK (TARGET MET)" if is_target_met else ("IN_STOCK" if in_stock else "OUT_OF_STOCK")

            if in_stock:
                if is_target_met:
                    logger.info("🚨🚨 [VIP SNIPER] %s TARGET MET! Deal: ₹%s (Eff: %s) <= Target: ₹%s (MRP: ₹%s)", watch["name"], deal_price, eff_price, watch["target_price"], watch["mrp"])
                else:
                    logger.info("[VIP SNIPER] %s in stock at ₹%s, but above target ₹%s (Diff: +₹%s). Suppressing deal alert.", watch["name"], deal_price, watch["target_price"], deal_price - watch["target_price"])
            else:
                logger.info("[VIP SNIPER] %s -> OUT OF STOCK (Target: ₹%s | Price: ₹%s | HTTP %s)", watch["name"], watch["target_price"], deal_price, r_status)

            # Ship VIP log to Supabase for instant real-time telemetry on both local & server runs
            target_disp = f"₹{watch['target_price']:g}"
            if offer_target:
                target_disp += f" (Offers < ₹{offer_target:g})"

            vip_detail = (
                f"TARGET MET: Deal ₹{deal_price:g}" + (f" (Offer: ₹{eff_price:g})" if eff_price and eff_price < deal_price else "")
                if is_target_met
                else (
                    f"In stock at MRP ₹{deal_price:g} (Waiting for deal <= {target_disp})"
                    if in_stock
                    else detail_msg
                )
            )
            await ship_vip_log_to_supabase(watch, status_str, deal_price, r_status, vip_detail)

            # Update DB state and sync last_checked timestamp for live UI telemetry
            try:
                products = await tracker.db.get_products()
                vip_prod = next(
                    (
                        p
                        for p in products
                        if p.id == watch.get("id")
                        or (p.platform == platform and watch["tag"] in (p.url or "").lower())
                    ),
                    None,
                )
                if vip_prod:
                    was_in_stock = vip_prod.current_price is not None
                    state_changed = (in_stock != was_in_stock) or (in_stock and abs(float(deal_price) - float(vip_prod.current_price or 0)) > 0.01)
                    if state_changed:
                        if in_stock:
                            eff_label = f" [Offer: ₹{eff_price:g}]" if eff_price and eff_price < deal_price else ""
                            status_title = f"{watch['name']} (TARGET MET: ₹{deal_price:g}{eff_label})" if is_target_met else f"{watch['name']} (IN STOCK: ₹{deal_price:g}{eff_label})"
                            await tracker.db.update_price(vip_prod.id, deal_price, title=status_title, old_price=vip_prod.current_price)
                        else:
                            await tracker.db.update_price(vip_prod.id, None, title=f"{watch['name']} (OUT OF STOCK)")
                    else:
                        # Keep last_checked fresh so dashboard reflects active 24/7 server surveillance (zero price_logs writes)
                        await tracker.db.update_last_checked(vip_prod.id)
            except Exception as db_err:
                logger.debug("[VIP Sniper] DB update error: %s", db_err)

            # CRITICAL: ONLY dispatch Telegram alert when the TARGET PRICE is actually met!
            if is_target_met:
                offer_line = ""
                if eff_price and eff_price < deal_price:
                    applied = f" ({', '.join(offers[:2])})" if offers else ""
                    offer_line = f"\n💳 *Effective Offer Price:* ₹{eff_price:g}{applied}"

                target_str = f"₹{watch['target_price']:g}"
                if offer_target:
                    target_str += f" (or < ₹{offer_target:g} with offers)"

                alert_msg = (
                    "🚨🚨 *URGENT VIP DEAL RESTOCK!* 🚨🚨\n"
                    f"📦 *Watch:* {watch['name']}\n"
                    "🔥 *STATUS: IN STOCK RIGHT NOW!*\n"
                    f"💰 *Deal Price:* ₹{deal_price:g} (MRP: ₹{watch['mrp']:,}){offer_line}\n"
                    f"🎯 *Target:* {target_str} (Target Met!)\n"
                    f"🛒 *ORDER INSTANTLY:* {target_url}\n"
                    "⚡ *Caught via 60-Second Priority VIP Sniper*\n"
                    "⚠️ *Zero-dedupe mode: Alerting every 60s while in stock at target price!*"
                )
                reply_markup = {
                    "inline_keyboard": [
                        [
                            {"text": "⏸️ Pause Alerts", "callback_data": f"pause:{watch.get('id', 111)}"},
                            {"text": "🛒 ORDER INSTANTLY", "url": target_url},
                        ]
                    ]
                }
                await tracker.notifier.send_telegram(alert_msg, reply_markup=reply_markup)
                alerts_sent += 1

                try:
                    await tracker.db.log_deal_alert(
                        product_url=target_url,
                        title=f"{watch['name']} (VIP DEAL MET)",
                        price=deal_price,
                        effective_price=eff_price or deal_price,
                        discount_percent=round((1 - (eff_price or deal_price) / watch["mrp"]) * 100, 1),
                        platform=platform,
                    )
                except Exception as db_err:
                    logger.debug("[VIP Sniper] DB log deal error: %s", db_err)

        except Exception as exc:
            logger.debug("[VIP Sniper] %s error: %s", watch["name"], exc)

    return alerts_sent


async def vip_casio_sniper_loop(tracker: Tracker, interval_seconds: int = 60):
    """Ultra-high-frequency 60-second sniper loop for Casio GBD-H2000 and GBD-300-9DR restocks."""
    cycle = 0
    while True:
        cycle += 1
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        await probe_vip_watches(tracker)
        if cycle % 10 == 1 or cycle <= 3:
            active_vip_names = [w["name"] for w in VIP_WATCHES if w.get("is_active", True)]
            print(f"[{now_str}] 🎯 [VIP Sniper #{cycle}] Probing active VIP guards: {', '.join(active_vip_names) if active_vip_names else 'None'}.")
        await asyncio.sleep(interval_seconds)


async def running_shoes_radar_loop(interval_seconds: int = 600):
    """Dedicated background harvester loop for Performance Running Shoes (Nike, Adidas, Asics, Puma, NB, Skechers)."""
    from running_shoes_radar import shoes_radar
    cycle_count = 0
    while True:
        cycle_count += 1
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if not shoes_radar.is_active():
            logger.info("Running Shoes Radar is switched OFF in UI. Skipping background cycle #%s.", cycle_count)
        else:
            print(f"\n[{now_str}] 👟 Starting Running Shoes Radar Harvest Cycle #{cycle_count}...")
            try:
                res = await shoes_radar.sweep()
                new_deals = res.get("new_deals_found", 0)
                alerts = res.get("alerts_dispatched", 0)
                print(f"[{now_str}] ✅ Running Shoes Cycle #{cycle_count} completed: {new_deals} deals found, {alerts} Telegram alerts dispatched.")
            except Exception as exc:
                logger.error("Error during running shoes cycle #%s: %s", cycle_count, exc)

        await asyncio.sleep(interval_seconds)


async def run_single_pass() -> int:
    """Execute a single complete sweep (Casio Bhawar + Flipkart deals + manual products)."""
    print("\n⚡ [PriceTracker] Executing Single Sweep (GitHub Actions / Scheduled Runner)...")
    radar = StealRadar(settings)
    await radar.init()
    try:
        try:
            casio_alerts = await asyncio.wait_for(
                radar.scan_all(only_platforms=["casio", "flipkart", "myntra"]),
                timeout=90.0,
            )
            print(f"✅ Deal Radar scan completed: {casio_alerts} deal alert(s) dispatched.")
        except asyncio.TimeoutError:
            print("⚠️ Deal Radar scan timed out after 90s — continuing to tracked products.")
            casio_alerts = 0

        tracker = Tracker(radar.db, radar.notifier, settings)

        # Priority 1: Instant VIP restock probe (GBD-H2000 & GBD-300-9DR with zero dedupe)
        vip_alerts = await probe_vip_watches(tracker)

        try:
            tracked_alerts = await asyncio.wait_for(
                tracker.run_once(),
                timeout=120.0,
            )
            print(f"✅ Tracked products check completed: {tracked_alerts} alert(s) dispatched.")
        except asyncio.TimeoutError:
            print("⚠️ Tracked products check timed out after 120s.")
            tracked_alerts = 0

        total = casio_alerts + tracked_alerts + vip_alerts
        print(f"🎯 Total alerts sent: {total}\n")

        # Check Running Shoes Radar if active
        try:
            from running_shoes_radar import shoes_radar
            if shoes_radar.is_active():
                print("👟 Checking Running Shoes Radar (Myntra, Flipkart, Tata CLiQ, Ajio)...")
                shoe_res = await asyncio.wait_for(shoes_radar.sweep(), timeout=60.0)
                shoe_alerts = shoe_res.get("alerts_dispatched", 0)
                total += shoe_alerts
                print(f"✅ Running Shoes check completed: {shoe_alerts} alert(s) dispatched.")
            else:
                print("ℹ️ Running Shoes Radar is switched OFF in config/UI. Skipping.")
        except Exception as shoe_exc:
            logger.error("Error during running shoes single pass: %s", shoe_exc)

        # Check and dispatch periodic Telegram heartbeat if due
        try:
            from heartbeat import check_and_send_heartbeat
            await check_and_send_heartbeat(radar.db, radar.notifier, settings)
        except Exception as hb_exc:
            logger.debug("Heartbeat check error: %s", hb_exc)

        return total
    finally:
        await radar.close()


async def run_cloud_runner(duration_seconds: int = 240) -> int:
    """Execute continuous cloud runner pass (ideal for GitHub Actions 5-minute scheduled runs).
    
    Probes VIP watches every 60 seconds throughout the execution window, while
    running standard deal sweeps in parallel, ensuring 24/7 sub-minute cloud vigilance.
    """
    print(f"\n⚡ [PriceTracker Cloud Runner] Starting {duration_seconds}s active surveillance window...")
    radar = StealRadar(settings)
    await radar.init()
    try:
        tracker = Tracker(radar.db, radar.notifier, settings)
        loop = asyncio.get_running_loop()
        start_time = loop.time()
        stop_event = asyncio.Event()
        total_alerts = 0
        vip_alerts_total = 0

        # Dedicated 60-Second VIP Sniper Loop running concurrently in the background
        async def _vip_sniper_loop():
            nonlocal vip_alerts_total
            pass_num = 0
            while not stop_event.is_set():
                pass_num += 1
                now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                active_vip_names = [w["name"] for w in VIP_WATCHES if w.get("is_active", True)]
                print(f"[{now_str}] 🎯 [Cloud Runner VIP Sniper Pass #{pass_num}] Probing active VIP guards: {', '.join(active_vip_names) if active_vip_names else 'None'}...")
                try:
                    v_alerts = await probe_vip_watches(tracker)
                    vip_alerts_total += v_alerts
                except Exception as e:
                    logger.error("VIP sniper probe error: %s", e)

                # Wait exactly 60 seconds (or wake up immediately if stop_event is set)
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=60.0)
                except asyncio.TimeoutError:
                    pass

        vip_task = asyncio.create_task(_vip_sniper_loop())

        # In parallel: Perform catalog sweeps and deal checks
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        try:
            tracked_alerts = await asyncio.wait_for(tracker.run_once(), timeout=240.0)
            total_alerts += tracked_alerts
            print(f"[{now_str}] ✅ Tracked products check completed: {tracked_alerts} alert(s) dispatched.")
        except Exception as e:
            logger.error("Cloud sweep tracked items error: %s", e)

        try:
            casio_alerts = await asyncio.wait_for(
                radar.scan_all(only_platforms=["casio", "flipkart", "myntra"]),
                timeout=120.0,
            )
            total_alerts += casio_alerts
            print(f"[{now_str}] ✅ Deal Radar scan completed: {casio_alerts} alert(s) dispatched.")
        except asyncio.TimeoutError:
            logger.warning("Cloud sweep radar warning: scan timed out after 120s (will resume next cycle)")
        except Exception as e:
            logger.error("Cloud sweep radar error: %s", e)

        try:
            from running_shoes_radar import shoes_radar
            if shoes_radar.is_active():
                shoe_res = await asyncio.wait_for(shoes_radar.sweep(), timeout=60.0)
                total_alerts += shoe_res.get("alerts_dispatched", 0)
        except Exception as e:
            logger.debug("Cloud shoe sweep: %s", e)

        try:
            from heartbeat import check_and_send_heartbeat
            await check_and_send_heartbeat(radar.db, radar.notifier, settings)
        except Exception as hb_exc:
            logger.debug("Heartbeat check error: %s", hb_exc)

        # Maintain active VIP vigilance every 60s for the entire duration_seconds surveillance window if specified
        if duration_seconds > 0:
            elapsed = loop.time() - start_time
            remaining = duration_seconds - elapsed - 5
            if remaining > 0:
                print(f"⏳ Cloud Runner maintaining active sub-minute VIP vigilance for {int(remaining)}s remaining...")
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=remaining)
                except asyncio.TimeoutError:
                    pass

        stop_event.set()
        await vip_task
        total_alerts += vip_alerts_total

        try:
            await flush_daemon_logs_to_supabase()
        except Exception as flush_exc:
            logger.debug("Runner exit flush error: %s", flush_exc)

        print(f"\n✅ [Cloud Runner] Surveillance window concluded. Total alerts dispatched: {total_alerts}")
        return total_alerts
    finally:
        await radar.close()


async def run_repeating_sweep(repeats: int = 3, interval_seconds: int = 110) -> int:
    """Execute multiple consecutive sweeps within a single runner invocation (e.g. 3 passes every ~2 mins)."""
    total_alerts = 0
    radar = StealRadar(settings)
    await radar.init()
    try:
        tracker = Tracker(radar.db, radar.notifier, settings)
        for i in range(1, repeats + 1):
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            print(f"\n[{now_str}] ⚡ [PriceTracker Runner] Starting Pass {i}/{repeats}...")
            try:
                tracked_alerts = await tracker.run_once()
                print(f"[{now_str}] ✅ Tracked items check: {tracked_alerts} alert(s).")
                total_alerts += tracked_alerts
            except Exception as exc:
                logger.error("Error checking tracked items in pass #%s: %s", i, exc)

            try:
                casio_alerts = await radar.scan_all(only_platforms=["casio", "flipkart"])
                print(f"[{now_str}] ✅ Deal Radar scan: {casio_alerts} deal alert(s).")
                total_alerts += casio_alerts
            except Exception as exc:
                logger.error("Error in deal radar scan pass #%s: %s", i, exc)

            try:
                from running_shoes_radar import shoes_radar
                if shoes_radar.is_active():
                    shoe_res = await shoes_radar.sweep()
                    shoe_alerts = shoe_res.get("alerts_dispatched", 0)
                    total_alerts += shoe_alerts
                    print(f"[{now_str}] ✅ Running Shoes scan: {shoe_alerts} alert(s).")
            except Exception as shoe_exc:
                logger.error("Error during running shoes sweep pass: %s", shoe_exc)
            
            # Check periodic heartbeat
            try:
                from heartbeat import check_and_send_heartbeat
                await check_and_send_heartbeat(radar.db, radar.notifier, settings)
            except Exception as hb_exc:
                logger.debug("Heartbeat check error: %s", hb_exc)


            if i < repeats:
                print(f"⏳ Sleeping {interval_seconds}s until next pass in this runner...")
                await asyncio.sleep(interval_seconds)

        print(f"\n🎯 [PriceTracker Runner] All {repeats} passes completed. Total alerts sent: {total_alerts}\n")
        return total_alerts
    finally:
        await radar.close()


async def main():
    if "--runner" in sys.argv:
        supa_url = os.getenv("SUPABASE_URL")
        supa_key = os.getenv("SUPABASE_KEY")
        if not supa_url or not supa_key:
            err = "❌ CRITICAL: SUPABASE_URL or SUPABASE_KEY missing in cloud runner environment! Ensure 'environment: Production' is enabled in GitHub Actions workflow."
            logger.error(err)
            print(err)
            sys.exit(1)
        duration = 0
        for i, arg in enumerate(sys.argv):
            if arg == "--duration" and i + 1 < len(sys.argv) and sys.argv[i + 1].isdigit():
                duration = int(sys.argv[i + 1])
        await run_cloud_runner(duration_seconds=duration)
        return

    if "--once" in sys.argv:
        await run_single_pass()
        return

    if "--repeat" in sys.argv or "--interval" in sys.argv:
        repeats = 3
        interval = 110
        for i, arg in enumerate(sys.argv):
            if arg == "--repeat" and i + 1 < len(sys.argv) and sys.argv[i + 1].isdigit():
                repeats = int(sys.argv[i + 1])
            elif arg == "--interval" and i + 1 < len(sys.argv) and sys.argv[i + 1].isdigit():
                interval = int(sys.argv[i + 1])
        await run_repeating_sweep(repeats=repeats, interval_seconds=interval)
        return

    radar = StealRadar(settings)
    await radar.init()

    tracker = Tracker(radar.db, radar.notifier, settings)

    tg_bot = TelegramAssistant(settings, db=radar.db)
    await tg_bot.init()

    manual_interval = 120
    casio_interval = 180
    shoes_interval = 600
    for arg in sys.argv[1:]:
        if arg.isdigit():
            manual_interval = int(arg)
            casio_interval = max(120, min(180, int(arg)))

    print("\n" + "=" * 70)
    print("🚀 PRICETRACKER 24/7 AUTONOMOUS DEAL & PRICE RADAR STARTED")
    print("🎯 Target 1: Casio Store Bhawar (70%+ Silent Deals & GBD-300 Watcher)")
    print("🎯 Target 2: Flipkart Casio Deals (70%+ Brand Facet)")
    print("🎯 Target 3: Tracked Products (Crocs LiteRide 360 All Variants / User Items)")
    print("🎯 Target 4: Running Shoes Radar (Myntra, Flipkart, Tata CLiQ, Ajio - 56 Whitelist Models)")
    print("🎯 Target 5: Flipkart Category Surveillance (Watches, Brillare Beauty, Perfumes & SuperCoins)")
    print("🎯 VIP Sniper: Casio G-Shock GBD-H2000-1A9 (70% Member Restock) -> Every 60s")
    print("📱 Telegram 2-Way Bot: ACTIVE")
    print(f"⏰ VIP Sniper: Every 60s | Casio: Every {casio_interval}s | Tracked Items: Every {manual_interval}s | Shoes: Every {shoes_interval}s")
    print("=" * 70 + "\n")

    # Run VIP sniper, Casio deals hunter, manual Telegram tracker, running shoes harvester, and interactive bot listener concurrently
    try:
        await asyncio.gather(
            vip_casio_sniper_loop(tracker, interval_seconds=60),
            casio_deal_radar_loop(radar, interval_seconds=casio_interval),
            manual_tracker_loop(tracker, interval_seconds=manual_interval),
            running_shoes_radar_loop(interval_seconds=shoes_interval),
            tg_bot.listen_loop(),
        )
    except (KeyboardInterrupt, SystemExit):
        print("\n🛑 24/7 Daemon stopped by user.")
    finally:
        tg_bot.stop()
        await radar.close()


if __name__ == "__main__":
    asyncio.run(main())
