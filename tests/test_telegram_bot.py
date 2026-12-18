"""Unit tests for Telegram 2-Way Interactive Tracking Assistant (telegram_bot.py)."""

from unittest.mock import AsyncMock, MagicMock, patch
import pytest
from config import Settings
from database import Database, Product
from scrapers.base import ScrapeResult
from telegram_bot import TelegramAssistant


@pytest.fixture
def mock_db():
    db = MagicMock(spec=Database)
    db.initialize = AsyncMock()
    db.add_product = AsyncMock(return_value=42)
    db.get_products = AsyncMock(return_value=[])
    db.get_product_by_url = AsyncMock(return_value=None)
    db.remove_product = AsyncMock()
    db.set_active = AsyncMock()
    db.add_custom_rule = AsyncMock(return_value=99)
    return db


@pytest.fixture
def bot(mock_db):
    test_settings = Settings(telegram_bot_token="test_token", telegram_chat_id="123456")
    assistant = TelegramAssistant(test_settings, db=mock_db)
    assistant.send_reply = AsyncMock(return_value=True)
    return assistant


@pytest.mark.asyncio
async def test_handle_message_start_and_help(bot):
    await bot.handle_message({"chat": {"id": 123}, "text": "/start"})
    bot.send_reply.assert_called_once()
    assert "Welcome to Universal Deal Radar" in bot.send_reply.call_args[0][1]


@pytest.mark.asyncio
async def test_handle_message_status(bot):
    await bot.handle_message({"chat": {"id": 123}, "text": "/status"})
    bot.send_reply.assert_called_once()
    assert "Radar Status: ACTIVE" in bot.send_reply.call_args[0][1]


@pytest.mark.asyncio
async def test_handle_message_list_empty(bot):
    await bot.handle_message({"chat": {"id": 123}, "text": "/list"})
    bot.send_reply.assert_called_once()
    assert "No custom products currently tracked" in bot.send_reply.call_args[0][1]


@pytest.mark.asyncio
async def test_handle_message_list_with_products(bot, mock_db):
    mock_db.get_products.return_value = [
        Product(
            id=1,
            url="https://amazon.in/dp/B001",
            platform="amazon",
            title="Sony WH-1000XM5",
            initial_price=24990.0,
            current_price=24990.0,
            target_price=20000.0,
            percentage_drop_target=None,
            last_checked=None,
            is_active=True,
            last_notified_price=None,
        )
    ]
    await bot.handle_message({"chat": {"id": 123}, "text": "/list"})
    bot.send_reply.assert_called_once()
    assert "Sony WH-1000XM5" in bot.send_reply.call_args[0][1]
    assert "Target: *₹20000*" in bot.send_reply.call_args[0][1]


@pytest.mark.asyncio
async def test_handle_message_remove(bot, mock_db):
    await bot.handle_message({"chat": {"id": 123}, "text": "/remove 42"})
    mock_db.remove_product.assert_called_with(42)
    bot.send_reply.assert_called_with(123, "🗑️ Tracked product #42 has been removed.")


@pytest.mark.asyncio
async def test_handle_url_tracking(bot, mock_db):
    mock_scraper = MagicMock()
    mock_scraper.scrape = AsyncMock(return_value=ScrapeResult(
        title="Casio G-Shock GBD-300",
        price=3995.0,
        in_stock=True,
        platform="amazon",
        url="https://www.amazon.in/dp/B000GAYQJ0",
    ))

    with patch("telegram_bot.get_scraper", return_value=mock_scraper):
        await bot.handle_url_tracking(
            chat_id=123,
            url="https://www.amazon.in/dp/B000GAYQJ0",
            target_price=3500.0,
        )
        mock_db.add_product.assert_called_with(
            url="https://www.amazon.in/dp/B000GAYQJ0",
            platform="amazon",
            target_price=3500.0,
            initial_price=3995.0,
            title="Casio G-Shock GBD-300",
        )
        assert any("Tracking Added Successfully" in str(call) for call in bot.send_reply.call_args_list)


@pytest.mark.asyncio
async def test_handle_natural_language_tracking(bot, mock_db):
    # Mock AI parse intent
    bot.ai.parse_tracking_intent = AsyncMock(return_value={
        "query": "iphone 15",
        "target_price": 50000.0,
        "brand": "Apple",
        "category": "Smartphones",
    })

    # Mock search deal
    mock_scraper = MagicMock()
    mock_scraper.scan_deals = AsyncMock(return_value=[
        {
            "title": "Apple iPhone 15 128GB Black",
            "price": 52999.0,
            "effective_price": 52999.0,
            "mrp": 79900.0,
            "url": "https://amazon.in/dp/IPHONE15",
            "platform": "amazon",
        }
    ])

    with patch("telegram_bot.get_scraper", return_value=mock_scraper):
        await bot.handle_natural_language_tracking(
            chat_id=123,
            text="track if iphone 15 comes under 50k",
        )
        mock_db.add_product.assert_called_with(
            url="https://amazon.in/dp/IPHONE15",
            platform="amazon",
            target_price=50000.0,
            initial_price=52999.0,
            title="Apple iPhone 15 128GB Black",
        )
        assert any("Auto-Discovered & Tracking Active" in str(call) for call in bot.send_reply.call_args_list)


@pytest.mark.asyncio
async def test_handle_url_tracking_out_of_stock(bot, mock_db):
    """Ensure out-of-stock items across platforms are added for restock alerts."""
    mock_scraper = MagicMock()
    mock_scraper.scrape = AsyncMock(return_value=ScrapeResult(
        title="Casio G-Shock GBD-300-9DR (Sold Out)",
        price=None,
        in_stock=False,
        platform="casio",
        url="https://casiostore.bhawar.com/products/gbd-300-9dr",
    ))

    with patch("telegram_bot.get_scraper", return_value=mock_scraper):
        await bot.handle_url_tracking(
            chat_id=123,
            url="https://casiostore.bhawar.com/products/gbd-300-9dr",
            target_price=4000.0,
        )
        mock_db.add_product.assert_called_with(
            url="https://casiostore.bhawar.com/products/gbd-300-9dr",
            platform="casio",
            target_price=4000.0,
            initial_price=None,
            title="Casio G-Shock GBD-300-9DR (Sold Out)",
        )
        replies = [str(call) for call in bot.send_reply.call_args_list]
        assert any("Restock Tracker Added" in r for r in replies)
        assert any("Currently Out of Stock" in r for r in replies)


@pytest.mark.asyncio
async def test_handle_url_tracking_shortlink_expansion(bot, mock_db):
    """Ensure shortlinks (e.g. amzn.in/d/...) are resolved and canonicalized."""
    mock_scraper = MagicMock()
    mock_scraper.scrape = AsyncMock(return_value=ScrapeResult(
        title="Crucial Basics 8GB DDR4-3200 SODIMM",
        price=6299.0,
        in_stock=True,
        platform="amazon",
        url="https://www.amazon.in/dp/B0CWLSP9FG",
    ))

    with patch("telegram_bot.resolve_platform_and_url", AsyncMock(return_value=("amazon", "https://www.amazon.in/dp/B0CWLSP9FG?ref=xyz"))), \
         patch("telegram_bot.get_scraper", return_value=mock_scraper):
        await bot.handle_url_tracking(
            chat_id=123,
            url="https://amzn.in/d/0297KXsv",
            target_price=5000.0,
        )
        mock_db.add_product.assert_called_with(
            url="https://www.amazon.in/dp/B0CWLSP9FG",
            platform="amazon",
            target_price=5000.0,
            initial_price=6299.0,
            title="Crucial Basics 8GB DDR4-3200 SODIMM",
        )
        replies = [str(call) for call in bot.send_reply.call_args_list]
        assert any("Tracking Added Successfully" in r for r in replies)


@pytest.mark.asyncio
async def test_handle_url_tracking_duplicate_detected(bot, mock_db):
    """Ensure already tracked products are not re-scraped or duplicated."""
    mock_db.get_products = AsyncMock(return_value=[
        Product(
            id=10,
            url="https://www.amazon.in/dp/B0CWLSP9FG",
            platform="amazon",
            title="Crucial Basics 8GB DDR4-3200 SODIMM",
            initial_price=6299.0,
            current_price=6299.0,
            target_price=5000.0,
            percentage_drop_target=None,
            last_checked=None,
            is_active=True,
            last_notified_price=None,
        )
    ])

    mock_scraper = MagicMock()
    mock_scraper.scrape = AsyncMock()

    with patch("telegram_bot.get_scraper", return_value=mock_scraper):
        await bot.handle_url_tracking(
            chat_id=123,
            url="https://www.amazon.in/dp/B0CWLSP9FG",
            target_price=None,
        )
        # Scraper should NOT be called since it is already tracked
        assert not mock_scraper.scrape.called
        replies = [str(call) for call in bot.send_reply.call_args_list]
        assert any("Already Tracked" in r for r in replies)


@pytest.mark.asyncio
async def test_handle_url_tracking_timeout_fallback(bot, mock_db):
    """Ensure slow retailer responses fall back gracefully without blocking or failing."""
    mock_scraper = MagicMock()
    async def slow_scrape(url):
        import asyncio
        await asyncio.sleep(10.0)
        return None
    mock_scraper.scrape = slow_scrape

    with patch("telegram_bot.get_scraper", return_value=mock_scraper):
        await bot.handle_url_tracking(
            chat_id=123,
            url="https://www.amazon.in/dp/B0CWLSP9FG",
            target_price=4500.0,
        )
        mock_db.add_product.assert_called_with(
            url="https://www.amazon.in/dp/B0CWLSP9FG",
            platform="amazon",
            target_price=4500.0,
            initial_price=None,
            title="Tracked Product (Amazon)",
        )
        replies = [str(call) for call in bot.send_reply.call_args_list]
        assert any("Tracking Added" in r for r in replies)
        assert any("background shortly" in r for r in replies)


def test_telegram_webhook_deduplication():
    """Ensure duplicate update_ids are caught and ignored."""
    from api.index import _record_and_check_duplicate, _PROCESSED_UPDATES
    _PROCESSED_UPDATES.clear()
    assert _record_and_check_duplicate(1001) is False
    assert _record_and_check_duplicate(1001) is True
    assert _record_and_check_duplicate(1002) is False


@pytest.mark.asyncio
async def test_handle_message_pause_and_unpause_by_id(bot, mock_db):
    """Verify /pause <id> and /unpause <id> toggle product active state in DB."""
    mock_db.get_products.return_value = [
        Product(
            id=111,
            url="https://flipkart.com/casio-gbd-300-1dr",
            platform="flipkart",
            title="CASIO G-SHOCK GBD-300-1DR",
            initial_price=11725.0,
            current_price=11725.0,
            target_price=13000.0,
            percentage_drop_target=None,
            last_checked=None,
            is_active=True,
            last_notified_price=None,
        )
    ]

    # 1. /pause 111
    await bot.handle_message({"chat": {"id": 123}, "text": "/pause 111"})
    mock_db.set_active.assert_called_with(111, False)
    assert any("Paused" in call[0][1] for call in bot.send_reply.call_args_list)

    # 2. /unpause 111
    await bot.handle_message({"chat": {"id": 123}, "text": "/unpause 111"})
    mock_db.set_active.assert_called_with(111, True)
    assert any("Resumed" in call[0][1] for call in bot.send_reply.call_args_list)


@pytest.mark.asyncio
async def test_handle_message_pause_by_query_string(bot, mock_db):
    """Verify /pause <query> matches by product title or URL substring."""
    mock_db.get_products.return_value = [
        Product(
            id=111,
            url="https://flipkart.com/casio-gbd-300-1dr",
            platform="flipkart",
            title="CASIO G-SHOCK GBD-300-1DR",
            initial_price=11725.0,
            current_price=11725.0,
            target_price=13000.0,
            percentage_drop_target=None,
            last_checked=None,
            is_active=True,
            last_notified_price=None,
        )
    ]
    await bot.handle_message({"chat": {"id": 123}, "text": "/pause gbd-300"})
    mock_db.set_active.assert_called_with(111, False)


@pytest.mark.asyncio
async def test_handle_callback_query_pause_unpause(bot, mock_db):
    """Verify inline button callback query toggles product active status and edits markup."""
    bot.answer_callback_query = AsyncMock(return_value=True)
    bot.edit_message_reply_markup = AsyncMock(return_value=True)
    mock_db.get_products.return_value = [
        Product(
            id=111,
            url="https://flipkart.com/casio-gbd-300-1dr",
            platform="flipkart",
            title="CASIO G-SHOCK GBD-300-1DR",
            initial_price=11725.0,
            current_price=11725.0,
            target_price=13000.0,
            percentage_drop_target=None,
            last_checked=None,
            is_active=True,
            last_notified_price=None,
        )
    ]

    # User clicks [⏸️ Pause Alerts]
    cb_pause = {
        "id": "cb_123",
        "data": "pause:111",
        "message": {"message_id": 999, "chat": {"id": 123}},
    }
    await bot.handle_callback_query(cb_pause)
    mock_db.set_active.assert_called_with(111, False)
    bot.answer_callback_query.assert_called_with("cb_123", "⏸️ Paused alerts for #111!")
    bot.edit_message_reply_markup.assert_called()

    # User clicks [▶️ Resume Alerts]
    cb_resume = {
        "id": "cb_456",
        "data": "unpause:111",
        "message": {"message_id": 999, "chat": {"id": 123}},
    }
    await bot.handle_callback_query(cb_resume)
    mock_db.set_active.assert_called_with(111, True)
    bot.answer_callback_query.assert_called_with("cb_456", "▶️ Resumed alerts for #111!")


@pytest.mark.asyncio
async def test_probe_vip_watches_respects_db_is_active():
    """Verify probe_vip_watches suppresses alerts when product is paused in DB."""
    from run_247_radar import probe_vip_watches

    mock_tracker = MagicMock()
    mock_tracker.config = Settings()
    mock_tracker.notifier = MagicMock()
    mock_tracker.notifier.send_telegram = AsyncMock(return_value=True)
    mock_tracker.db = MagicMock()

    # Product 111 is PAUSED in DB
    mock_tracker.db.get_products = AsyncMock(return_value=[
        Product(
            id=111,
            url="https://www.flipkart.com/casio-gbd-300-1dr-g-shock-digital-watch-men/p/itmd46dfdac5b669?pid=WATH6HSUVHVMZVPW",
            platform="flipkart",
            title="CASIO G-SHOCK GBD-300-1DR",
            initial_price=11725.0,
            current_price=11725.0,
            target_price=13000.0,
            percentage_drop_target=None,
            last_checked=None,
            is_active=False,
            last_notified_price=None,
        )
    ])
    mock_tracker.db.update_price = AsyncMock()
    mock_tracker.db.log_deal_alert = AsyncMock()

    dummy_vip = [
        {
            "id": 111,
            "name": "CASIO G-SHOCK GBD-300-1DR",
            "url": "https://www.flipkart.com/casio-gbd-300-1dr-g-shock-digital-watch-men/p/itmd46dfdac5b669?pid=WATH6HSUVHVMZVPW",
            "target_price": 13000.0,
            "default_price": 11725.0,
            "mrp": 12995,
            "tag": "gbd-300-1dr",
            "platform": "flipkart",
            "is_active": False,
        }
    ]
    with patch("run_247_radar.ship_vip_log_to_supabase", new_callable=AsyncMock), \
         patch("run_247_radar.VIP_WATCHES", dummy_vip):
        # Even if VIP_WATCHES watch would have been probed, probe_vip_watches skips paused DB items
        sent = await probe_vip_watches(mock_tracker)
        # Should not alert for paused watch
        assert sent == 0


@pytest.mark.asyncio
async def test_handle_message_mute_and_unmute(bot):
    """Verify /mute and /unmute toggle alerts and reply with confirmation."""
    import rail_daemon
    await bot.handle_message({"chat": {"id": 123}, "text": "/mute"})
    bot.send_reply.assert_called_once()
    assert "Muted" in bot.send_reply.call_args[0][1]
    store = rail_daemon.CommuteStateStore()
    assert store.state_data.get("alerts_enabled") is False

    bot.send_reply.reset_mock()
    await bot.handle_message({"chat": {"id": 123}, "text": "/unmute"})
    bot.send_reply.assert_called_once()
    assert "Resumed" in bot.send_reply.call_args[0][1]
    store2 = rail_daemon.CommuteStateStore()
    assert store2.state_data.get("alerts_enabled") is True

    # Test /silence alias
    bot.send_reply.reset_mock()
    await bot.handle_message({"chat": {"id": 123}, "text": "/silence"})
    bot.send_reply.assert_called_once()
    assert "Muted" in bot.send_reply.call_args[0][1]
    store3 = rail_daemon.CommuteStateStore()
    assert store3.state_data.get("alerts_enabled") is False

    # Test /resume alerts alias
    bot.send_reply.reset_mock()
    await bot.handle_message({"chat": {"id": 123}, "text": "/resume alerts"})
    bot.send_reply.assert_called_once()
    assert "Resumed" in bot.send_reply.call_args[0][1]
    store4 = rail_daemon.CommuteStateStore()
    assert store4.state_data.get("alerts_enabled") is True


def test_parse_track_url_message_handles_pincodes_and_targets():
    """Ensure multi-pincode hints do not corrupt target price extraction."""
    from telegram_bot import canonicalize_tracked_url, parse_track_url_message

    url1, price1, pins1 = parse_track_url_message(
        "https://instamart.in/item/YOTQG6T0Q2?share=true 8000 for 635109 and Bellandur or Banglre pincodes"
    )
    assert url1 == "https://instamart.in/item/YOTQG6T0Q2?share=true"
    assert price1 == 8000.0
    assert pins1 == ["635109", "560103", "560038"]
    assert canonicalize_tracked_url(url1, "instamart", pins1) == "https://instamart.in/item/YOTQG6T0Q2"

    url2, price2, pins2 = parse_track_url_message(
        "https://instamart.in/item/YOTQG6T0Q2 for 635109 target 7500"
    )
    assert price2 == 7500.0
    assert pins2 == ["635109"]
    assert canonicalize_tracked_url(url2, "instamart", pins2) == "https://instamart.in/item/YOTQG6T0Q2#pincodes=635109"

    _, price3, pins3 = parse_track_url_message("https://www.amazon.in/dp/B0DFM7B7ZC 125000")
    assert price3 == 125000.0
    assert pins3 == []


@pytest.mark.asyncio
async def test_handle_message_instamart_and_zepto_waf(bot, mock_db):
    """Verify Instamart share link tracks with pincodes and Zepto WAF surfaces clear note."""
    im_scraper = MagicMock()
    im_scraper.scrape = AsyncMock(
        return_value=ScrapeResult(
            title="SANDISK 1TB Portable SSD (635109 Hosur: ₹11,500 | 560103 Bellandur: OOS)",
            price=11500.0,
            in_stock=True,
            platform="instamart",
            url="https://instamart.in/item/YOTQG6T0Q2",
        )
    )
    with patch("telegram_bot.get_scraper", return_value=im_scraper):
        await bot.handle_message({
            "chat": {"id": 123},
            "text": "https://instamart.in/item/YOTQG6T0Q2?share=true 8000 for 635109 and Bellandur or Banglre pincodes",
        })
        mock_db.add_product.assert_called_with(
            url="https://instamart.in/item/YOTQG6T0Q2",
            platform="instamart",
            target_price=8000.0,
            initial_price=11500.0,
            title="SANDISK 1TB Portable SSD (635109 Hosur: ₹11,500 | 560103 Bellandur: OOS)",
        )
        reply = bot.send_reply.call_args[0][1]
        assert "635109, 560103, 560038" in reply
        assert "₹11500" in reply

    bot.send_reply.reset_mock()
    from scrapers.base import ScrapeError

    zepto_scraper = MagicMock()
    zepto_scraper.scrape = AsyncMock(
        side_effect=ScrapeError("zepto: blocked by AWS WAF anti-bot challenge (HTTP 202)")
    )
    with patch("telegram_bot.get_scraper", return_value=zepto_scraper):
        await bot.handle_message({
            "chat": {"id": 123},
            "text": "https://www.zepto.com/pn/gopro-hero12-bundle/pvid/9d615398 15000",
        })
        reply_z = bot.send_reply.call_args[0][1]
        assert "Gopro Hero12 Bundle" in reply_z
        assert "anti-bot verification challenge" in reply_z




