# CrossTrade · Tradovate Demo

This guide describes the optional full profile. Start with `scripts/start.ps1 -Full` for REST-based broker reconciliation. The [default lightweight profile](../README.md) displays signals for manual execution.

This path runs one broker-side simulation test from an AI-approved decision. It uses the same CrossTrade REST credential to verify the account, send the entry, and read the broker evidence. Tradovate hosts the native ATM stop and target. The existing local simulator and Market Replay run independently.

## Account setup

1. In CrossTrade, link **Tradovate → Link Demo**. Authorize through the Tradovate sign-in page. Use a dedicated Tradovate simulation account with no current-session fills, positions or working orders. Keep live identities unlinked and keep trade copiers switched off for this test.
2. Select a CrossTrade trial or plan with Trading REST access. Copy the REST bearer token from CrossTrade **My Account → Security** and copy the exact target account name from **My Account → Brokers**.
3. In the project-local `.env`, set `AHT_CROSSTRADE_DEMO_ACCOUNT` and `AHT_CROSSTRADE_TOKEN`. Keep the token local. Restart the workstation after changing configuration.
4. In TradingView, connect the Tradovate **Demo** login and select the same account and dated futures contract. In the chart's **Trading** settings, turn on **Positions**, **Orders**, and **Executions**.

CrossTrade lists a seven-day trial for new accounts. Standard lists $29/month for webhook access. Pro lists $49/month and includes Trading REST access, which this test uses for account identity and broker proof. [CrossTrade pricing](https://crosstrade.io/pricing) · [CrossTrade authentication](https://crosstrade.io/docs/api/authentication) · [Tradovate account linking](https://crosstrade.io/docs/tradovate/linking-your-account) · [TradingView chart settings](https://www.tradingview.com/support/solutions/43000748166-how-to-configure-your-supercharts/).

## Decision input

Set `OPENAI_API_KEY` locally. Enable `AHT_ALLOW_PROVIDER_AI=true` after confirming the market data licence permits the transfer to OpenAI. To run without NinjaTrader, set `AHT_EXTERNAL_MARKET_FEED=true` and connect an authorized provider to the signed `/api/feed/ticks` endpoint. The endpoint accepts the JSON `TickBatch` schema, with one exact contract, its tick size and point value, and chronological trade prints with current bid and ask. This checkout supplies the ingestion endpoint. A vendor-specific upstream connection still needs the selected provider and its entitlement.

Authenticate with `X-AHT-Timestamp` as UNIX seconds, `X-AHT-Nonce` as 32 lowercase hexadecimal characters, and `X-AHT-Signature` as the lowercase hex HMAC-SHA256 of the UTF-8 prefix plus the exact raw body. Use the project's local `AHT_BRIDGE_SECRET`.

```text
POST\n/api/feed/ticks\n{timestamp}\n{nonce}\n{raw JSON bytes}
```

The selected market source must send a disruption marker `continuity_lost: true` after a known feed gap. The synthetic preview and historical replay cannot arm CrossTrade.

## Acceptance check

1. Set **SIMULATION**, choose one contract per entry and set TP/SL ticks in Settings. Make sure the authorization and source status are current.
2. Use **Check broker** in the **CrossTrade · Tradovate Demo** panel to verify the account via read-only calls.
3. Use **Arm one demo order**. The workstation waits for a fresh OpenAI decision that clears the deterministic price and risk checks. A marketable limit with IOC bounds the entry price and cancels any unfilled remainder. Tradovate may reject the order or the price may move beyond the limit.
4. The bot checks the Tradovate fill and both working orders, including the fixed distances measured from that fill, the covered quantity and the common OCO link. Inspect TradingView and match the entry, working stop and target to the order IDs shown in the workstation. A broker acknowledgement or strategy ID alone establishes acceptance only.
5. If the price crosses one of the orders before inspection, some lines may be gone from the chart. Use the executed order history and report which protections were visible. Manage or flatten this test position from the same Tradovate account in TradingView. The workstation's local **Flatten** button is for its internal simulation account.

The order intent is persisted before the network request. A restart or ambiguous response keeps the recorded intent and preserves the separation between broker acceptance and verified fills. The route does not retry a broker order automatically. [Place Order and native ATM fields](https://crosstrade.io/docs/api/orders/post-place-order) · [Broker snapshot](https://crosstrade.io/docs/api/accounts/get-accounts-summary).
