"""
Tests for the StaticScraper module.
"""

from unittest.mock import Mock, patch

import pytest
from bs4 import BeautifulSoup

from scraper.product_scraper import StaticScraper


@pytest.fixture
def mock_response(sample_html_bytes):
    mock = Mock()
    mock.status_code = 200
    mock.content = sample_html_bytes
    mock.raise_for_status = Mock()
    return mock


@patch("scraper.product_scraper.StaticScraper._create_session")
def test_static_scraper_parses_products(mock_session, mock_response):
    """Test that scraper correctly parses multiple products from HTML."""
    session = Mock()
    session.get.return_value = mock_response
    mock_session.return_value = session

    scraper = StaticScraper(base_url="http://test.com", delay=0)
    products = scraper.scrape(max_pages=1).products

    assert [(p.name, p.price, p.availability, p.image_url) for p in products] == [
        ("Zelda: Breath of the Wild", 59.99, "In Stock", "zelda.jpg"),
        ("Mario Kart 8 Deluxe", 49.99, "In Stock", "mario.jpg"),
        ("Metal Gear Solid V", 29.99, "Out of Stock", "mgs.jpg"),
    ]


@patch("scraper.product_scraper.StaticScraper._create_session")
def test_static_scraper_empty_page(mock_session, empty_html_bytes):
    """Test scraper handles empty pages gracefully."""
    session = Mock()
    mock_resp = Mock()
    mock_resp.status_code = 200
    mock_resp.content = empty_html_bytes
    mock_resp.raise_for_status = Mock()
    session.get.return_value = mock_resp
    mock_session.return_value = session

    scraper = StaticScraper(base_url="http://test.com", delay=0)
    products = scraper.scrape(max_pages=1).products

    assert len(products) == 0


@patch("scraper.product_scraper.StaticScraper._create_session")
def test_static_scraper_stops_after_consecutive_empty(mock_session):
    """Test scraper stops after 3 unrecognized pages."""
    session = Mock()
    mock_resp = Mock()
    mock_resp.status_code = 200
    mock_resp.content = b"<html></html>"
    mock_resp.raise_for_status = Mock()
    session.get.return_value = mock_resp
    mock_session.return_value = session

    scraper = StaticScraper(base_url="http://test.com", delay=0)
    products = scraper.scrape(max_pages=10).products

    assert len(products) == 0
    # Unrecognized pages count as failures; stop at the failure budget
    assert session.get.call_count == 3


def test_extract_price_euro_comma():
    """Test price extraction with European comma format."""
    html = '<div class="product-card"><h4>Test</h4><span class="price-wrapper">88,99 €</span></div>'
    card = BeautifulSoup(html, "html.parser").find("div")
    assert StaticScraper._extract_price(card) == 88.99


def test_extract_price_missing():
    """Test price extraction when no price is present."""
    html = '<div class="product-card"><h4>Test</h4>No price here</div>'
    card = BeautifulSoup(html, "html.parser").find("div")
    assert StaticScraper._extract_price(card) is None


def test_extract_availability_unknown():
    html = '<div class="product-card"><h4>Test</h4>Something else</div>'
    card = BeautifulSoup(html, "html.parser").find("div")
    assert StaticScraper._extract_availability(card) == "Unknown"


@patch("scraper.product_scraper.StaticScraper._create_session")
def test_static_scraper_error_skips_page(mock_session):
    """Test that a failing page is skipped instead of retried in a tight loop."""
    session = Mock()
    session.get.side_effect = Exception("Connection error")
    mock_session.return_value = session

    scraper = StaticScraper(base_url="http://test.com", delay=0)
    products = scraper.scrape(max_pages=1).products

    assert products == []
    # Page counter advances on error, so with max_pages=1 only one request is made
    assert session.get.call_count == 1
