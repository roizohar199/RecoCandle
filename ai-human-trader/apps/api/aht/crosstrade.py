"""CrossTrade transport and broker evidence for one explicitly armed Tradovate simulation order."""

import math
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal
from urllib.parse import quote

import httpx
from pydantic import AwareDatetime, Field

from .contracts import Contract, Model, PositivePrice

HOST = "app.crosstrade.io"
Stage = Literal["reserved", "accepted", "rejected", "unknown",
                "filled_protected", "filled_protection_unconfirmed", "not_confirmed"]


@dataclass(frozen=True)
class CrossTradeSettings:
    account: str
    token: str = field(repr=False)

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@ -]{0,63}", self.account) or self.account.rstrip() != self.account:
            raise ValueError("Set one exact Tradovate simulation account name")
        if not re.fullmatch(r"[!-~]{1,512}", self.token):
            raise ValueError("Set the CrossTrade REST bearer token")


class DemoRun(Model):
    decision_id: str = Field(pattern=r"^[a-f0-9]{24}$")
    account: str
    account_id: str
    contract: Contract
    side: Literal["Buy", "Sell"]
    tp_ticks: int = Field(ge=1)
    sl_ticks: int = Field(ge=1)
    limit_price: PositivePrice
    reserved_at: AwareDatetime
    stage: Stage = "reserved"
    detail: str | None = None
    strategy_id: int | None = None
    entry_order_id: int | None = None
    fill_price: float | None = None
    target_order_id: int | None = None
    stop_order_id: int | None = None
    target_price: float | None = None
    stop_price: float | None = None

    @property
    def symbol(self) -> str:
        month = int(self.contract.contract_expiry[-2:])
        return f"{self.contract.instrument}{'HMUZ'[month // 3 - 1]}{self.contract.contract_expiry[3]}"

    @property
    def reference(self) -> str:
        return f"aht-{self.decision_id}"


class CrossTradeError(ValueError):
    pass


class CrossTradeDemo:
    def __init__(self, settings: CrossTradeSettings, client: httpx.AsyncClient | None = None):
        self.settings = settings
        self.client = client or httpx.AsyncClient(timeout=12, follow_redirects=False, trust_env=False)

    async def close(self) -> None:
        await self.client.aclose()

    @property
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.settings.token}", "Accept": "application/json"}

    def _account_path(self, resource: str) -> str:
        return f"accounts/{quote(self.settings.account, safe='')}/{resource}"

    async def _read(self, suffix: str) -> dict[str, Any]:
        try:
            response = await self.client.get(
                f"https://{HOST}/v1/api/tv/{suffix}",
                headers=self._headers,
            )
            response.raise_for_status()
            data = response.json()
        except httpx.HTTPStatusError as error:
            raise CrossTradeError(f"CrossTrade read returned HTTP {error.response.status_code}") from None
        except (httpx.RequestError, ValueError):
            raise CrossTradeError("CrossTrade read could not be verified") from None
        if not isinstance(data, dict) or data.get("success") is not True:
            raise CrossTradeError("CrossTrade did not confirm the account read")
        return data

    @staticmethod
    def _rows(payload: dict[str, Any], field_name: str) -> list[dict[str, Any]]:
        rows = payload.get(field_name)
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise CrossTradeError("CrossTrade returned an incomplete account snapshot")
        return rows

    async def snapshot(self) -> dict[str, Any]:
        payload = await self._read("accounts/snapshot")
        as_of = payload.get("asOfEpoch")
        if not isinstance(as_of, (int, float)) or isinstance(as_of, bool) or not -2 <= time.time() - as_of <= 16:
            raise CrossTradeError("CrossTrade account snapshot is stale")
        accounts = self._rows(payload, "accounts")
        matches = [row for row in accounts if row.get("name") == self.settings.account]
        if len(matches) != 1 or any(row.get("environment") != "demo" for row in accounts):
            raise CrossTradeError("Link only Tradovate Demo identities and select one exact account name")
        card = matches[0]
        if (card.get("broker") != "tradovate" or card.get("error") or card.get("errorCode")
            or not re.fullmatch(r"[1-9][0-9]*", str(card.get("accountId", "")))):
            raise CrossTradeError("Selected Tradovate Demo account is unavailable")
        self._rows(card, "workingOrders")
        self._rows(card, "positions")
        return card

    async def _account_rows(self, resource: str) -> list[dict[str, Any]]:
        return self._rows(await self._read(self._account_path(resource)), "data")

    async def preflight(self) -> str:
        card = await self.snapshot()
        positions = self._rows(card, "positions")
        if any(row.get("netPos") != 0 for row in positions) or self._rows(card, "workingOrders"):
            raise CrossTradeError("Use a flat Tradovate simulation account with no working orders")
        if await self._account_rows("fills"):
            raise CrossTradeError("Use a dedicated simulation account with no fills in the current session")
        return str(card["accountId"])

    async def submit(self, run: DemoRun) -> tuple[Stage, int | None]:
        if run.stage != "reserved" or run.account != self.settings.account:
            raise CrossTradeError("CrossTrade submission has no matching demo reservation")
        payload = {
            "instrument": f"{run.contract.instrument} {run.contract.contract_expiry[5:]}-{run.contract.contract_expiry[2:4]}",
            "action": run.side.lower(), "qty": 1, "orderType": "limit", "tif": "ioc",
            "limitPrice": run.limit_price, "atmTargets": str(run.tp_ticks), "atmStops": str(run.sl_ticks),
            "atmQtys": "1", "orderId": run.reference, "text": run.reference,
            "requireMarketPosition": "flat", "maxPositions": 1,
        }
        try:
            response = await self.client.post(
                f"https://{HOST}/v1/api/tv/{self._account_path('orders/place')}",
                headers=self._headers, json=payload,
            )
            data = response.json()
        except (httpx.RequestError, ValueError):
            return "unknown", None
        if 400 <= response.status_code < 500 or (
            response.status_code == 200 and isinstance(data, dict) and data.get("error")
        ):
            return "rejected", None
        if isinstance(data, dict) and data.get("success") is True and data.get("account") == run.account:
            if response.status_code == 200:
                order = data.get("response")
                strategy_id = order.get("orderStrategyId") if isinstance(order, dict) else None
                if type(strategy_id) is int and strategy_id > 0:
                    return "accepted", strategy_id
        return "unknown", None

    async def evidence(self, run: DemoRun) -> dict[str, Any]:
        card = await self.snapshot()
        if str(card["accountId"]) != run.account_id:
            raise CrossTradeError("Demo account identity changed after submission")
        fills = await self._account_rows("fills")
        matches = [row for row in fills if self._is_entry(row, run)]
        if len(matches) != 1:
            return {}
        fill = matches[0]
        order = (await self._read(self._account_path(f"orders/{fill['orderId']}"))).get("data")
        if (not isinstance(order, dict) or order.get("id") != fill["orderId"]
            or str(order.get("accountId")) != run.account_id or order.get("text") != run.reference):
            return {}
        price = float(fill["price"])
        direction = 1 if run.side == "Buy" else -1
        target = price + direction * run.tp_ticks * run.contract.tick_size
        stop = price - direction * run.sl_ticks * run.contract.tick_size
        result = {
            "fill_price": price, "entry_order_id": fill["orderId"], "target_price": target, "stop_price": stop,
            "stage": "filled_protection_unconfirmed",
        }
        if not any(row.get("contract") == run.symbol and row.get("netPos") == direction
                   for row in self._rows(card, "positions")):
            return result
        opposite = "Sell" if direction == 1 else "Buy"
        orders = [row for row in self._rows(card, "workingOrders") if row.get("contract") == run.symbol
                  and row.get("status") == "Working" and row.get("action") == opposite and row.get("qty") == 1
                  and type(row.get("orderId")) is int]
        limit_ids = [row["orderId"] for row in orders if row.get("orderType") == "Limit"
                     and price_matches(row.get("price"), target)]
        stop_ids = [row["orderId"] for row in orders if row.get("orderType") in ("Stop", "StopMarket")
                    and price_matches(row.get("stopPrice"), stop)]
        if len(limit_ids) == len(stop_ids) == 1:
            working = await self._account_rows("orders")
            ids = {limit_ids[0], stop_ids[0]}
            oco_by_order = {row["id"]: row.get("ocoId") for row in working if row.get("id") in ids
                            and str(row.get("accountId")) == run.account_id and row.get("ordStatus") == "Working"}
            oco = oco_by_order.get(limit_ids[0])
            if len(ids) == 2 and type(oco) is int and oco > 0 and oco_by_order.get(stop_ids[0]) == oco:
                return {**result, "stage": "filled_protected", "target_order_id": limit_ids[0],
                        "stop_order_id": stop_ids[0]}
        return result

    @staticmethod
    def _is_entry(row: dict[str, Any], run: DemoRun) -> bool:
        timestamp = row.get("timestamp")
        if not isinstance(timestamp, str):
            return False
        try:
            moment = datetime.fromisoformat(timestamp)
        except ValueError:
            return False
        return (
            moment.utcoffset() is not None and moment.astimezone(UTC) >= run.reserved_at
            and row.get("active") is True and row.get("environment") == "demo"
            and str(row.get("accountId")) == run.account_id and row.get("instrument") == run.symbol
            and row.get("action") == run.side and type(row.get("qty")) is int and row["qty"] == 1
            and type(row.get("orderId")) is int
            and type(row.get("price")) in (int, float) and math.isfinite(row["price"])
            and row["price"] > 0 and run.contract.aligned(row["price"])
        )


def price_matches(actual: Any, expected: float) -> bool:
    return type(actual) in (int, float) and abs(actual - expected) < 1e-6
