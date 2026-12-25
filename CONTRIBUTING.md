# Contributing to ScrapingStore

Thank you for your interest in contributing!

## Development setup

1. Create and activate a virtual environment with Python 3.10 or newer.
2. Install the package with development extras: `pip install -e ".[dev]"`.
3. Install Chromium for the browser tests: `python -m playwright install chromium`.
4. Optionally install the Git hooks: `pre-commit install`.

## Checks

CI runs these on every pull request. Run them before you open one:

```bash
ruff check scrapingstore tests scripts
ruff format --check scrapingstore tests scripts
mypy scrapingstore
pytest --run-browser --cov=scrapingstore
```

`pre-commit run --all-files` runs Ruff, Ruff's formatter and mypy with the same versions CI uses. Without `--run-browser`, pytest skips the real-Chromium report tests. Add `-n auto` to run the tests in parallel, as CI does; on Python 3.12 or newer, `COVERAGE_CORE=sysmon` makes coverage much cheaper.

CI also builds the source and wheel distributions, installs the wheel into fresh environments on Linux and Windows (Python 3.10 and 3.13), and runs `scripts/wheel_smoke.py` outside the checkout. Run that script only after installing the wheel into a clean environment.

## Pull requests

1. Fork the repo and create a feature branch.
2. Make your changes and add tests for new behavior.
3. Run the checks above.
4. Add an entry to `CHANGELOG.md` for user-visible changes.
5. Submit a PR.

## Demo report and README previews

The GitHub Pages report in `docs/index.html` is built from the deterministic simulated store (`MockMarket`, seed 42), not from a live collection. After changing the report template or analytics, rebuild it and the README screenshots:

```bash
python -m scripts.refresh_demo
python -m scripts.capture_readme
```

Commit the regenerated `docs/index.html` and `assets/report*.png` with the change that caused them.
