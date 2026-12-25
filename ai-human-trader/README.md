# AI HUMAN TRADER

Local NQ/MNQ workstation for authorized quotes and multi-timeframe OpenAI analysis. The lightweight workstation is the default. It displays the latest BUY, SELL, or WAIT decision and keeps the active chart and decision in memory during the session.

## Start on Windows

For an existing install, launch the TradingView-enabled instance from `C:\RecoCandle` with `.\start-tradingview.cmd`. You can also double-click `start-tradingview.cmd` in File Explorer or run `.\scripts\start.ps1 -TradingView` from PowerShell when it allows PowerShell scripts.

Requires Python 3.12, PowerShell 7, Node.js 22.12+ or Node 24, and internet access for first-time dependency installation. The installer can bootstrap npm locally if Node is available without npm.

```powershell
Set-Location C:\RecoCandle\ai-human-trader
.\scripts\install.ps1
.\scripts\start.ps1 -Recover
```

Open [the local workstation](http://127.0.0.1:8765) directly in your browser. The lightweight workstation opens without a sign-in screen on this PC. In TradingView mode, observation starts automatically when OpenAI is configured and waits for a fresh feed. **Stop** pauses analysis and disarms the click. Press `Ctrl+C` in the terminal window that started the server to shut it down.

### Lightweight settings

- For NQ, [local learning](docs/learning-he.md) records primary decisions and runs isolated bid/ask simulations in `var/learning.sqlite3`. The [daily report](http://127.0.0.1:8765/?view=learning) covers weaknesses, proposed setups, historical and forward tests, and model selection by setup. Reports catch up on restart. Research requests reserve at most $0.40 per New York day within the existing verified OpenAI grant. Set `AHT_LEARNING=false` before starting to opt out.
- **Armed TradingView sessions** apply independently verified model confirmations and entry filters from completed prior days to the selected chart, regardless of account type. A click can place a real order. Select the account before arming and keep it selected while any orders or positions remain. A peer confirmation uses the regular trading API budget and the original eight-second deadline. Validated setups can propose an NQ entry on a primary WAIT using the fixed plan for the selected quantity. A separate paired trial can qualify structural brackets for the original setups. Both paths require verified preattached exits and an available journal. Check platform and broker permissions before use. See the [validation and rollback rules](docs/learning-he.md).
- Use `AHT_SYMBOL` and `AHT_EXPIRY` for one dated contract. Feed authorized ticks through the [signed external input](#external-tick-feed) or the optional read-only NinjaTrader bridge.
- Set `OPENAI_API_KEY` and enable `AHT_ALLOW_PROVIDER_AI` after verifying data-sharing rights.
- To enable the optional TradingView desktop click, use the steps below.

### TradingView desktop click on Windows

The workstation can pass fresh BUY or SELL decisions to the selected TradingView chart using Windows accessibility-verified mouse clicks. TradingView routes each order to the account you select there. Start in a simulation account authorized by TradingView and the account provider for automation. Apex's separate authorization requirements apply even to a simulated Apex account.

1. Run `scripts/install.ps1` to install the Windows accessibility dependency, then start the lightweight workstation with `.\start-tradingview.cmd` from `C:\RecoCandle`.
2. In Chrome or Edge, open TradingView in a regular window with the address bar visible. Choose the dated NQ or MNQ contract that matches the workstation's expiry. Select your account in TradingView.
3. Use English TradingView. Keep both quote buttons on the same **Market** preset and choose **1 to 5 contracts** on the dated chart. The bot reads your selection between trades and verifies it again before opening a ticket. If opening its own new, untouched ticket mirrors a stale Units default on the chart, the bot can write the original selection to that ticket once. Both quantities must agree again before submission. After an unresolved conflict, close the draft and restore the original quantity or make a fresh selection on the chart. It checks the same quantity on the draft, submission button, fill and both exit orders. A change while preparing a ticket blocks the attempt. Close any open order draft first. The preset identifies the chart configuration. Each submission uses a fresh **Market** ticket with attached exits verified in ticks and USD. The fixed target is 30 ticks. The fixed stop follows the selected risk profile. A previously validated structural plan can set different distances. The bot skips an unverified ticket and never retries via a shortcut.
4. Keep the account panel on **Orders → All** with Symbol, Side, Type, Quantity, Status, Order ID, Average fill price, Stop price, Limit price, Stop loss and Take profit available. Display Placing Time if offered. When the broker omits it, show both Filled Qty and Remaining Qty. The original eight-second decision deadline includes ticket preparation.
   Without Placing Time the bot looks for exactly three new IDs against the complete pre-submit table. It checks the full market fill and matching opposite-side stop and target and keeps the same IDs, prices and quantities through closure. A completed bracket needs a fully filled exit and a cancelled sibling. This checks what TradingView displays. It cannot independently establish a broker-side OCO relationship. Changing accounts, editing orders or placing another order while a trade is pending can block further entries. Select the account before arming and keep it selected until the position is closed.
   Some brokers abbreviate the year on the Market button. With the ID-based grid or the verified first-order placeholder, a dated NQH2027 chart can match NQH7 on the ticket. This format displays the total USD tick value for the position and dollar amounts with a trailing $ sign. The ticket symbol must stay unchanged through submission. A failed check may leave a draft open. Close the expired draft without submitting it.
   Before the first order, TradingView can hide the headers and show “Nothing to show yet. Your account activity will appear here.” The bot accepts this specific empty grid only with zero orders and positions, checks it again after preparing the ticket and requires a valid ticket quote, verified exits and the usual risk checks. Once an order is submitted, the actual fill and both exits still require the full order table. If these checks fail the bot blocks further entries. Check the position and both exit orders directly in TradingView.
   To check the panel alone, run `Start-Sleep -Seconds 5; .\.venv\Scripts\python.exe -m scripts.check_tradingview_draft --panel-only` from the project directory and bring the chart to the foreground during the delay. This reads the selected view twice without opening a ticket or changing the selected tab. The result describes the panel only.
   The TradingView checks show the time and reason of the last failed ticket check during this run. For a read-only check, stop trading in the workstation and keep the server running. With no positions or working orders, open an unsent one-contract Market draft in Paper Trading and set both exits to 30 ticks. From the project directory run `Start-Sleep -Seconds 5; .\.venv\Scripts\python.exe -m scripts.check_tradingview_draft` in PowerShell and bring the chart to the foreground during the delay. This command reads the selected chart and draft without editing or submitting them. Close the draft before arming again. A successful check only verifies the displayed ticket.
   With `AHT_NQ_FIXED_30=true`, fixed NQ tickets use a 30-tick stop and a 30-tick target (7.5 points each). For 1, 2, 3, 4 and 5 contracts, the estimated risks are $158.10, $316.20, $474.30, $632.40 and $790.50, with respective fixed-plan limits of $250, $326.20, $489.30, $652.40 and $815.50. Estimates include $3.10 round trip and one tick of stop slippage per contract. For 2–5 contracts the fixed plan reserves $5 per contract for a one-tick difference between feed and ticket. Larger gaps block submission. The reserve cannot widen the requested stop or fund structural exits. Actual fill distances can differ from the ticket and are checked against the verified prices and total risk limit. Without this option the total limit stays at $250 and fixed NQ stops are 30, 23, 15, 10 and 8 ticks respectively. MNQ is unchanged. The process reads the profile on startup.

   A structural plan exceeding the limit is skipped. Update Time cannot replace Placing Time. A gap or worse fill may exceed the ceiling. The workstation checks the ticket quote again just before submission and compares the fill and both exit orders with the plan. A protection alert blocks new entries. Check the position immediately. The bot does not cancel, replace or close a position.
   With fixed NQ 30/30 enabled, the average fill must be on a tick and each exit must be exactly 7.5 points away in the intended direction. A one-tick quote allowance before submission does not apply after execution. In continuous mode, if both exits shifted together, the bot rereads the original linked orders. The first fill observation must arrive within four seconds of dispatch. A separate four-second window starts at that observation for one in-place amendment via a verified paired editor and its readback. This requires the original three IDs, full fill, two unfilled Working orders, fresh prices inside both pairs, an unchanged chart and no intervening manual input. It checks the resulting order prices twice. A single-leg form or an unrecognized editor requires manual review. Never assume the amendment succeeded from the ticket alone. See `execution_observation.fill_alignment` for the initial and required prices, timing, stage and any failure reason. The paired price editor in the same Trading panel also qualifies when its direction, quantity, fill, two switches, tick value, prices and tick readouts agree. After a paired amendment, the original Filled row may retain both submitted prices. The bot requires that exact original row and both pinned child IDs at their fill-relative prices, then compares two complete raw grids. A NinjaTrader continuity reset can restart the closure checks for a pinned trade in continuous mode. Automatic recovery requires verified closure, no working orders, a clean chart and fresh data. A manual stop remains in effect.
   The `shift_recovery` state reports the current phase and last obstacle. Reordering identical rows is permitted. Changes to the ledger remain urgent. Once flat, an acknowledged header Close that left the same idle bot ticket open can be retried once after two seconds if no input intervened and all checks still pass. This retry never submits or modifies an order.
   If the shifted pair remains unverified, new entries stay blocked. The bot can recover after closure when all three original order IDs still match and the two prices are either the original pair or the exact fill-based pair. It verifies the closing fill, cancellations, no open position and no active orders twice, records the result, closes only its own idle ticket and checks the chart and orders again. It resumes with a fresh decision and keeps the original stop streak and entry limits. A manual draft or unavailable grid keeps it waiting. Other protection faults require review, Stop and rearming. See TP/SL in Entry history.
   In `execution_observation.ticket_timing`, `elapsed_ms.native_start` measures time to the start of the click from the indicated origin. `stage_ms.native_return` is time spent in the native call. Neither measures broker fill latency. `marker` precedes the final bracket and quote checks.
5. In the workstation, click **Arm continuous trading in TradingView** and bring the intended chart to the foreground. The bot waits while another tab or window is in front and evaluates fresh data when you return. It restores **Orders → All** if you change the active tab or filter within the open account panel. After an entry it waits for the corresponding order, a clear account panel, and a new one-minute candle before looking for another entry.
   If a trade button is covered or the preset changes, the bot stays armed and shows what to fix. It checks the original chart and preset again before evaluating a new entry. To see desktop notifications while the console tab is in the background, keep the tab open and choose **Enable desktop alerts**.
   The armed workstation also checks the foreground TradingView chart for English market-alert cards. It targets dismissal within three seconds and only invokes the card's own Close button when the heading, timestamp and Edit alert link are identifiable. It checks each newly revealed card in a stack immediately and leaves the group close button alone. Other dialogs, order messages and saved alerts are untouched. Browser delays or an unrecognized card can leave a toast visible. If it covers Orders, close the card manually. The local state field `alert_toasts` reports the watcher status and confirmed dismissals for this run.
   For an NQ session started before this feature was installed, open `C:\RecoCandle\start-alerts.cmd` once and return to the configured AI BOT chart. Leave the helper window open for this session. It exits when the old desk closes or the integrated worker takes over. Its counters are in `var/tradingview-alerts-session.json`. Future sessions use the regular launcher.
   **Entry history** shows the setup, the model's short reason, and the TradingView order ID for confirmed entries. This history is stored locally in `var/entry-review.sqlite3`. A verified bracket exit with known fill prices includes P&L before fees. Use the order ID in TradingView's **Trade history** for net P&L or when the exit could not be matched.
6. Click **Stop** to cease sending orders and pause analysis. Manage existing positions, stops, and targets in TradingView. If a click's outcome is unclear, check TradingView before arming again.

The chart in the workstation is still built from the signed quote feed described below. Its quotes and candle images provide the five-timeframe analysis.

### Optional prior-session high short

Set both `AHT_PRIOR_HIGH_LAYOUT` (the ID after `/chart/`) and `AHT_PRIOR_HIGH_PRESET` (the exact verified Market preset name) to add this rule in chart or combined mode. Clear either and restart to disable it. The rule requires a dated NQ chart and the selected quantity of 1 to 5 contracts. It uses the same verified Market ticket as the other setups. Select the account in TradingView before arming. Stop and reconcile any open orders before switching accounts.

Keep the dated NinjaTrader chart with `AhtMarketDataBridge` open. It can be minimized. Start the feed before 09:30 New York and keep the desk running through the cash close to capture the next session's levels. A missing previous range or incomplete coverage blocks this setup. The December 11, 2026 range for March NQ is seeded from the verified minute export. The calendar covers 2026 and 2027.

The first qualifying 09:35–15:29 New York minute must open in the previous cash range, exceed its high, stay above or at its low and close back inside by at least one tick. The last closed 15-second candle must close below the prior 15-second low. There is one attempt per session and an eight-second deadline from the minute close. A missed or rejected signal isn't retried. History attributes confirmed fills to `prior_high_rule` and records the levels. This mechanical rule does not call either model. Other entries still use their existing model and setup checks.

For single NQ fills with this feature enabled, the local journal stores closed-bar anchors at click time and hypothetical fixed and shorter structural brackets in `exit_shadow`. These are for later comparison. They do not move stops or targets, enforce an absolute dollar loss cap, or establish the hypothetical exit result. Use actual tick replay to score them.

### NinjaTrader startup and local scans

Use a dated, one-minute Last chart and the current AhtMarketDataBridge indicator. After the first live trade, the local server requests up to 720 closed minutes through the signed `/api/bridge/history` channel. This also works when the workstation restarts while the chart stays open. Complete minute groups supply 5-minute, 15-minute and hourly bars. A partial first candle is omitted until a full replacement is available. Historical VWAP is unavailable. A zero VWAP denotes missing history. Short bars, current quotes, volume profiles, entry confirmation and fills still use live events.

The local scanner checks incoming events while chart analysis is active. Simultaneous triggers share a review. A new opportunity can bring forward one regular Mini request. All model requests in the configured workstation use the verified local budget ledger. Its ceiling is USD 100 per benefit period. This does not track spending by other applications. See [the console guide in Hebrew](docs/learning-he.md) for status and recorded WAIT reasons.

### External tick feed

Send HTTP POST batches to `http://127.0.0.1:8765/api/feed/ticks` with the exact instrument and contract expiry selected in `.env`. Each tick carries a timezone-aware timestamp, last traded price, trade size, best bid, and best ask. The ingestion endpoint is already available in the lean profile. A provider-specific bridge is needed to translate the selected authorized feed into this format.

```json
{
  "contract": {"instrument": "NQ", "contract_expiry": "2026-12", "tick_size": 0.25, "point_value": 20},
  "ticks": [{"timestamp": "2026-12-08T15:00:00.125Z", "last": 20000.25, "volume": 1, "bid": 20000, "ask": 20000.25}]
}
```

Use the actual event time when publishing live data. Set `X-AHT-Timestamp` to current Unix seconds, `X-AHT-Nonce` to 32 fresh lowercase hex characters and `X-AHT-Signature` to the lowercase hex HMAC-SHA256 signed with `AHT_BRIDGE_SECRET`. Sign the UTF-8 prefix `POST\n/api/feed/ticks\n{timestamp}\n{nonce}\n` followed by the exact JSON bytes. The dashboard will show the external feed and a connected state once quotes arrive. Observation requires a fresh bid and ask and at least two one-minute candles.

For NQ chart breakouts, TradingView entry requires the executable ask for a buy or bid for a sell to be at most four points beyond the confirmed 15-second level. The workstation checks again just before clicking. The model receives candle coverage and explicit stock horizon units. Incomplete startup candles are excluded. Each timeframe needs two complete candles.

For NQ chart short reversals, the last completed 15-second candle at the model snapshot must close at least one tick below the preceding candle's low. The observation console also compares repeated short pullback fills in the same five-minute candle and displays the difference after fees.

Entry History can show the actual stop trigger, fill, and execution slippage when TradingView provides both prices for the matched stop order. The original bracket stop is retained separately from the closing stop trigger.

### NQ 2.6 resistance

The NQ chart reviewer can consider a 15-minute bearish impulse or its wider downswing and a rejection on two closed 15-second bars. The workstation enables this short setup for NinjaTrader NQ in `chart` and `both` modes. Set `AHT_NQ_FORMULA26_MODE=dynamic_ticks` to require a tick-confirmed decline and allow entry up to 10 points below resistance. Both modes require the original touch within half a point. The default for existing installations without this setting is `classic` (up to 4 points). Set `AHT_NQ_FORMULA26=false` to disable the setup. Restart after configuration changes. Both modes share the model budget, entry checks and bracket settings. The dashboard shows the active mode, model reviews and confirmed entries separately. See [rules and replay limits](docs/formula26-he.md).

### NQ absorption strategy

Set `AHT_ENTRY_STRATEGY=both` in `.env` to run the chart and absorption strategies, or use `absorption` to run only absorption. Restart the workstation to load the setting. Absorption uses the NQ trade prints and their bid/ask from the existing NinjaTrader bridge. It applies the automatic-level defaults from RoiNQAbsorptionTriangles v11 to completed one-minute candles. The tracker warms up on incoming ticks after startup or a feed gap.

With `AHT_ROI_NQ_SOURCE=local_model` (the default), the model reviews the reconstructed absorption candidate in its fixed direction. Both strategies use the verified TradingView ticket and the same flat-account checks.

With `AHT_ROI_NQ_SOURCE=indicator`, the sole ROI NQ source is the live `AhtRoiNQTrianglesV11` chart indicator on this computer. Import `integrations/ninjatrader/AhtRoiNQTrianglesV11.zip` once through NinjaTrader's NinjaScript import. Add one instance to the same dated NQ one-minute Last chart as AhtMarketDataBridge. Keep the market bridge attached. Both indicators need the same local Bridge secret file. The indicator uses the NinjaTrader time zone by default. Its v11 settings determine which triangles are emitted. Save the workspace. A different computer, data feed, tick replay, manual levels or indicator settings can produce different triangles.

After restarting, check the ROI NQ connection timestamp in the desk during live quotes. The publisher sends a signed heartbeat roughly every 15 seconds while receiving market updates. Neither a heartbeat nor a historical marker creates an entry. With the source set to indicator there is no fallback to local reconstruction. Normal chart analyses still run when the strategy setting is `both`.

The source records each live confirmation by contract and minute before any order attempt. Only a new confirmation received while armed can be dispatched, at most once, within 12 seconds of the candle close. Current quotes, the active chart, flat panel, same-minute lock and price beyond the rejection extreme are still required. Observe mode, rejected, missed or ambiguous dispatches do not retry on a restart. No model approval is required for a native triangle. Optional GPT-4.1 Mini commentary runs after dispatch against the existing budget. Check the ROI NQ signal history for receipt, rejection and order status. A dispatch alone does not establish a fill.

### Real-time Nasdaq equities

The lean workstation can use timestamped bid/ask data from NVDA, AAPL, TSLA, MSFT, AMZN, GOOG, GOOGL, META, MU, AMD, and AVGO alongside its NQ or MNQ feed. It derives 15- and 60-second midpoint returns and an equal-weight summary of the available names. Streaming also provides 3- and 5-second returns when there are fresh quotes at those horizons. Each analysis uses quotes timestamped at or before the futures snapshot. Equity history is held in memory.

- Set `AHT_ENABLE_EQUITIES=true` and choose a source in `.env`.
- For Alpaca Basic, set `AHT_EQUITY_SOURCE=alpaca` and `AHT_ALPACA_FEED=iex`, then enter `AHT_ALPACA_KEY_ID` and `AHT_ALPACA_SECRET_KEY`. This streams live quotes from IEX. Accounts entitled to consolidated real-time quotes can select `AHT_ALPACA_FEED=sip`. Existing setups with Alpaca credentials and an empty `AHT_EQUITY_SOURCE` continue to poll the latest quotes every three seconds. [Alpaca market data plans](https://docs.alpaca.markets/us/docs/about-market-data-api)
- To stream live consolidated stock quotes from Massive, set `AHT_EQUITY_SOURCE=massive` and `MASSIVE_API_KEY` with the real-time quote entitlement. [Massive streaming quotes](https://massive.com/docs/websocket/stocks/quotes)
- For authorized NinjaTrader equity data, set `AHT_EQUITY_SOURCE=signed` and configure [the stock mode of the NinjaTrader bridge](docs/ninjatrader.md#real-time-us-equities). Other authorized feeds can sign the same `/api/feed/equities` path and submit a `{"quotes":{"NVDA":{"timestamp":"2026-12-09T15:00:00Z","bid":150.01,"ask":150.03}}}` batch.
- Set `AHT_ALLOW_EQUITY_PROVIDER_AI=true` to include permitted derived stock signals in OpenAI analysis. Alpaca IEX uses locally calculated up, down, or flat directions per symbol and the counts of advancing and declining stocks. The workstation displays the symbols included in its last completed stock-assisted analysis.
- Restart the lean workstation to load `.env` changes. The market desk displays the selected stock feed and the number of symbols with fresh quotes. The live stock features become available as samples accumulate.

Run the historical comparison on UTC-offset-stamped, one-minute CSVs named `NQ.csv`, `NVDA.csv`, `AAPL.csv`, etc. Columns are `datetime,open,high,low,close,volume` and `datetime` marks the start of the bar. The tool aligns regular-session minutes, excludes invalid bars, measures lead/lag, and uses chronological training and holdout sessions to compare a simple futures-only model with a stock-assisted model. It simulates the next minute's open through the third minute's close using one NQ contract and $13.10 per completed entry and exit. Add `--paired-model-windows 24` to test the same OpenAI observer in both configurations on a sample of holdout windows if those files may be shared with OpenAI. Minute data supplies the 1m, 5m, 15m, and 1h views in this replay.

```powershell
.\.venv\Scripts\python.exe -m aht.equity_research 'C:\market-samples'
```

### SEC filings and research sources

Set `SEC_USER_AGENT` to your real name or organization and contact email. Set `AHT_WATCH_SEC_FILINGS=true` to poll public filings for the watched stock issuers. The monitor starts by baselining each issuer, then displays newly observed 8-K, 10-Q, and 10-K filings with the time the workstation first saw them. The next eligible chart analysis can use the filing metadata for context. The filing alone supplies no directional information. [SEC EDGAR APIs](https://www.sec.gov/search-filings/edgar-application-programming-interfaces)

Run these read-only commands from the `ai-human-trader` project folder. Massive and SimFin provide daily bars. Alpha Vantage returns active and delisted listings. Bank of Israel publishes the representative USD/ILS rate for valuing USD results in shekels.

```powershell
# MASSIVE_API_KEY
.\.venv\Scripts\python.exe -m aht.market_research massive NVDA --start 2025-01-02 --end 2025-01-07
# SIMFIN_API_KEY
.\.venv\Scripts\python.exe -m aht.market_research simfin NVDA --start 2025-01-02 --end 2025-01-07
# ALPHA_VANTAGE_API_KEY
.\.venv\Scripts\python.exe -m aht.market_research alpha-listings --symbol NVDA
# SEC_USER_AGENT. The example CIK is NVIDIA.
.\.venv\Scripts\python.exe -m aht.market_research sec-filings 1045810 --limit 5
# Bank of Israel public API
.\.venv\Scripts\python.exe -m aht.market_research usd-ils --start 2025-01-02 --end 2025-01-07
```

## Full profile

Install with `scripts/install.ps1 -Full` and launch with `scripts/start.ps1 -Full` to use the database-backed paper workstation and its review tools. SQLite is the local default for that profile. Its Docker path is documented in the [Windows VM deployment guide](docs/windows-vm.md).

Use `AHT_UI_TOKEN` from `.env` to sign in to the full profile.

## Data and model setup

- Set instrument and expiry in **Settings** before connecting the [NinjaTrader market data indicator](docs/ninjatrader.md).
- For OpenAI, put an API key in `.env` and verify your market data license permits sending the charts and numeric context to OpenAI. Then set `AHT_ALLOW_PROVIDER_AI=true` and restart. A custom vision model needs both USD-per-million rates in `.env`. The default is the pinned GPT-4.1 mini snapshot.
- **Observe only** evaluates proposals and records decisions. **Simulation** can fill approved proposals locally against authorized real-time quotes. The simulator attaches independent OCO brackets using each partial fill’s actual simulated fill price and frozen TP/SL settings.
- For replay, select the instrument/expiry, choose a speed and upload an authorized tick file. Select OpenAI analysis only if the data may be sent to that service. Observe charts by selecting an individual timeframe or the stacked-squares button. Open **Trade review** for fills, outcomes, captured context and image evidence.
- For a single automated broker simulation visible in TradingView, see [CrossTrade · Tradovate Demo](docs/crosstrade-demo.md) for account setup, the independent data input and the verification steps.

## Replay format

UTF‑8 CSV is chronological, with an explicit timezone offset on each timestamp. The selected contract applies to the whole file. Limit per upload is 20 MB and 250,000 ticks.

```csv
timestamp,last,volume,bid,ask,aggressor
2026-12-02T15:00:00.100Z,20000.25,2,20000.00,20000.25,
2026-12-02T15:00:00.250Z,20000.50,3,20000.25,20000.50,BUY
```

Bid/ask and aggressor are optional. Paper orders require bid and ask. No aggressor is inferred from price prints. The protected quote side determines whether a target or stop triggered. Targets fill at the configured limit and stops use the available quote with configured slippage. Paper commissions, delay, volume participation and slippage are user-configured. Quote volume and queue position require richer data. Files without tick ordering, such as OHLC bars, are outside this importer’s format.

For offline evaluation, archive a model/prompt version before gathering data. With at least 40 observed trade days the evaluation command reports fixed-policy walk-forward windows, the held-out period, a flat baseline and seeded day-level resampling.

```powershell
.\.venv\Scripts\python.exe -m aht.research --model gpt-4.1-mini-2025-04-14 --prompt aht-market-v1
```

Use `--run-id` to isolate a replay. Metrics are calculated after simulated commissions. Drawdown uses closed trades, and annualized Sharpe/Sortino use USD P&L on observed trading days. Confidence bins show an observed win fraction only at a sample of 30 trades per bin. Realized performance depends on authorized data, executable quotes and provider behavior.

## Controls

| Control | Effect |
| --- | --- |
| Start / Resume | Allow new analysis and risk-checked paper entries, subject to the configured mode. |
| Pause / Stop | Cancel unfilled entry quantity. Open paper brackets continue on valid quotes. |
| Flatten | Cancel the pending entry and close paper lots at an eligible quote. Insufficient quotes leave an exit pending. |
| Emergency stop | Latch the emergency state and request a paper flatten. |
| Reset | Clear the emergency latch when flat. Daily P&L, trade count and loss history remain durable. |
| Close replay | Return to the forward paper account after the replay account is flat. |

Stop fills can exceed the planned loss. The configured paper daily-loss check accounts for the fixed stop, a slippage allowance, and commissions. Protective exits depend on quote availability in this simulator.

## Code and checks

- `apps/api/aht` contains domain contracts, risk and execution, market aggregation, vision, replay, reasoning, storage and analytics.
- `apps/web` is the React workstation with English and Hebrew/RTL.
- `integrations/ninjatrader` contains the NinjaScript indicator.
- `database/migrations` owns the persistent schema and `tests` covers API, replay, risk, execution and recovery.
- The [implementation plan](IMPLEMENTATION_PLAN.md) tracks deployment gaps and acceptance evidence. The [architecture and verification notes](docs/architecture.md) document data provenance, failure behavior and the remaining production gates.

```powershell
.\scripts\install.ps1 -Dev
.\scripts\check.ps1
.\scripts\verify-ninjatrader.ps1
```
