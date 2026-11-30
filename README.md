# QuantNeeti Public (`QuantNeeti-public`)

A modular Flask + NumPy/SciPy/Statsmodels quantitative research, strategy backtesting, options pricing, portfolio analytics, and market data workbench.

> **About This Repository:** This is the clean public showcase repository extracted from the private production codebase. For security, privacy, and third-party licensing reasons, production deployment infrastructure, admin/operations tooling, authentication/email pipelines, billing & credit enforcement, private data feeds, Knowledge Base pages, and proprietary charting bundles are omitted here.
>
> **Live Platform & Documentation:** [quantneeti.com](https://www.quantneeti.com) · [Knowledge Base](https://www.quantneeti.com/knowledge-base)

---

## Core Capabilities (10 Workbench Modules)

| Tab | Module | Highlights |
| :--- | :--- | :--- |
| **Dashboard** | Market Overview & Monte Carlo | `yfinance` OHLCV data, return/drawdown/ATR statistics, GBM & Student-t forecast fan, interactive candlestick + volume chart |
| **Research** | Equity & Multi-Asset Underwriting | SEC EDGAR fundamental 0–100 scorecards (Piotroski F, Altman Z, Beneish M, reverse DCF), multi-asset scorecards, optional AI deep reports |
| **Portfolio** | Risk & Performance Studio | Transaction ledger, TWR/MWR returns, Fama-French factor regressions, Brinson attribution, stress testing, read-only broker adapters |
| **Watchlist** | Multi-Group Tracker | Organized symbol groups with live quotes, notes, and quick drill-down |
| **Chart** | Multi-Panel Chart Grid | 1×1, 2×2, and 2×3 layout persistence with built-in Plotly candlestick charts (or optional BYO charting library) |
| **News** | Pluggable News Terminal | Local 6-stage NLP cleaning/entity pipeline & deduplication with BYOK provider hooks (`NEWS_API_KEY` / `FINNHUB_API_KEY`) |
| **Macro** | Global Macro Terminal | Sovereign yields, central bank rates, CDS, ratings, economic calendar, and committed seed indicator snapshots |
| **Time Series** | Econometric Diagnostics | ARIMA/SARIMA forecasting, ADF/KPSS stationarity, Engle-Granger cointegration, GARCH/EGARCH volatility, spectral analysis |
| **Pricing Lab** | Options & Rates Pricing | Black-Scholes, Black '76, CRR Binomial, Trinomial, Heston stochastic vol, Merton jump-diffusion, Vasicek curve, Greeks & payoff builder |
| **Backtesting** | Strategy Engine & NL-to-AST | Event-driven + vectorized backtester, bias/leakage audit engine, Python codegen, and optional BYOK natural-language strategy builder |

---

## Quickstart (Zero API Keys Required)

Core backtesting, dashboard analytics (`yfinance`), options pricing, time-series econometrics, portfolio analytics, and candlestick charts run locally out of the box in single-user mode:

```bash
git clone https://github.com/dhruvium/QuantNeeti-public.git
cd QuantNeeti-public

python -m venv venv
# Windows: venv\Scripts\activate
# macOS/Linux: source venv/bin/activate

pip install -r requirements.txt
cp .env.example .env   # optional — all keys can stay empty in development
python app.py
```

Open **http://localhost:5000** in your browser.

---

## Charts & Optional Bring-Your-Own Assets

* **Default (Included):** Interactive **Plotly candlestick + volume** charts work out of the box on both the Dashboard and the Chart Grid using the `yfinance` OHLCV pipeline (`/api/tv/history`).
* **Optional TradingView Library:** TradingView's proprietary `charting_library` is excluded for licensing compliance. If you hold your own license, place the bundle in `static/vendor/charting_library/` and the frontend will detect and mount it automatically.

---

## Optional BYOK Environment Variables

All external keys in `.env.example` are empty by default and fail-soft cleanly when unset:

| Variable(s) | Purpose | Required? |
| :--- | :--- | :--- |
| `SECRET_KEY` | Flask session signing (auto-generated in dev; required in `FLASK_ENV=production`) | Prod only |
| `DEEPSEEK_BACKTEST_API_KEY` | Natural-language strategy generation (also fallback for Portfolio/Research AI) | Optional |
| `DEEPSEEK_PORTFOLIO_API_KEY` / `DEEPSEEK_RESEARCH_API_KEY` | Separate billing keys for Portfolio AI and Research AI | Optional |
| `NEWS_API_KEY` / `NEWS_API_ENDPOINT` / `FINNHUB_API_KEY` | Pluggable news feed ingestion | Optional |
| `RESEARCH_EDGAR_USER_AGENT` | Identifying User-Agent required by SEC EDGAR (`Name email@example.com`) | Optional (for EDGAR) |
| `EIA_API_KEY` / `RESEARCHBITCOIN_TOKEN` | Optional commodity inventory / BTC on-chain enrichment | Optional |
| `BINANCE_CRYPTO_ENABLED` / `BINANCE_REST_*` / `BINANCE_WS_*` | Enable live Binance REST/WS crypto feeds when configured | Optional |
| `BROKER_ENC_KEY` | Dedicated Fernet key for encrypted broker credentials at rest | Optional |

---

## Project Structure

```text
├── app.py                   # Flask entry point + embedded background workers
├── wsgi.py                  # Gunicorn WSGI entry point
├── quantlab/                # App factory, SQLite schema/migrations, security headers & CSP
├── api/                     # Modular Flask blueprints (backtests, quant, portfolio, research, macro, market_data, etc.)
├── core/                    # Quant engines (backtester, bias engine, AST/codegen, options, time series, portfolio)
├── data/                    # yfinance OHLC pipeline, SQLite candle store, EDGAR/GDELT/signal clients
├── services/                # Portfolio analytics, broker sync adapters, AI clients
├── workers/                 # Background macro & pluggable news workers
├── config/                  # Workbench limits, macro catalog, Binance/AI/research configs
├── templates/ & static/     # Dashboard SPA, Plotly/chart engines, CSS & assets
└── tests/                   # Pytest unit & integration suite
```

---

## Running Tests

```bash
pytest
```
