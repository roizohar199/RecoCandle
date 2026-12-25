# NinjaTrader 8 market data bridge

The indicator uses the real-time `OnMarketData` Last event and the event’s reported bid/ask when available. It sends the master instrument’s tick size, point value and contract expiry with each batch. A signed message covers the HTTP method, path, request time, nonce and exact JSON bytes. The API rejects reused nonces and stale signatures. The producer bounds its queue and reports a market gap after dropped batches so fresh entries pause.

1. Verify your account’s market data permissions cover this use. If enabling OpenAI, verify permission to transmit the requested data to it.
2. Use `scripts/verify-ninjatrader.ps1` to compile the standalone code against installed NinjaTrader assemblies. This writes under project-local `var`.
3. In NinjaTrader’s NinjaScript Editor create an indicator named `AhtMarketDataBridge` and add the supplied indicator code. Compile in the editor so NinjaTrader generates the wrapper for its installed version. The source is [AhtMarketDataBridge.cs](../integrations/ninjatrader/AhtMarketDataBridge.cs).
4. In the lightweight profile, choose the dated contract in `.env` with `AHT_SYMBOL` and `AHT_EXPIRY` before starting the workstation. In the full profile, choose the contract in **Settings**. Match the contract shown on the NinjaTrader chart.
5. Add the indicator to exactly one chart for that contract. Set **Bridge secret file** to the absolute path to this project’s `var\bridge-secret.txt`. Set the Windows time zone ID matching NinjaTrader’s configured event time zone. For example, UTC is `UTC` and US Central is `Central Standard Time`. The bridge skips ambiguous DST timestamps and suspends publication when NinjaTrader Playback or Simulated Data Feed is active.
6. Wait for a trade tick. The dashboard should show NinjaTrader 8 as the source. In the lightweight profile, use **Observe** to see the model's decisions. In the full profile, use **Start bot** after confirming the feed and paper mode.

The bridge consumes data only and makes no account or order calls. For historical material, use a licensed tick export and normalize it to the CSV schema in the README. NinjaTrader historical Tick Replay does not provide a complete historical bid/ask volume series. The workstation presents order-flow capabilities as unavailable when required fields are absent.

### Direct execution on a selected account

Import `integrations/ninjatrader/AhtSim101Execution.zip` with **Tools → Import → NinjaScript Add-On**. Add one instance of `AhtSim101Execution` to the dated NQ chart with `AhtMarketDataBridge`. Set **Bridge secret file** to the same local `var/bridge-secret.txt` file. Choose **Execution account** and **Execution quantity** (1–5), then save the workspace. The defaults are `Sim101` and one contract. Keep NinjaTrader open while a trade is being managed.

In the workstation, select **NinjaTrader** while the bot is idle and verify the account and quantity displayed under the controls before arming. The bot pins the account, quantity and bridge session when armed. To change either setting, wait for the trade and orders to reconcile, stop the bot, update it in the indicator, and arm the new session. The bridge submits one market order and places a 30-tick stop and 30-tick target for each filled contract, using that contract's fill price. It pairs each contract's exits separately so an exit on one contract does not cancel protection on the other contracts. The venue returns to TradingView when the workstation process restarts.

For the end-to-end check, use Sim101 and compare the actual entry fill and both accepted or working exit prices in NinjaTrader. Then close the trade manually and check the journal for the execution account, setup, exit and realized result. The bot requires a flat account and terminal orders before it resumes entries. Confirm that the provider permits automation for the selected account and verify how it hosts OCO before using a brokerage or evaluation account. If the trade or protective orders cannot be reconciled, inspect NinjaTrader's Orders and Executions tabs before rearming.

**Entry history → NinjaTrader fill quality by setup** compares the actionable Bid/Ask at the bot's decision and the fresh BBO captured immediately before the indicator calls `Account.Submit`. It records NinjaTrader's executed prices and event times per contract. Submit latency to the first fill notification uses the local UTC clock on the bridge. Positive tick gaps are adverse. Missing or stale quotes leave gaps unmeasured.

Replay uses the original decision ID, direction and dated contract, with a simulated 30/30 bracket and time exit after 180 seconds. Both sides use the same fee per trade, using fully reported commissions when available and otherwise estimating $3.10 per contract round trip. Actual entry/exit prices already include realized execution effects. Replay is scaled to the actual executed quantity. Manual exits and different exit timing can affect the net difference, so use the fill-price differences to isolate entry execution. Install the updated execution bridge and restart the workstation to collect the new fields.

Local compilation used the installed NinjaTrader 8.1.9.2 assemblies. An end-to-end feed session inside NinjaTrader depends on an authorized connection and loading the indicator. That test has not been performed in this checkout.

If measured NinjaTrader event timestamps are consistently ahead of the local clock, set `AHT_NINJATRADER_CLOCK_CORRECTION_MS` in the lightweight profile and restart. A positive value subtracts the measured offset from NinjaTrader ticks. The normal rejection of stale, future and out-of-order data still applies after correction.

Official references [OnMarketData](https://ninjatrader.com/support/helpGuides/nt8/onmarketdata.htm), [MarketDataEventArgs](https://ninjatrader.com/support/helpGuides/nt8/marketdataeventargs.htm), [TickSize](https://ninjatrader.com/support/helpGuides/nt8/ticksize.htm), [PointValue](https://ninjatrader.com/support/helpGuides/nt8/pointvalue.htm), [Expiry](https://ninjatrader.com/support/helpGuides/nt8/expiry.htm).

## Real-time US equities

The updated indicator also accepts the named US stock instruments when NinjaTrader has a real-time equity data connection. It signs the latest timestamped bid and ask from each instrument's Last event and publishes it to `/api/feed/equities`. This uses the same local bridge secret as the futures route. A Market Analyzer display alone does not publish quotes to the workstation.

Compile the updated indicator in NinjaTrader. Add one instance to a chart for each stock you want to include and set the same secret-file path and the event time zone of the equity feed. In the lean workstation set `AHT_ENABLE_EQUITIES=true`, leave the Alpaca credential fields blank, and restart the workstation. The equities line shows how many instruments have fresh synchronized observations. To send returns to OpenAI, enable `AHT_ALLOW_EQUITY_PROVIDER_AI` after confirming the equity provider's data-sharing terms.
