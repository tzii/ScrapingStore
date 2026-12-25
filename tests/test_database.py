"""
Tests for the DatabaseManager module.
"""

from datetime import datetime, timezone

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


def test_one_save_applies_its_rows_in_order_and_never_rewinds(db_manager):
    """All rows go to SQLite in one statement: each must still be judged on its own."""

    def seen(source_id, price, day, **fields):
        return Product(
            name=f"Product {source_id}",
            source_id=source_id,
            source_url="http://test.com",
            price=price,
            scraped_at=datetime(2026, 9, day, tzinfo=timezone.utc),
            **fields,
        )

    db_manager.save_products([seen("newer", 10.0, 5), seen("older", 10.0, 5, categories=["RPG"])])
    db_manager.save_products(
        [
            seen("newer", None, 6),
            seen("older", 99.0, 4),
            seen("added", 0.0, 6, categories=["Action", "RPG"]),
            seen("twice", 1.0, 6),
            seen("twice", 2.0, 6),
            seen("rewound", 3.0, 6),
            seen("rewound", 4.0, 5),
        ]
    )

    saved = {p.source_id: p for p in db_manager.get_all_products()}
    assert {key: (p.price, p.price_minor) for key, p in saved.items()} == {
        "newer": (None, None),
        "older": (10.0, 1000),
        "added": (0.0, 0),
        "twice": (2.0, 200),
        "rewound": (3.0, 300),
    }
    assert saved["newer"].price_status == "missing"
    assert saved["older"].categories == ["RPG"]
    assert saved["added"].categories == ["Action", "RPG"]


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
