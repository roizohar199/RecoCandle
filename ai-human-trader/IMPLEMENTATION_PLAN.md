# AI HUMAN TRADER implementation plan

| Phase | Tasks | Dependencies | Acceptance criteria | Status |
| --- | --- | --- | --- | --- |
| 1. Foundation | Windows bootstrap, isolated API and dashboard, local authentication, persistent configuration, migrations, WebSocket and paper account | Python 3.12, Node 22.12+, npm | Clean install, server health, authenticated UI and WebSocket, default SIMULATION, lint/types/build/tests | Verified on Windows with SQLite |
| 2. Observation | NinjaTrader market-data contract, five synchronized timeframes, session features, OpenCV snapshots, bounded memory | Contract metadata and authorized provider | Ordered ticks produce causal charts and bounded context. Missing order flow stays unavailable | Verified locally with tick fixtures. NinjaTrader code compiled against 8.1.9.2. Authorized feed test pending |
| 3. Reasoning | OpenAI Responses, strict proposal schema, snapshot identity and expiry, event scheduling, context, usage and decision journal | OpenAI API key and authorized data for a connected test | Provider failures halt entries, decisions persist and the model has no execution controls | Verified request serialization and response parsing with a local test transport. Connected OpenAI call pending |
| 4. Execution | Deterministic account/risk checks, idempotent simulation orders, fill-based protection, recovery and operator actions | Broker connection and qualification for LIVE | Tests cover stale decisions, partial fills, protection, daily loss, duplicate orders and restart | Paper flow verified. Broker adapter and native OCO qualification pending. LIVE locked |
| 5. Replay and review | Historical CSV, virtual clock, simulated execution, trade evidence, analytics and offline evaluation | Authorized tick history for real research | Chronological playback, no future inputs, reproducible fixture tests and seeded offline evaluation | Verified with a deterministic fixture and 7,200-tick synthetic browser replay. Real research data pending |
| 6. Deployment | Docker Compose, Windows runbooks, fault tests, dependency and end-to-end checks | Docker and external credentials for deployment validation | Verified paper flow and documented qualification gaps | Windows build and smoke tests verified. PostgreSQL/Redis containers need a Docker-capable host |

## Acceptance evidence

- `scripts/check.ps1` ran 25 tests including no trade on WAIT, stale data, entry-zone checks, duplicate decision IDs, frozen protection, partial fills, disconnect, AI failure, costed replay and restart reconciliation. Ruff, mypy, ESLint, TypeScript, Vite build and npm audit passed.
- `scripts/verify-ninjatrader.ps1` compiled the market-data indicator against the installed assemblies. This step uses no trading account.
- The browser smoke test signed in, persisted settings, completed labeled synthetic replay, opened all five charts and the trade review, switched to Hebrew RTL, checked the mobile layout and signed out.
- Database migration reached revision `0001`. Python and npm dependency audits reported zero known vulnerabilities in their advisory results at verification time.
- Production qualification and data-dependent gaps are listed in [architecture and verification](docs/architecture.md).

## CrossTrade broker simulation

- The operator can arm one Tradovate Demo entry after checking the selected account over CrossTrade REST. An AI-approved proposal submits a bounded limit entry with broker-hosted ATM protection.
- The local transport tests cover identity checks, order reservation, duplicate suppression, verification of the fill and OCO prices, and an ambiguous submission after which no order is retried.
- The connected test requires the operator's CrossTrade authorization, a dedicated Tradovate simulation account, OpenAI access and an authorized quote feed. Visual confirmation in TradingView remains pending. [Account setup and acceptance check](docs/crosstrade-demo.md).
