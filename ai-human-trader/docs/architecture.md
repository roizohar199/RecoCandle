# Architecture and verification

## Data path

An authenticated NinjaTrader tick batch or a validated historical CSV prefix feeds one market aggregator. The aggregator builds UTC-bucketed 1h, 15m, 5m, 1m and 15s candles with a trading day keyed to America/Chicago. It retains forming and completed OHLCV, trade VWAP, observed session levels, an observed opening range, swing levels, ATR and a trade-volume price profile. Source coverage determines which of these are meaningful. The replay decoder refuses backward timestamps and missing sizes rather than silently reordering or converting OHLC bars to ticks.

The observation loop batches chart rendering, tracks a bounded sequence of OpenCV snapshots and eligible observations, and sends them with numeric context to the Responses API at most one request at a time. On trade proposals, the server validates the issued snapshot identity, contract, timestamps, validity window, current quotes, user configuration, exposure, price zone, daily limits and local circuit state. Each model input is untrusted data. It has no credentials or broker tools. A separate paper adapter prices fills on subsequent ticks. The order, all fill-level protections, execution events and decisions are checkpointed. Model errors and timeouts leave active paper protection in place.

Signed ingestion uses singleton producer semantics with a 90-second nonce cache in durable storage. UI actions use a loopback-origin session, HTTP-only cookie, rate-limited sign-in and origin checks for writes and WebSocket. API use estimates are reserved before model requests. Completed calls use reported token counts for the estimate. Rate settings can diverge from provider billing, and failed requests retain their reservation.

TradingView Lightweight Charts renders the app’s data only. Source entitlement and permission to send data to an external model are operator setup items. [Lightweight Charts licensing](https://www.tradingview.com/lightweight-charts/) · [TradingView policies](https://www.tradingview.com/policies/).

## Compatibility

Validated locally with Python 3.12.0, Node 24.22.3, Vite 8.4.2, NinjaTrader 8.1.9.2 and the dependency versions in `requirements.lock` and the web lockfile. Vite’s supported Node floors are 20.19 and 22.12. This project documents the supported LTS paths starting at Node 22.12. [Vite guide](https://vite.dev/guide/) · [Tailwind Vite setup](https://tailwindcss.com/docs/installation/using-vite).

The OpenAI client uses image inputs and SDK-backed strict Pydantic parsing with a pinned vision-capable model. CME simulation defaults are $5/tick for NQ and $0.50/tick for MNQ. Forward observation uses the instrument metadata sent by NinjaTrader. [OpenAI image inputs](https://developers.openai.com/api/docs/guides/images-vision) · [OpenAI Structured Outputs](https://developers.openai.com/api/docs/guides/structured-outputs) · [GPT-4.1 mini](https://developers.openai.com/api/docs/models/gpt-4.1-mini) · [CME NQ contract specs](https://www.cmegroup.com/markets/equities/nasdaq/e-mini-nasdaq-100.contractSpecs.html) · [CME MNQ specifications](https://www.cmegroup.com/articles/faqs/frequently-asked-questions-micro-e-mini-equity-index-futures.html).

The isolated Compose profile uses PostgreSQL, async SQLAlchemy, Redis and container health dependencies. [SQLAlchemy asyncio](https://docs.sqlalchemy.org/en/20/orm/extensions/asyncio.html) · [Docker Compose startup order](https://docs.docker.com/compose/how-tos/startup-order/).

## Production gates

- The OpenAI account request and approved NinjaTrader connected-feed test are pending credentials, data authorization and operator validation.
- Docker/WSL are absent on the Windows host used for implementation. The PostgreSQL/Redis deployment requires a run on a Docker-capable VM.
- A NinjaTrader broker order adapter, account reconciliation with broker execution reports and verified native/server OCO location require an authorized simulation-account integration and broker-specific testing. LIVE remains hard-locked.
- Footprint, order book depth, actual bid/ask volume, verified absorption and a licensed news calendar depend on provider data and separate integration. Price-profile and aggressor-derived metrics are computed only from supplied fields. Session times are regular configured hours with a Chicago daily boundary. Holiday and shortened sessions require an authoritative calendar.
- Historical tests use available quotes and configurable estimated friction. They model a single entry order and one concurrent position. Milestone results and model confidence are not evidence of a live edge. Connected forward observation, forward paper validation, broker qualification, richer execution data, time-aligned benchmarks beyond flat and evaluation on real unseen data are outstanding.
