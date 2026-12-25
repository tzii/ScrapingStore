"""
Tests for the DatabaseManager module.
"""

from models import Product


def test_upsert_updates_all_mutable_fields(db_manager):
    """Upserts should not leave stale metadata behind."""
    original = Product(
        name="Product",
        source_id="stable-2",
        source_url="http://example.test/old-listing",
        price=10.0,
        currency="EUR",
        category="Old",
        rating=1.0,
    )
    updated = Product(
        name="Product",
        source_id="stable-2",
        source_url="http://example.test/new-listing",
        price=12.0,
        currency="USD",
        availability="In Stock",
        image_url="new.jpg",
        category="New",
        rating=4.5,
    )

    db_manager.save_products([original])
    db_manager.save_products([updated])

    (saved,) = db_manager.get_all_products()
    assert saved.price == 12.0
    assert saved.source_url == "http://example.test/new-listing"
    assert saved.currency == "USD"
    assert saved.availability == "In Stock"
    assert saved.image_url == "new.jpg"
    assert saved.category == "New"
    assert saved.rating == 4.5


def test_get_products_df(db_manager):
    """Test retrieving products as a DataFrame."""
    products = [
        Product(name="P1", source_url="http://test.com", price=10.0),
        Product(name="P2", source_url="http://test.com", price=20.0),
    ]
    db_manager.save_products(products)

    df = db_manager.get_products_df()
    assert len(df) == 2
    assert "name" in df.columns
    assert "price" in df.columns


def test_export_powerbi_creates_parent_directory(db_manager, tmp_path):
    """Exporting to a nested path should create missing directories."""
    db_manager.save_products([Product(name="P1", source_url="u1", price=10)])
    output_file = tmp_path / "nested" / "export.csv"

    assert db_manager.export_for_powerbi(str(output_file)) is True
    assert output_file.exists()


def test_save_empty_list(db_manager):
    """Test that saving an empty list is a no-op."""
    db_manager.save_products([])
    assert db_manager.get_all_products() == []


def test_export_empty_database_returns_false(db_manager, tmp_path):
    output_file = tmp_path / "export.csv"

    assert db_manager.export_for_powerbi(str(output_file)) is False
    assert not output_file.exists()
