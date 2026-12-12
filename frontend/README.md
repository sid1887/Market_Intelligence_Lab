# Market Intelligence Lab — Frontend (Next.js 14)

The web cockpit for Market Intelligence Lab, providing the equity screener, stock tearsheets (`/stocks/[symbol]`), portfolio ledger (`/portfolio`), quantitative backtester (`/backtest`), and the multi-agent Copilot drawer.

## Architecture & Session Security
- **Server-Side BFF Proxy (`/api/v1/[...path]`, `/api/copilot/[...path]`, `/api/portfolio/[...path]`)**: Proxies authenticated requests to the FastAPI backend using server-only environment variables (`BACKEND_URL`, `MIL_API_URL`, `API_SECRET_KEY`).
- **HttpOnly Session Boundary (`/api/auth/session` + `SessionUnlockGate`)**: Auth tokens remain strictly in HttpOnly cookies—never stored in `localStorage`/`sessionStorage` or bundled into client JavaScript. `Lock session` is exposed in the shared top navigation bar across `/`, `/portfolio`, `/backtest`, and `/stocks/[symbol]`.
- **Fail-Closed ML & Provenance Contracts**: Screener headers distinguish active universe, same-session verified coverage, and latest-available coverage. Stock tearsheets display price source (`price_source`), quote type (`EOD`), and fundamental provenance (`fundamentals_provenance`). Unsupported or unpromoted ML forecasts are withheld as `UNAVAILABLE` / `NOT_PROMOTED`.

## Local Development & Verification
```bash
# 1. Install dependencies
npm install

# 2. Run TypeScript check & production build
npx tsc --noEmit
npm run build

# 3. Start local dev server (proxies to FastAPI backend)
npm run dev
```

## Authoritative Documentation
- System Architecture & Overhaul Plan: [`../MIL_ENGINEERING_MASTER_PLAN.md`](../MIL_ENGINEERING_MASTER_PLAN.md)
- Operations & Recovery Runbook: [`../docs/OPERATIONS_RUNBOOK.md`](../docs/OPERATIONS_RUNBOOK.md)
- Market Data Provenance Policy: [`../docs/MARKET_DATA_POLICY.md`](../docs/MARKET_DATA_POLICY.md)
