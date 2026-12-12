"""
Shared test fixtures for ScrapingStore test suite.
"""

import os
from pathlib import Path

import pytest

from database import DatabaseManager
from models import Product

SAMPLE_HTML = """
<html>
    <body>
        <div class="product-card">
            <h4>Zelda: Breath of the Wild</h4>
            <img src="zelda.jpg">
            <div class="price-wrapper">59,99 €</div><span class="availability">In Stock</span>
        </div>
        <div class="product-card">
            <h4>Mario Kart 8 Deluxe</h4>
            <img src="mario.jpg">
            <div class="price-wrapper">49,99 €</div><span class="availability">In Stock</span>
        </div>
        <div class="product-card">
            <h4>Metal Gear Solid V</h4>
            <img src="mgs.jpg">
            <div class="price-wrapper">29,99 €</div><span class="availability">Out of Stock</span>
        </div>
    </body>
</html>
"""

REPO_RUNS_DIR = Path(__file__).resolve().parents[1] / "data" / "runs"
_RUNS_AT_START = pytest.StashKey[set]()


def _run_files() -> set[str]:
    return {p.name for p in REPO_RUNS_DIR.iterdir()} if REPO_RUNS_DIR.is_dir() else set()


def _parallel_worker() -> bool:
    """True inside a pytest-xdist worker, where other tests may write at the same time."""
    return bool(os.environ.get("PYTEST_XDIST_WORKER"))


@pytest.fixture(autouse=True)
def _keep_repo_data_runs_untouched():
    """Fail the test that writes run manifests into the checkout's data/runs.

    Only when tests run one at a time: with parallel workers a write cannot be pinned on
    one test, so the suite-level check in pytest_sessionfinish reports it instead.
    """
    if _parallel_worker():
        yield
        return
    before = _run_files()
    yield
    added = sorted(_run_files() - before)
    assert not added, f"test wrote {len(added)} file(s) into {REPO_RUNS_DIR}: {added}"


@pytest.fixture(autouse=True)
def _no_network_robots_txt(monkeypatch):
    """`scrape` checks robots.txt first; tests answer "no robots.txt" instead of the network.

    Robots tests pass their own fetch function to RobotsPolicy, so this does not hide them.
    """
    monkeypatch.setattr(
        "scrapingstore.transport.rate_limit._fetch_robots_txt",
        lambda url, user_agent, timeout: (404, ""),
    )


def pytest_sessionstart(session):
    session.config.stash[_RUNS_AT_START] = _run_files()


def pytest_sessionfinish(session, exitstatus):
    """Fail the whole run if any test, in any worker, left files in data/runs."""
    if _parallel_worker() or _RUNS_AT_START not in session.config.stash:
        return
    added = sorted(_run_files() - session.config.stash[_RUNS_AT_START])
    if added:
        reporter = session.config.pluginmanager.get_plugin("terminalreporter")
        message = f"the test run wrote {len(added)} file(s) into {REPO_RUNS_DIR}: {added}"
        if reporter is not None:
            reporter.write_line(f"ERROR: {message}", red=True)
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


EMPTY_HTML = '<html><body><p data-empty="true">No products</p></body></html>'


@pytest.fixture
def sample_html_bytes() -> bytes:
    return SAMPLE_HTML.encode("utf-8")


@pytest.fixture
def empty_html_bytes() -> bytes:
    return EMPTY_HTML.encode("utf-8")


@pytest.fixture
def db_manager():
    """In-memory database manager for testing."""
    db = DatabaseManager("sqlite://")
    db.init_db()
    yield db
    db.close()


@pytest.fixture
def sample_products() -> list[Product]:
    """A list of sample Product objects for testing."""
    return [
        Product(
            name="Zelda: Breath of the Wild",
            source_id="1",
            source_url="http://test.com",
            price=59.99,
            availability="In Stock",
            image_url="zelda.jpg",
        ),
        Product(
            name="Mario Kart 8 Deluxe",
            source_id="2",
            source_url="http://test.com",
            price=49.99,
            availability="In Stock",
            image_url="mario.jpg",
        ),
        Product(
            name="Metal Gear Solid V",
            source_id="3",
            source_url="http://test.com",
            price=29.99,
            availability="Out of Stock",
            image_url="mgs.jpg",
        ),
    ]


def pytest_addoption(parser):
    parser.addoption(
        "--run-browser",
        action="store_true",
        default=False,
        help="Run report browser tests (requires Playwright Chromium).",
    )
