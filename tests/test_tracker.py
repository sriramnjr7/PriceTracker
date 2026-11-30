"""Unit tests for the monitoring & threshold evaluation engine (tracker.py)."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
import pytest
from config import Settings
from database import Database, Product
from notifier import Notifier
from scrapers.base import ScrapeResult
from tracker import Tracker


@pytest.fixture
def mock_db():
    db = MagicMock(spec=Database)
    db.get_products = AsyncMock()
    db.update_price = AsyncMock()
    db.update_last_checked = AsyncMock()
    db.set_last_notified = AsyncMock()
    db.is_deal_recently_notified = AsyncMock(return_value=False)
    db.log_deal_alert = AsyncMock()
    return db


@pytest.fixture
def mock_notifier():
    notifier = MagicMock(spec=Notifier)
    notifier.notify = AsyncMock(return_value=True)
    notifier.send_message = AsyncMock(return_value=True)
    notifier.send_whatsapp = AsyncMock(return_value=True)
    return notifier



def test_target_text_formatting():
    p1 = Product(id=1, url="", platform="amazon", title="", initial_price=100, current_price=100, target_price=80, percentage_drop_target=None, last_checked=None, is_active=True, last_notified_price=None)
    assert Tracker._target_text(p1) == "₹80"

    p2 = Product(id=2, url="", platform="amazon", title="", initial_price=100, current_price=100, target_price=None, percentage_drop_target=25.0, last_checked=None, is_active=True, last_notified_price=None)
    assert Tracker._target_text(p2) == "25% drop"

    p3 = Product(id=3, url="", platform="amazon", title="", initial_price=100, current_price=100, target_price=None, percentage_drop_target=None, last_checked=None, is_active=True, last_notified_price=None)
    assert Tracker._target_text(p3) == "—"


def test_should_notify_target_price():
    # Hit target price (new_price <= target_price)
    p = Product(id=1, url="", platform="amazon", title="", initial_price=1000, current_price=1000, target_price=800, percentage_drop_target=None, last_checked=None, is_active=True, last_notified_price=None)
    should, drop = Tracker._should_notify(p, old_price=1000, new_price=799)
    assert should is True
    assert drop == 20.1

    # Above target price
    should_not, _ = Tracker._should_notify(p, old_price=1000, new_price=850)
    assert should_not is False


def test_should_notify_percentage_drop():
    p = Product(id=1, url="", platform="amazon", title="", initial_price=1000, current_price=1000, target_price=None, percentage_drop_target=20.0, last_checked=None, is_active=True, last_notified_price=None)
    # 25% drop from 1000 to 750 >= 20%
    should, drop = Tracker._should_notify(p, old_price=1000, new_price=750)
    assert should is True
    assert drop == 25.0

    # 10% drop < 20%
    should_not, _ = Tracker._should_notify(p, old_price=1000, new_price=900)
    assert should_not is False


def test_should_notify_antispam_new_low():
    # Already notified at 750, price is still 750 -> do not re-alert
    p = Product(id=1, url="", platform="amazon", title="", initial_price=1000, current_price=750, target_price=800, percentage_drop_target=None, last_checked=None, is_active=True, last_notified_price=750.0)
    should, _ = Tracker._should_notify(p, old_price=750, new_price=750)
    assert should is False

    # Price bounced up to 780 -> do not re-alert
    should_bounce, _ = Tracker._should_notify(p, old_price=750, new_price=780)
    assert should_bounce is False

    # Price dropped to new low 700 < 750 -> re-alert!
    should_new_low, _ = Tracker._should_notify(p, old_price=750, new_price=700)
    assert should_new_low is True

    # 1. Restock alert: was out-of-stock (old_price=None), comes in-stock at 750 (even if last_notified was 750) -> MUST alert!
    should_restock, _ = Tracker._should_notify(p, old_price=None, new_price=750)
    assert should_restock is True

    # 2. Recovery from non-deal price: price was back at MRP 1000 (> target 800), then dropped to 750 -> MUST alert!
    should_recovery, _ = Tracker._should_notify(p, old_price=1000, new_price=750)
    assert should_recovery is True



@pytest.mark.asyncio
async def test_check_product_standard_flow(mock_db, mock_notifier):
    tracker = Tracker(mock_db, mock_notifier)
    prod = Product(
        id=1,
        url="https://www.amazon.in/dp/B000GAYQJ0",
        platform="amazon",
        title="Casio Watch",
        initial_price=2000.0,
        current_price=2000.0,
        target_price=1500.0,
        percentage_drop_target=None,
        last_checked=None,
        is_active=True,
        last_notified_price=None,
    )

    mock_scraper = MagicMock()
    mock_scraper.scrape = AsyncMock(return_value=ScrapeResult(
        title="Casio Watch G-Shock",
        price=1400.0,
        in_stock=True,
        platform="amazon",
        url=prod.url,
    ))

    with patch("tracker.get_scraper", return_value=mock_scraper):
        alerted = await tracker.check_product(prod)
        assert alerted is True
        mock_db.update_price.assert_called_with(1, 1400.0, title="Casio Watch G-Shock", old_price=2000.0)
        mock_notifier.notify.assert_called_once()
        mock_db.set_last_notified.assert_called_with(1, 1400.0)


@pytest.mark.asyncio
async def test_run_once_aggregates_alerts(mock_db, mock_notifier):
    prod1 = Product(id=1, url="https://amazon.in/p1", platform="amazon", title="P1", initial_price=1000.0, current_price=1000.0, target_price=800.0, percentage_drop_target=None, last_checked=None, is_active=True, last_notified_price=None)
    prod2 = Product(id=2, url="https://amazon.in/p2", platform="amazon", title="P2", initial_price=500.0, current_price=500.0, target_price=300.0, percentage_drop_target=None, last_checked=None, is_active=True, last_notified_price=None)

    mock_db.get_products.return_value = [prod1, prod2]

    tracker = Tracker(mock_db, mock_notifier)
    # Mock check_product so prod1 alerts and prod2 does not
    with patch.object(tracker, "check_product", side_effect=[True, False]):
        total_alerts = await tracker.run_once()
        assert total_alerts == 1


@pytest.mark.asyncio
async def test_check_myntra_casio_deals(mock_db, mock_notifier):
    tracker = Tracker(mock_db, mock_notifier)
    prod = Product(
        id=36,
        url="https://www.myntra.com/watches?f=Brand%3ACASIO",
        platform="myntra",
        title="[Category: Casio Myntra] Monitoring",
        initial_price=1000.0,
        current_price=1000.0,
        target_price=None,
        percentage_drop_target=60.0,
        last_checked=None,
        is_active=True,
        last_notified_price=None,
    )

    fake_deals = [
        {
            "title": "Casio Vintage Silver A168W",
            "price": 1195.0,
            "mrp": 2995.0,
            "discount_percent": 60.1,
            "url": "https://www.myntra.com/watches/casio/a168w/buy",
            "in_stock": True,
            "scraped_brand": "Casio",
        }
    ]

    mock_scraper = MagicMock()
    mock_scraper.scan_deals = AsyncMock(return_value=fake_deals)

    with patch("tracker.get_scraper", return_value=mock_scraper):
        alerted = await tracker.check_product(prod)
        assert alerted is True
        mock_db.update_price.assert_called_once()
        args, kwargs = mock_db.update_price.call_args
        assert args[0] == 36
        assert args[1] == 1195.0
        assert "Best: Casio Vintage Silver A168W" in kwargs["title"]
        mock_notifier.send_message.assert_called_once()


@pytest.mark.asyncio
async def test_check_flipkart_casio_deals(mock_db, mock_notifier):
    tracker = Tracker(mock_db, mock_notifier)
    prod = Product(
        id=37,
        url="https://www.flipkart.com/watches/~cs-casio/pr?sid=r18,f13",
        platform="flipkart",
        title="[Category: Casio Flipkart] Monitoring",
        initial_price=2000.0,
        current_price=2000.0,
        target_price=None,
        percentage_drop_target=60.0,
        last_checked=None,
        is_active=True,
        last_notified_price=None,
    )

    fake_deals = [
        {
            "title": "Casio G-Shock GA-2100 Black Carbon",
            "price": 3999.0,
            "mrp": 9995.0,
            "discount_percent": 60.0,
            "url": "https://www.flipkart.com/casio-g-shock/p/itm123",
            "in_stock": True,
            "scraped_brand": "Casio",
        }
    ]

    mock_scraper = MagicMock()
    mock_scraper.scan_deals = AsyncMock(return_value=fake_deals)

    with patch("tracker.get_scraper", return_value=mock_scraper):
        alerted = await tracker.check_product(prod)
        assert alerted is True
        mock_db.update_price.assert_called_once()
        args, kwargs = mock_db.update_price.call_args
        assert args[0] == 37
        assert args[1] == 3999.0
        assert "Best: Casio G-Shock GA-2100" in kwargs["title"]
        mock_notifier.send_message.assert_called_once()


@pytest.mark.asyncio
async def test_check_product_oos_refreshes_stale_last_checked(mock_db, mock_notifier):
    """Out-of-stock products refresh last_checked when >= 30 mins old, keeping dashboard fresh."""
    from datetime import datetime, timedelta, timezone

    stale_ts = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
    fresh_ts = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()

    stale_oos = Product(
        id=130,
        url="https://www.amazon.in/dp/B091111111",
        platform="amazon",
        title="OnePlus Bullets Z2",
        initial_price=1800.0,
        current_price=None,
        target_price=800.0,
        percentage_drop_target=None,
        last_checked=stale_ts,
        is_active=True,
        last_notified_price=None,
    )
    fresh_oos = Product(
        id=131,
        url="https://www.amazon.in/dp/B092222222",
        platform="amazon",
        title="OnePlus Buds",
        initial_price=2000.0,
        current_price=None,
        target_price=1000.0,
        percentage_drop_target=None,
        last_checked=fresh_ts,
        is_active=True,
        last_notified_price=None,
    )

    mock_scraper = MagicMock()
    mock_scraper.scrape = AsyncMock(
        return_value=ScrapeResult(title="OnePlus", price=None, in_stock=False, platform="amazon", url="https://amazon.in")
    )

    tracker = Tracker(mock_db, mock_notifier)
    with patch("tracker.get_scraper", return_value=mock_scraper):
        await tracker.check_product(stale_oos)
        mock_db.update_last_checked.assert_awaited_once_with(130)

        mock_db.update_last_checked.reset_mock()
        await tracker.check_product(fresh_oos)
        mock_db.update_last_checked.assert_not_called()


@pytest.mark.asyncio
async def test_run_once_skips_last_checked_spam_on_fresh_timeout_or_enomem(mock_db, mock_notifier):
    """Failing products that were recently checked (<30m) or hit BlockingIOError must not stamp fake fresh timestamps."""
    from datetime import datetime, timedelta, timezone
    from run_247_radar import _is_shippable_log_line

    fresh_ts = (datetime.now(timezone.utc) - timedelta(minutes=4)).isoformat()
    stale_ts = (datetime.now(timezone.utc) - timedelta(minutes=45)).isoformat()

    p_fresh = Product(
        id=201, url="https://www.amazon.in/dp/B0001", platform="amazon", title="Fresh",
        initial_price=1000.0, current_price=None, target_price=500.0, percentage_drop_target=None,
        last_checked=fresh_ts, is_active=True, last_notified_price=None,
    )
    p_stale = Product(
        id=202, url="https://www.amazon.in/dp/B0002", platform="amazon", title="Stale",
        initial_price=1000.0, current_price=None, target_price=500.0, percentage_drop_target=None,
        last_checked=stale_ts, is_active=True, last_notified_price=None,
    )

    mock_db.get_products = AsyncMock(return_value=[p_fresh, p_stale])
    tracker = Tracker(mock_db, mock_notifier)

    # 1. TimeoutError refreshes only stale item (>=30m), not fresh item
    with patch.object(tracker, "check_product", side_effect=asyncio.TimeoutError()):
        await tracker.run_once()
        mock_db.update_last_checked.assert_awaited_once_with(202)

    # 2. BlockingIOError never masks outage by refreshing timestamps
    mock_db.update_last_checked.reset_mock()
    with patch.object(tracker, "check_product", side_effect=BlockingIOError(11, "Resource unavailable")):
        await tracker.run_once()
        mock_db.update_last_checked.assert_not_called()

    # 3. Log shipper drops noisy httpx 200 OK transport lines while keeping warnings/429s
    assert _is_shippable_log_line('2026-11-30 [INFO] httpx: HTTP Request: GET https://x "HTTP/1.1 200 OK"', "httpx") is False
    assert _is_shippable_log_line('2026-11-30 [INFO] httpx: HTTP Request: GET https://x "HTTP/1.1 429 Too Many Requests"', "httpx") is True

    # 4. Stale log prune formats UTC cutoff with Z (no '+' that PostgREST turns into space)
    from run_247_radar import _prune_stale_daemon_logs

    delete_mock = AsyncMock(return_value=MagicMock(status_code=204, text=""))
    client_ctx = MagicMock()
    client_ctx.__aenter__ = AsyncMock(return_value=MagicMock(delete=delete_mock))
    client_ctx.__aexit__ = AsyncMock(return_value=False)
    with patch("run_247_radar.httpx.AsyncClient", return_value=client_ctx):
        await _prune_stale_daemon_logs("https://example.supabase.co", {"apikey": "k"})
    prune_url = delete_mock.call_args[0][0]
    assert "+" not in prune_url
    assert prune_url.endswith("Z")



