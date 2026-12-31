# Repository Guidelines

## Project Structure

Save generated project documentation under `doc/` and diagrams under `doc/diagrams/`. Keep editable diagram sources alongside viewable exports and link them with relative paths.

Quant Ant is a research and backtesting platform for Chinese A-shares. The Python package lives in `quant/`. Use `data/` within that package for ingestion and queries, `factor/` for factor calculations, `backtest/` for simulations, and `api/` for FastAPI routes and schemas. The repository-level `data/` holds local datasets.

The React client lives in `web/src/`, with page components in `pages/` and static assets in `web/public/`. Look in `scripts/` for operational commands and `doc/tickets/` for feature requirements and acceptance criteria.

## Local Development and Builds

Run commands from the repository root with a Python 3.12 virtual environment activated. Install dependencies with `python -m pip install -e ".[dev]"` and `npm --prefix web ci`.

For a fresh setup, copy `.env.example` to `.env` and configure PostgreSQL following `README.md`. Keep credentials local. Running `scripts/bootstrap_db.sql` creates the schema and seed records. Historical market data requires a separate import or restore.

- `python -m scripts.run_api --port 8000` starts the API. Check `/healthz` to verify startup.
- `npm --prefix web run dev` starts Vite on port 5173. Run it in a second terminal while the API is running.
- `npm --prefix web run build` builds production assets in `web/dist/`.

## Coding Style

Use four spaces and `snake_case` for Python functions and modules. Ruff targets Python 3.12 with a 100-character line length. Run `ruff check quant scripts tests`, `ruff format --check quant scripts tests`, and `pyright` before submitting Python changes.

Use two spaces in JavaScript and JSX. Name React components in PascalCase and hooks in camelCase with a `use` prefix, such as `useLatestTradeDate`.

## Testing

Place pytest cases in `tests/test_*.py`. Run `python -m pytest -q` for the suite or `python -m pytest tests/test_ingestion.py` for a focused check. Colocate Vitest files with frontend code using `*.test.js` or `*.test.jsx`. Run `npm --prefix web test`. Cover changed behavior and ticket acceptance criteria. The repository sets no numeric coverage threshold.

## Commits and Pull Requests

Follow the recent `type(scope): summary` pattern, for example `feat(web): 新增策略筛选（票 92）`. Recent commits use concise Chinese summaries and optional ticket references.

In pull requests, describe the behavior change, link the relevant ticket, and list checks run and their results. Include screenshots for visible UI changes and setup steps for schema or configuration changes.
