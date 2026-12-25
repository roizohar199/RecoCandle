"""Read NT8 historical NQ 12-26 Last ticks. Check all columns against native CSV export.

Format references (MIT), John R. Stokka (2019) and tbraman-dev:
https://github.com/jrstokka/NinjaTraderNCDFiles
https://github.com/tbraman-dev/ninjatrader-to-parquet
"""

import sys
from datetime import UTC, datetime
from itertools import zip_longest
from pathlib import Path
from struct import Struct
from zoneinfo import ZoneInfo

OUT = Path(__file__).resolve().parent
VAR = OUT.parent
sys.path.insert(0, str(VAR / "model-comparison-2026-12-09"))
from compare_terra_ticks import SECOND, Tick  # noqa: E402 - import the archived server's tick representation.

HEADER = Struct("<iddq")
EPOCH = 621355968000000000
NATIVE = Path.home() / "Documents/NinjaTrader 8/db/tick/NQ 12-26"
ZONE = ZoneInfo("Asia/Jerusalem")


def decode(path):
    raw = path.read_bytes()
    version, step, first, local_stamp = HEADER.unpack_from(raw)
    if version != 1 or step != 0.25 or not (first / step).is_integer():
        raise ValueError(f"Unexpected header in {path.name}")
    i = HEADER.size
    wall = (local_stamp - EPOCH) / SECOND
    local = datetime.fromtimestamp(wall, UTC).replace(tzinfo=ZONE)
    if local.utcoffset() != local.replace(fold=1).utcoffset():
        raise ValueError("Ambiguous source-hour timezone")
    stamp = local_stamp - EPOCH - int(local.utcoffset().total_seconds()) * SECOND
    last = int(first / step)
    end = len(raw)

    def number(n):
        nonlocal i
        value = int.from_bytes(raw[i : i + n], "big")
        i += n
        if i > end:
            raise ValueError(f"Truncated record in {path}")
        return value

    while i < end:
        control, data = raw[i], raw[i + 1]
        i += 2
        time_flag = control & 7
        if time_flag == 7:
            raise ValueError("Unrecognized time format")
        sizes = (0, 1, 2, 4, 8, 1, 2)
        stamp += number(sizes[time_flag]) * (SECOND if time_flag >= 5 else 1)
        price_flag = control >> 6
        if price_flag == 1:
            last += (data & 31) - 16
        elif price_flag == 2:
            last += number(1) - 128
        elif price_flag == 3:
            last += number(4) - 0x80000000
        code = (control >> 3) & 7
        if code < 6:
            width = 1 + code // 2
            bid, ask = (last - width, last) if code % 2 else (last, last + width)
        else:
            nibble = 16 if code == 6 else 256
            spread = number(1 if code == 6 else 2)
            bid, ask = last - spread // nibble, last + spread % nibble
        volume_code = data >> 5
        if volume_code == 0:
            raise ValueError(f"Unrecognized size code in {path}")
        vol_width, multiplier = ((0, 0), (1, 1), (1, 100), (1, 500), (1, 1000), (2, 1), (4, 1), (8, 1))[
            volume_code
        ]
        yield Tick(stamp, last, number(vol_width) * multiplier, bid, ask)


def check_against_export():
    """Match a complete nontrivial active hour against a separate official UTF-8 export."""
    from datetime import timedelta

    local_path = NATIVE / "202612041600.Last.ncd"
    source = VAR / "model-comparison-2026-12-09/NQ-2026-12-ninjatrader.Last.txt"
    # Use fast, native text filtering to retain all records until the hourly boundary.
    start = datetime(2026, 12, 4, 15, tzinfo=ZONE).astimezone(UTC)
    stop = start + timedelta(hours=1)
    prefix = start.strftime("%Y%m%d %H").encode("ascii")
    next_prefix = stop.strftime("%Y%m%d %H").encode("ascii")

    def from_export():
        with source.open("rb") as f:
            for ln in f:
                if ln[:11] < prefix:
                    continue
                if ln[:11] >= next_prefix:
                    break
                timestamp, price, bid, ask, volume = ln.strip().split(b";")
                ts = datetime.strptime(timestamp[:15].decode("ascii"), "%Y%m%d %H%M%S").replace(tzinfo=UTC)
                yield Tick(
                    int(ts.timestamp()) * SECOND + int(timestamp[16:]),
                    int(float(price) * 4),
                    int(volume),
                    int(float(bid) * 4),
                    int(float(ask) * 4),
                )

    n = 0
    for actual, expected in zip_longest(decode(local_path), from_export()):
        if actual != expected:
            raise ValueError(f"Validation difference after {n:,} ticks: {actual} != {expected}")
        n += 1
    if n < 1000:
        raise ValueError("Insufficient native validation")
    return n


if __name__ == "__main__":
    print(check_against_export())
