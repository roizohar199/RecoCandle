"""Read the workstation's NT8 Last cache for a completed cash session.

Uses the same record layout as research/nq-mnq-bot-edge/2026-12-17/formula26/
additional_days/source/decode_nt.py (Stokka and tbraman-dev format references).
"""

from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from struct import Struct
from zoneinfo import ZoneInfo

from .contracts import Contract

LOCAL = ZoneInfo("Asia/Jerusalem")
HEADER = Struct("<iddq")
SECOND = 10_000_000
EPOCH = 621355968000000000
VOLUME = ((0, 0), (1, 1), (1, 100), (1, 500), (1, 1000), (2, 1), (4, 1), (8, 1))


def _prints(raw: bytes, tick_size: float) -> Iterator[tuple[int, int, int]]:
    if len(raw) < HEADER.size:
        raise ValueError("Incomplete Last header")
    version, step, first, local_stamp = HEADER.unpack_from(raw)
    if version != 1 or step != tick_size or not (first / step).is_integer():
        raise ValueError("Invalid Last header")
    local = datetime.fromtimestamp((local_stamp - EPOCH) / SECOND, UTC).replace(tzinfo=LOCAL)
    if local.utcoffset() != local.replace(fold=1).utcoffset():
        raise ValueError("Ambiguous Last time")
    stamp = local_stamp - EPOCH - int(local.utcoffset().total_seconds()) * SECOND
    last = int(first / step)
    pos = HEADER.size

    def number(width: int) -> int:
        nonlocal pos
        pos += width
        if pos > len(raw):
            raise ValueError("Truncated Last record")
        return int.from_bytes(raw[pos - width:pos], "big")

    while pos < len(raw):
        control, data = number(1), number(1)
        clock = control & 7
        if clock == 7:
            raise ValueError("Unknown time encoding")
        stamp += number((0, 1, 2, 4, 8, 1, 2)[clock]) * (SECOND if clock >= 5 else 1)
        price = control >> 6
        if price == 1:
            last += (data & 31) - 16
        elif price == 2:
            last += number(1) - 128
        elif price == 3:
            last += number(4) - 0x80000000
        spread = (control >> 3) & 7
        if spread >= 6:
            number(spread - 5)
        width, multiplier = VOLUME[data >> 5]
        volume = number(width) * multiplier
        if last <= 0 or volume <= 0:
            raise ValueError("Invalid Last price or volume")
        yield stamp, last, volume


def session_volume(root: Path, contract: Contract, start: int, end: int) -> Counter[int] | None:
    year, month = contract.contract_expiry.split("-")
    folder = root / f"{contract.instrument} {month}-{year[-2:]}"
    # NinjaTrader names each file after the end of the local hour.
    hour = datetime.fromtimestamp(start, UTC).replace(minute=0, second=0) + timedelta(hours=1)
    rows: Counter[int] = Counter()
    buckets = set()
    while hour.timestamp() < end + 3600:
        name = hour.astimezone(LOCAL).strftime("%Y%m%d%H00.Last.ncd")
        path = folder / name
        before = path.stat()
        raw = path.read_bytes()
        after = path.stat()
        if (before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, len(raw)):
            return None
        boundary = int(hour.timestamp()) * SECOND
        for stamp, price, volume in _prints(raw, contract.tick_size):
            if not boundary - 3600 * SECOND <= stamp < boundary:
                return None
            if start * SECOND <= stamp < end * SECOND:
                rows[price] += volume
                buckets.add(stamp // (15 * SECOND))
        hour += timedelta(hours=1)
    return rows if len(buckets) == (end - start) // 15 else None
