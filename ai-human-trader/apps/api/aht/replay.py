import csv
import io
import random
from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Literal

from .contracts import CHICAGO, Config, Contract, Tick, TickBatch, paper_contract

Speed = Literal["1x", "2x", "5x", "10x", "max"]
SPEEDS = {"1x": 1, "2x": 2, "5x": 5, "10x": 10, "max": 0}
MAX_CSV_BYTES = 20_000_000
MAX_TICKS = 250_000


def read_ticks(raw: bytes, contract: Contract) -> list[Tick]:
    rows = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""))
    required = {"timestamp", "last", "volume"}
    columns = rows.fieldnames or []
    if not required.issubset(columns) or len(set(columns)) != len(columns) or (
        set(columns) - (required | {"bid", "ask", "aggressor"})
    ):
        raise ValueError("CSV columns: timestamp,last,volume with optional bid,ask,aggressor")
    result: list[Tick] = []
    for index, row in enumerate(rows, 2):
        if len(result) >= MAX_TICKS or None in row or any(value is None for value in row.values()):
            raise ValueError(f"Malformed or oversized CSV at row {index}")
        try:
            tick = Tick.model_validate({"timestamp": datetime.fromisoformat(row["timestamp"]),
                                        "last": float(row["last"]), "volume": int(row["volume"]),
                                        "bid": float(row["bid"]) if row.get("bid") else None,
                                        "ask": float(row["ask"]) if row.get("ask") else None,
                                        "aggressor": row.get("aggressor") or None})
            TickBatch(contract=contract, ticks=[tick])
        except ValueError as error:
            raise ValueError(f"Invalid tick in row {index}") from error
        if result and tick.timestamp < result[-1].timestamp:
            raise ValueError(f"Timestamp goes backward at row {index}")
        result.append(tick)
    if not result:
        raise ValueError("CSV contains no ticks")
    return result


def demo_ticks(config: Config) -> Iterator[Tick]:
    contract = paper_contract(config.instrument, config.contract_expiry)
    year, month = (int(part) for part in config.contract_expiry.split("-"))
    start = datetime(year, month, 1, 7, tzinfo=CHICAGO)
    while start.weekday() >= 5:
        start += timedelta(days=1)
    rng = random.Random(1782)
    center = 86_400
    for index in range(7_200):
        phase = (index // 690) % 4
        drift = (1, 0, -1, 0)[phase]
        center += rng.choice((-4, -2, -1, 0, 1, 2, 4)) + drift
        yield Tick(timestamp=start + timedelta(seconds=index * 2), last=center * contract.tick_size,
                   bid=(center - 1) * contract.tick_size, ask=(center + 1) * contract.tick_size,
                   volume=rng.randint(1, 35))
