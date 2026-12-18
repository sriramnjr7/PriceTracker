"""Unit tests for platform detection and scraper parsers (scrapers/)."""

from unittest.mock import AsyncMock, MagicMock, patch
import pytest
from bs4 import BeautifulSoup
from config import Settings
from scrapers import (
    AjioScraper,
    AmazonScraper,
    BaseScraper,
    BigBasketScraper,
    BlinkitScraper,
    CasioScraper,
    ComputechScraper,
    EliteHubsScraper,
    FlipkartScraper,
    GameLootScraper,
    GenesisPCScraper,
    InstamartScraper,
    MyntraScraper,
    ScrapeError,
    ZeptoScraper,
    detect_platform,
    get_scraper,
    normalize_product_url,
    resolve_platform,
)


def test_detect_platform_supported_domains():
    """Verify detect_platform identifies all standard and shortened domains."""
    assert detect_platform("https://www.amazon.in/dp/B000GAYQJ0") == "amazon"
    assert detect_platform("https://amzn.in/d/abc123") == "amazon"
    assert detect_platform("https://amzn.to/3xyz") == "amazon"

    assert detect_platform("https://www.flipkart.com/product/p/itm123") == "flipkart"
    assert detect_platform("https://dl.flipkart.com/dl/item") == "flipkart"
    assert detect_platform("https://fkrt.co/xyz") == "flipkart"
    assert detect_platform("https://fkrt.it/xyz") == "flipkart"

    assert detect_platform("https://www.myntra.com/shoes/crocs/123") == "myntra"
    assert detect_platform("https://myntr.it/abc") == "myntra"

    assert detect_platform("https://www.ajio.com/p/12345") == "ajio"
    assert detect_platform("https://ajio.page.link/xyz") == "ajio"

    assert detect_platform("https://casiostore.bhawar.com/products/gbd-300") == "casio"
    assert detect_platform("https://bhawar.com/products/watch") == "casio"

    assert detect_platform("https://elitehubs.com/products/crucial-p3-1tb-ssd") == "elitehubs"
    assert detect_platform("https://computechstore.in/product/controller") == "computech"
    assert detect_platform("https://gameloot.in/shop/ram") == "gameloot"
    assert detect_platform("https://www.genesispc.in/products/8bitdo-controller") == "genesispc"

    assert detect_platform("https://www.bigbasket.com/pd/12345/apple") == "bigbasket"
    assert detect_platform("https://bbinstant.com/item/123") == "bigbasket"

    assert detect_platform("https://blinkit.com/prn/item/prid/123") == "blinkit"
    assert detect_platform("https://www.zepto.com/product/xyz") == "zepto"
    assert detect_platform("https://www.swiggy.com/instamart/item/123") == "instamart"


def test_detect_platform_unsupported():
    """Unsupported URL raises ValueError unless safe=True."""
    with pytest.raises(ValueError, match="Unsupported URL host"):
        detect_platform("https://www.unknown-shop.com/item")

    assert detect_platform("https://www.unknown-shop.com/item", safe=True) is None


@pytest.mark.asyncio
async def test_resolve_platform_with_redirect():
    """Shortened URL followed via redirect should resolve properly."""
    mock_resp = MagicMock()
    mock_resp.url = "https://www.amazon.in/dp/B000GAYQJ0"

    with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
        mock_get.return_value = mock_resp
        res = await resolve_platform("https://bit.ly/3xyz")
        assert res == "amazon"


def test_get_scraper_factory():
    """Verify factory returns appropriate scraper instances."""
    assert isinstance(get_scraper("amazon"), AmazonScraper)
    assert isinstance(get_scraper("flipkart"), FlipkartScraper)
    assert isinstance(get_scraper("casio"), CasioScraper)
    assert isinstance(get_scraper("myntra"), MyntraScraper)
    assert isinstance(get_scraper("ajio"), AjioScraper)
    assert isinstance(get_scraper("bigbasket"), BigBasketScraper)
    assert isinstance(get_scraper("blinkit"), BlinkitScraper)
    assert isinstance(get_scraper("zepto"), ZeptoScraper)
    assert isinstance(get_scraper("instamart"), InstamartScraper)

    with pytest.raises(ValueError, match="Unknown platform"):
        get_scraper("invalid_platform")


def test_base_scraper_json_ld_price_extraction():
    """BaseScraper should parse Schema.org JSON-LD price and title."""
    html = """
    <html>
      <head>
        <script type="application/ld+json">
        {
          "@context": "https://schema.org/",
          "@type": "Product",
          "name": "Sony WH-1000XM5 Wireless Headphones",
          "offers": {
            "@type": "Offer",
            "priceCurrency": "INR",
            "price": "24990",
            "availability": "https://schema.org/InStock"
          }
        }
        </script>
      </head>
      <body></body>
    </html>
    """
    scraper = AmazonScraper()
    result = scraper.parse(html, "https://amazon.in/dp/SONY123")
    assert result.title == "Sony WH-1000XM5 Wireless Headphones"
    assert result.price == 24990.0
    assert result.in_stock is True
    assert result.platform == "amazon"


def test_amazon_scraper_html_parsing():
    """Parse Amazon HTML elements with title and price selectors."""
    html = """
    <html>
      <head><title>Amazon.in</title></head>
      <body>
        <span id="productTitle">Casio G-Shock GBD-300-9DR Mens Watch</span>
        <span class="a-price aok-align-center reinventPricePriceToPayMargin priceToPay">
          <span class="a-offscreen">₹3,995.00</span>
        </span>
        <div id="availability">
          <span class="a-size-medium a-color-success">In stock</span>
        </div>
      </body>
    </html>
    """
    scraper = AmazonScraper()
    result = scraper.parse(html, "https://amazon.in/dp/B000GAYQJ0")
    assert "Casio G-Shock GBD-300" in result.title
    assert result.price == 3995.0
    assert result.in_stock is True


def test_amazon_scraper_out_of_stock():
    """Parse Amazon out of stock page."""
    html = """
    <html>
      <body>
        <span id="productTitle">Rare Vintage Casio Watch</span>
        <div id="availability">
          <span>Currently unavailable. We don't know when or if this item will be back in stock.</span>
        </div>
      </body>
    </html>
    """
    scraper = AmazonScraper()
    result = scraper.parse(html, "https://amazon.in/dp/B000GAYQJ0")
    assert result.title == "Rare Vintage Casio Watch"
    assert result.in_stock is False


def test_flipkart_scraper_html_parsing():
    """Parse Flipkart HTML elements."""
    html = """
    <html>
      <body>
        <span class="B_NuCI">Apple iPhone 15 (Black, 128 GB)</span>
        <div class="_30jeq3 _16J030">₹49,999</div>
      </body>
    </html>
    """
    scraper = FlipkartScraper()
    result = scraper.parse(html, "https://flipkart.com/item")
    assert "Apple iPhone 15" in result.title
    assert result.price == 49999.0
    assert result.in_stock is True


def test_casio_scraper_html_parsing():
    """Parse Casio Bhawar store HTML."""
    html = """
    <html>
      <head>
        <meta property="og:title" content="CASIO G-SHOCK GBD-300-9DR WATCH" />
      </head>
      <body>
        <h1 class="product__title">CASIO G-SHOCK GBD-300-9DR WATCH</h1>
        <span class="price-item price-item--sale">₹ 3,995</span>
      </body>
    </html>
    """
    scraper = CasioScraper()
    result = scraper.parse(html, "https://casiostore.bhawar.com/products/casio-gbd-300")
    assert "GBD-300" in result.title
    assert result.price == 3995.0
    assert result.in_stock is True


@pytest.mark.asyncio
async def test_casio_search_suggest_model_validation():
    """Ensure search_suggest rejects unrelated models (e.g. GBD-200) when searching for GBD-300."""
    scraper = CasioScraper()
    
    mock_resp_mismatched = MagicMock()
    mock_resp_mismatched.status_code = 200
    mock_resp_mismatched.json.return_value = {
        "resources": {
            "results": {
                "products": [
                    {
                        "title": "GBD-200UU-9",
                        "price": "12995.00",
                        "available": True,
                        "url": "/products/casio-g-shock-gbd-200uu-9dr-white-digital-mens-watch?_pos=1&_psq=g+shock+gbd+300+9dr",
                    }
                ]
            }
        }
    }

    with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
        mock_get.return_value = mock_resp_mismatched
        # Searching for GBD-300 should NOT match GBD-200UU-9
        res = await scraper._search_suggest("casio-g-shock-gbd-300-9dr-watch")
        assert res is None

    mock_resp_matching = MagicMock()
    mock_resp_matching.status_code = 200
    mock_resp_matching.json.return_value = {
        "resources": {
            "results": {
                "products": [
                    {
                        "title": "GBD-300-7",
                        "price": "12995.00",
                        "available": True,
                        "url": "/products/casio-g-shock-gbd-300-7dr-watch?_pos=1&_psq=gbd-300",
                    }
                ]
            }
        }
    }

    with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
        mock_get.return_value = mock_resp_matching
        # Searching for GBD-300 SHOULD match GBD-300-7
        res2 = await scraper._search_suggest("casio-g-shock-gbd-300-9dr-watch")
        assert res2 is not None
        assert "GBD-300" in res2.title
        assert res2.price == 12995.0


@pytest.mark.asyncio
async def test_scrape_out_of_stock_returns_valid_result():
    """Verify that scrape() returns a valid ScrapeResult for out of stock products instead of crashing."""
    scraper = AmazonScraper(Settings())
    html_out_of_stock = """
    <html>
      <head><title>Test Out of Stock Wireless Mouse</title></head>
      <body>
        <span id="productTitle">Logitech MX Master 3S Wireless Mouse</span>
        <div id="availability">
          <span class="a-size-medium a-color-price">Currently unavailable.</span>
          <span>We don't know when or if this item will be back in stock.</span>
        </div>
      </body>
    </html>
    """

    with patch.object(scraper, "_static_fetch", new_callable=AsyncMock) as mock_fetch:
        mock_fetch.return_value = html_out_of_stock
        result = await scraper.scrape("https://www.amazon.in/dp/B0B4")
        assert result.title == "Logitech MX Master 3S Wireless Mouse"
        assert result.price is None
        assert result.in_stock is False
        assert result.platform == "amazon"


@pytest.mark.asyncio
async def test_elitehubs_scraper_in_stock_and_out_of_stock():
    """Verify EliteHubsScraper correctly parses Shopify .js responses for prices and availability."""
    scraper = EliteHubsScraper()

    mock_js_resp = MagicMock()
    mock_js_resp.status_code = 200
    mock_js_resp.json.return_value = {
        "title": "Crucial P3 1TB NVMe SSD",
        "price": 464500,
        "available": True,
        "variants": [{"title": "Default", "price": 464500, "available": True}],
    }

    with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
        mock_get.return_value = mock_js_resp
        res = await scraper.scrape("https://elitehubs.com/products/crucial-p3-1tb-ssd")
        assert res.title == "Crucial P3 1TB NVMe SSD"
        assert res.price == 4645.0
        assert res.in_stock is True
        assert res.platform == "elitehubs"


@pytest.mark.asyncio
async def test_computech_scraper():
    """Verify ComputechScraper parses JSON-LD price and in-stock status."""
    scraper = ComputechScraper()

    fake_html = """
    <html>
      <head>
        <script type="application/ld+json">
        {
          "@context": "https://schema.org/",
          "@type": "Product",
          "name": "Cosmic Byte Blitz Controller",
          "offers": {
            "@type": "Offer",
            "price": "1699.00",
            "availability": "https://schema.org/InStock"
          }
        }
        </script>
      </head>
      <body><h1>Cosmic Byte Blitz Controller</h1></body>
    </html>
    """

    with patch.object(scraper, "_static_fetch", new_callable=AsyncMock) as mock_fetch:
        mock_fetch.return_value = fake_html
        res = await scraper.scrape("https://computechstore.in/product/blitz/")
        assert res.title == "Cosmic Byte Blitz Controller"
        assert res.price == 1699.0
        assert res.in_stock is True
        assert res.platform == "computech"


@pytest.mark.asyncio
async def test_gameloot_scraper_out_of_stock():
    """Verify GameLootScraper parses OutOfStock JSON-LD status."""
    scraper = GameLootScraper()

    fake_html = """
    <html>
      <head>
        <script type="application/ld+json">
        {
          "@context": "https://schema.org/",
          "@type": "Product",
          "name": "Crucial 8GB DDR4 RAM",
          "offers": [{
            "@type": "Offer",
            "price": "2999",
            "availability": "https://schema.org/OutOfStock"
          }]
        }
        </script>
      </head>
      <body>
        <div class="stock out-of-stock">SOLD OUT</div>
      </body>
    </html>
    """

    with patch.object(scraper, "_static_fetch", new_callable=AsyncMock) as mock_fetch:
        mock_fetch.return_value = fake_html
        res = await scraper.scrape("https://gameloot.in/shop/ram/")
        assert res.title == "Crucial 8GB DDR4 RAM"
        assert res.price is None
        assert res.in_stock is False
        assert res.platform == "gameloot"


@pytest.mark.asyncio
async def test_genesispc_scraper():
    """Verify GenesisPCScraper parses Shopify JSON with variants correctly."""
    scraper = GenesisPCScraper()

    fake_json = {
        "product": {
            "title": "8BitDo Ultimate 2C Wireless Controller",
            "variants": [
                {
                    "id": 45104209264693,
                    "title": "Mint Green",
                    "price": "2499.00",
                    "available": True,
                },
                {
                    "id": 45104209264694,
                    "title": "Purple",
                    "price": "2699.00",
                    "available": False,
                }
            ]
        }
    }

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = fake_json

    with patch("httpx.AsyncClient.get", AsyncMock(return_value=mock_resp)):
        res = await scraper.scrape("https://www.genesispc.in/products/8bitdo-ultimate-2c?variant=45104209264693")
        assert "Mint Green" in res.title
        assert res.price == 2499.0
        assert res.in_stock is True
        assert res.platform == "genesispc"


def test_normalize_product_url_variant_and_tracking_params():
    """Verify normalize_product_url preserves essential variant IDs while dropping tracking garbage."""
    raw_genesis = (
        "https://www.genesispc.in/products/8bitdo-controller?variant=45104209264693"
        "&country=IN&currency=INR&utm_medium=product_sync&utm_source=google&gad_source=1"
        "&gbraid=0AAAABCjh_Z3IoeEoexgUPUnMFfjK7zw9r"
    )
    norm_genesis = normalize_product_url(raw_genesis)
    assert norm_genesis == "https://www.genesispc.in/products/8bitdo-controller?variant=45104209264693"

    raw_casio = "https://casiostore.bhawar.com/products/casio-g-shock-gbd-h2000?_pos=1&_fid=50aa19687&_ss=c"
    norm_casio = normalize_product_url(raw_casio)
    assert norm_casio == "https://casiostore.bhawar.com/products/casio-g-shock-gbd-h2000"

    raw_flipkart_hyperlocal = (
        "https://www.flipkart.com/hyperlocal-preview-page?marketplace=HYPERLOCAL"
        "&originalUrl=%2Fmi-power-bank%2Fp%2Fitm123%3Fpid%3DPWB123XYZ%26lid%3DLST123"
    )
    norm_fk = normalize_product_url(raw_flipkart_hyperlocal)
    assert "https://www.flipkart.com/mi-power-bank/p/itm123?pid=PWB123XYZ" in norm_fk


@pytest.mark.asyncio
async def test_amazon_bot_challenge_detection_and_skips_httpx():
    """Verify Amazon <html class='a-no-js'> 3.7KB soft-block is rejected and skips redundant httpx retries."""
    from scrapers import get_scraper

    scraper = get_scraper("amazon")
    stub_html = '<html class="a-no-js" lang="en-us"><head><title dir="ltr">Amazon.in</title></head><body></body></html>' + (" " * 3650)
    assert scraper._is_bot_challenge(stub_html, "amazon") is True

    mock_scrapling_resp = MagicMock(status=200, html_content=stub_html, body=stub_html.encode())
    with patch("scrapling.Fetcher.get", return_value=mock_scrapling_resp), \
         patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_httpx_get, \
         patch.object(scraper, "_polite_delay", new_callable=AsyncMock):
        html = await scraper._static_fetch("https://www.amazon.in/dp/B0F7R82LHJ")
        assert html is None
        mock_httpx_get.assert_not_called()


@pytest.mark.asyncio
async def test_elitehubs_429_triggers_cooldown_without_fallback_cascade():
    """Verify HTTP 429 on EliteHubs .js stops immediately and engages domain cooldown."""
    from scrapers.base import ScrapeError

    EliteHubsScraper._rate_limited_until = 0.0
    scraper = EliteHubsScraper()

    resp_429 = MagicMock(status_code=429, headers={"Retry-After": "90"})
    try:
        with patch("httpx.AsyncClient.get", AsyncMock(return_value=resp_429)) as mock_get, \
             patch.object(scraper, "_static_fetch", new_callable=AsyncMock) as mock_static:
            with pytest.raises(ScrapeError, match="429"):
                await scraper.scrape("https://elitehubs.com/products/crucial-p3-1tb")
            assert mock_get.call_count == 1
            mock_static.assert_not_called()

            # Second call within cooldown raises immediately without making any HTTP request
            mock_get.reset_mock()
            with pytest.raises(ScrapeError, match="cooldown"):
                await scraper.scrape("https://elitehubs.com/products/lenovo-8gb-ram")
            mock_get.assert_not_called()
    finally:
        EliteHubsScraper._rate_limited_until = 0.0


@pytest.mark.asyncio
async def test_casio_rate_limit_and_radar_catalog_deduplication():
    """Verify Casio 429 triggers non-blocking cooldown and StealRadar deduplicates catalog scans across rules."""
    from radar import StealRadar
    from radar_rules import RadarRule

    CasioScraper._rate_limited_until = 0.0
    scraper = CasioScraper()
    resp_429 = MagicMock(status_code=429, headers={"Retry-After": "60"})
    try:
        with patch("httpx.AsyncClient.get", AsyncMock(return_value=resp_429)) as mock_get:
            res = await scraper._safe_get(MagicMock(get=mock_get), "https://casiostore.bhawar.com/collections/silent-sale/products.json")
            assert res is None
            assert CasioScraper.is_rate_limited() is True
    finally:
        CasioScraper._rate_limited_until = 0.0

    # Verify StealRadar deduplicates catalog scans across multiple Casio rules in one scan_all pass
    radar = StealRadar()
    radar.init = AsyncMock()
    radar.db = MagicMock()
    radar.db.get_custom_rules = AsyncMock(return_value=[])
    radar.db.is_deal_recently_notified = AsyncMock(return_value=True)

    r1 = RadarRule(name="R50", category="Watches", query="g-shock", brand="Casio", platforms=["casio"], min_discount=50.0, is_active=True)
    r2 = RadarRule(name="R70", category="Watches", query="casio watch", brand="Casio", platforms=["casio"], min_discount=70.0, is_active=True)

    with patch("radar.DEFAULT_RADAR_RULES", [r1, r2]), \
         patch("radar.SUPERCOIN_CATEGORY_RULES", []), \
         patch("scrapers.casio.CasioScraper.scan_catalog_deals", new_callable=AsyncMock, return_value=[]) as mock_cat:
        await radar.scan_all(only_platforms=["casio"])
        assert mock_cat.await_count == 1


@pytest.mark.asyncio
async def test_browser_session_lock_reaps_on_cancel_and_js_fetch_skips_playwright_after_stealth_block():
    """Verify browser_session_lock reaps drivers on cancellation and _js_fetch skips Playwright on challenge."""
    from scrapers import get_scraper
    from scrapers.base import browser_session_lock

    with patch("scrapers.base.cleanup_orphan_browser_drivers", return_value=1) as mock_reap:
        with pytest.raises(RuntimeError, match="aborted"):
            async with browser_session_lock():
                raise RuntimeError("aborted")
        mock_reap.assert_called_once_with(force=True)

    scraper = get_scraper("amazon")
    stub_html = '<html class="a-no-js" lang="en-us"><head><title dir="ltr">Amazon.in</title></head><body></body></html>' + (" " * 5500)
    mock_stealth_resp = MagicMock(status=200, html_content=stub_html, body=stub_html.encode())
    with patch("scrapling.StealthyFetcher.async_fetch", AsyncMock(return_value=mock_stealth_resp)), \
         patch("playwright.async_api.async_playwright") as mock_pw, \
         patch("scrapers.base.cleanup_orphan_browser_drivers", return_value=0) as mock_reap:
        html = await scraper._js_fetch("https://www.amazon.in/dp/B0F7R82LHJ")
        assert html is None
        mock_pw.assert_not_called()
        mock_reap.assert_called_once_with(force=True)


@pytest.mark.asyncio
async def test_myntra_scan_deals_accepts_brands_list_and_disable_browser_fallback(monkeypatch):
    """Verify MyntraScraper.scan_deals handles brands=[...] keyword arg and DISABLE_BROWSER_FALLBACK skips Chromium."""
    import json
    from curl_cffi import requests as c_requests

    myntra = MyntraScraper()
    payload = {
        "searchData": {
            "results": {
                "products": [
                    {
                        "brand": "Puma",
                        "product": "Velocity Nitro",
                        "price": 3200,
                        "mrp": 8000,
                        "landingPageUrl": "shoes/puma/velocity/123/buy",
                    },
                    {
                        "brand": "Nike",
                        "product": "Downshifter",
                        "price": 1800,
                        "mrp": 4500,
                        "landingPageUrl": "shoes/nike/downshifter/456/buy",
                    },
                ]
            }
        }
    }
    html_myx = f"<html><script>window.__myx = {json.dumps(payload)};</script></html>"
    mock_resp = MagicMock(status_code=200, text=html_myx)

    with patch.object(c_requests, "get", return_value=mock_resp):
        deals = await myntra.scan_deals(query="sneakers", min_discount=50.0, brands=["Puma"])
        assert len(deals) == 1
        assert deals[0]["scraped_brand"] == "Puma"
        assert deals[0]["price"] == 3200.0

    monkeypatch.setenv("DISABLE_BROWSER_FALLBACK", "1")
    amazon = get_scraper("amazon")
    with patch("scrapling.StealthyFetcher.async_fetch") as mock_stealth, \
         patch("playwright.async_api.async_playwright") as mock_pw:
        html = await amazon._js_fetch("https://www.amazon.in/dp/B0F7R82LHJ")
        assert html is None
        mock_stealth.assert_not_called()
        mock_pw.assert_not_called()


@pytest.mark.asyncio
async def test_sibling_scrapers_ignore_related_cards_and_disable_browser_fallback(monkeypatch):
    """Verify Computech/GameLoot/GenesisPC ignore related-card OOS text and Flipkart respects DISABLE_BROWSER_FALLBACK."""
    woo_html = """
    <html><body>
      <div class="summary entry-summary">
        <h1 class="product_title">Hero SSD 1TB</h1>
        <p class="price"><span class="amount">₹5,499</span></p>
        <button class="single_add_to_cart_button">Add to cart</button>
      </div>
      <section class="related products">
        <div class="out-of-stock">Sold out - Out of stock</div>
        <span class="amount">₹499</span>
      </section>
    </body></html>
    """
    for cls in (ComputechScraper, GameLootScraper):
        sc = cls()
        with patch.object(sc, "_static_fetch", AsyncMock(return_value=woo_html)):
            res = await sc.scrape(f"https://{sc.platform}.in/product/hero-ssd/")
            assert res.in_stock is True
            assert res.price == 5499.0

    genesis = GenesisPCScraper()
    gen_html = """
    <html><body>
      <product-info>
        <h1 class="product__title">Hero Mouse</h1>
        <span class="price-item price-item--regular">₹2,999</span>
        <button type="submit" name="add" class="product-form__submit">Add to cart</button>
      </product-info>
      <product-recommendations>
        <div class="card__information">
          <span class="price-item price-item--sale">₹299</span>
          <button disabled>Sold out</button>
        </div>
      </product-recommendations>
    </body></html>
    """
    res_g = genesis.parse(gen_html, "https://www.genesispc.in/products/hero-mouse")
    assert res_g.in_stock is True
    assert res_g.price == 2999.0

    monkeypatch.setenv("DISABLE_BROWSER_FALLBACK", "1")
    flipkart = FlipkartScraper()
    with patch.object(flipkart, "_static_fetch", AsyncMock(return_value="<html><body></body></html>")), \
         patch("scrapers.flipkart.async_playwright") as mock_fk_pw:
        deals = await flipkart.scan_deals(query="casio", min_discount=50.0, brand="Casio")
        assert deals == []
        mock_fk_pw.assert_not_called()


def test_instamart_domain_normalization_and_fallback_titles():
    """Ensure instamart.in is detected, normalized cleanly, and fallback titles skip /pn/ /item/."""
    from scrapers import extract_fallback_title

    assert detect_platform("https://instamart.in/item/YOTQG6T0Q2?share=true") == "instamart"
    assert (
        normalize_product_url("https://instamart.in/item/YOTQG6T0Q2?share=true", "instamart")
        == "https://instamart.in/item/YOTQG6T0Q2"
    )
    assert (
        normalize_product_url("https://instamart.in/item/YOTQG6T0Q2?share=true#pincodes=635109,560103", "instamart")
        == "https://instamart.in/item/YOTQG6T0Q2#pincodes=635109,560103"
    )
    assert extract_fallback_title(
        "https://www.zepto.com/pn/gopro-hero12-bundle-pack-includes-hero12-action-camera/pvid/9d615398-529a-4a16-8164-4d3242e70cd4",
        "zepto",
    ) == "Gopro Hero12 Bundle Pack Includes Hero12 Action Camera"
    assert extract_fallback_title("https://instamart.in/item/YOTQG6T0Q2", "instamart") == "Tracked Product (Instamart)"


@pytest.mark.asyncio
async def test_instamart_initial_state_parsing_and_multi_pincode(monkeypatch):
    """Verify InstamartScraper extracts ___INITIAL_STATE___ pricing and picks lowest in-stock pincode."""
    import json

    def make_state_html(store_id: str, svc: str, in_stock: bool, offer_units: str) -> str:
        state = {
            "storeDetailsV2": {
                "storeId": store_id,
                "primaryStore": {
                    "id": store_id,
                    "orderabilityDetails": {"serviceabilityStatus": svc},
                },
            },
            "productV2": {
                "inError": False,
                "itemData": {
                    "displayName": "SANDISK 1TB Portable SSD (Black)",
                    "inStock": in_stock,
                    "isAvail": True,
                    "variations": [
                        {
                            "displayName": "SANDISK 1TB Portable SSD (Black)",
                            "inventory": {"inStock": in_stock},
                            "price": {
                                "mrp": {"currencyCode": "INR", "units": "20800", "nanos": 0},
                                "offerPrice": {"currencyCode": "INR", "units": offer_units, "nanos": 0},
                            },
                        }
                    ],
                },
            },
        }
        return f"<html><body><script>window.___INITIAL_STATE___ = {json.dumps(state)};</script></body></html>"

    scraper = InstamartScraper()
    in_stock_html = make_state_html("1405010", "SERVICEABILITY_STATUS_SERVICEABLE", True, "11500")
    parsed_in = scraper.parse(in_stock_html, "https://instamart.in/item/YOTQG6T0Q2")
    assert parsed_in.in_stock is True
    assert parsed_in.price == 11500.0
    assert parsed_in.title == "SANDISK 1TB Portable SSD (Black)"

    non_svc_html = make_state_html("1392421", "SERVICEABILITY_STATUS_NON_SERVICEABLE", True, "12600")
    parsed_non = scraper.parse(non_svc_html, "https://instamart.in/item/YOTQG6T0Q2")
    assert parsed_non.in_stock is False

    def fake_get(url, cookies=None, **kwargs):
        ul = (cookies or {}).get("userLocation", "")
        if "635109" in ul:
            return MagicMock(status_code=200, headers={}, text=in_stock_html)
        oos_html = make_state_html("1382254", "SERVICEABILITY_STATUS_SERVICEABLE", False, "12600")
        return MagicMock(status_code=200, headers={}, text=oos_html)

    with patch("scrapers.instamart.cffi_requests.get", side_effect=fake_get):
        res = await scraper.scrape("https://instamart.in/item/YOTQG6T0Q2")
        assert res.in_stock is True
        assert res.price == 11500.0
        assert "635109 Hosur: ₹11,500" in res.title
        assert "560103 Bellandur: OOS" in res.title
        assert "560038 Indiranagar: OOS" in res.title


@pytest.mark.asyncio
async def test_zepto_fails_fast_on_aws_waf_challenge():
    """ZeptoScraper must fail fast with ScrapeError on AWS WAF 202 challenges without solving/bypassing."""
    zepto = ZeptoScraper()
    waf_html = "<script>window.awsWafCookieDomainList = ['zepto.com'];</script>"
    waf_resp = MagicMock(status_code=202, headers={"x-amzn-waf-action": "challenge"}, text=waf_html)

    with patch("scrapers.zepto.cffi_requests.get", return_value=waf_resp), \
         patch.object(zepto, "_static_fetch", AsyncMock()) as mock_static:
        with pytest.raises(ScrapeError, match="AWS WAF anti-bot challenge"):
            await zepto.scrape("https://www.zepto.com/pn/gopro-hero12/pvid/123")
        mock_static.assert_not_called()


def test_myntra_pdp_parser_and_mailers_normalization():
    """Verify MyntraScraper extracts window.__myx.pdpData and normalizes /mailers/ URLs."""
    import json
    from scrapers import extract_fallback_title

    raw_url = "https://www.myntra.com/mailers/sports-shoes/new-balance/new-balance-men-more-v6-sports-shoes/38759971/buy?utm_source=test"
    assert normalize_product_url(raw_url, "myntra") == "https://www.myntra.com/sports-shoes/new-balance/new-balance-men-more-v6-sports-shoes/38759971/buy"
    assert extract_fallback_title(raw_url, "myntra") == "Sports Shoes"

    myx = {
        "pdpData": {
            "name": "Men MORE V6 Sports Shoes",
            "brand": {"name": "New Balance"},
            "price": {"mrp": 14999, "discounted": 9999},
            "flags": {"outOfStock": False},
            "sizes": [{"label": "9", "available": True}, {"label": "10", "available": False}],
        }
    }
    html = f"<html><script>window.__myx = {json.dumps(myx)};</script></html>"
    res = MyntraScraper().parse(html, "https://www.myntra.com/sports-shoes/new-balance/38759971/buy")
    assert res.title == "New Balance Men MORE V6 Sports Shoes"
    assert res.price == 9999.0
    assert res.in_stock is True

    maint_html = "<html><title>Site Maintenance</title><body><h1>Oops! Something went wrong</h1></body></html>"
    assert BaseScraper._is_bot_challenge(maint_html, "myntra") is True


@pytest.mark.asyncio
async def test_elitehubs_curl_cffi_and_casio_min_cooldown():
    """Verify EliteHubsScraper uses curl_cffi Chrome TLS impersonation and Casio enforces >=180s 429 cooldown."""
    import json
    import time

    EliteHubsScraper._rate_limited_until = 0.0
    eh = EliteHubsScraper()
    payload = {"title": "Crucial P3 1TB NVMe", "available": True, "price": 549900, "variants": [{"available": True, "price": 549900}]}
    ok_resp = MagicMock(status_code=200, headers={}, text=json.dumps(payload))

    with patch("scrapers.elitehubs.cffi_requests.get", return_value=ok_resp) as mock_get:
        res = await eh.scrape("https://elitehubs.com/products/crucial-p3-1tb-nvme")
        assert res.in_stock is True
        assert res.price == 5499.0
        assert mock_get.call_args.kwargs.get("impersonate") == "chrome124"

    CasioScraper._rate_limited_until = 0.0
    before = time.monotonic()
    CasioScraper.mark_rate_limited(30)
    assert CasioScraper._rate_limited_until >= before + 175.0
    CasioScraper._rate_limited_until = 0.0






