"""
Tests for the data cleaning pipeline.
"""

from cleaning.data_cleaner import clean_products
from models import Product


def test_clean_preserves_valid_data():
    """Test that already-valid data passes through unchanged."""
    p = Product(
        source_url="http://test.com",
        name="Test Product",
        price=59.99,
        availability="In Stock",
    )
    cleaned = clean_products([p])
    assert len(cleaned) == 1
    assert cleaned[0].price == 59.99
    assert cleaned[0].availability == "In Stock"
    assert cleaned[0].name == "Test Product"


def test_clean_availability_unknown_fallback():
    """Test that unrecognized availability becomes Unknown."""
    p = Product(
        source_url="http://test.com",
        name="Test",
        availability="Random String",
    )
    cleaned = clean_products([p])
    assert cleaned[0].availability == "Unknown"


def test_clean_handles_zero_price():
    """Test that zero prices are preserved (not treated as errors)."""
    p = Product(source_url="http://test.com", name="Free Item", price=0.0)
    cleaned = clean_products([p])
    assert cleaned[0].price == 0.0
