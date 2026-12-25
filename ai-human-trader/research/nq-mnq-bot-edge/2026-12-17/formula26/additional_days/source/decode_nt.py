"""Read NT8 historical NQ 12-26 Last ticks. Check all columns against native CSV export.

Format references (MIT), John R. Stokka (2019) and tbraman-dev:
https://github.com/jrstokka/NinjaTraderNCDFiles
https://github.com/tbraman-dev/ninjatrader-to-parquet
"""

from datetime import UTC,datetime
from zoneinfo import ZoneInfo
from struct import Struct
from collections import namedtuple
HEADER=Struct("<iddq")
EPOCH=621355968000000000
SECOND=10000000
ZONE=ZoneInfo('Asia/Jerusalem')
Tick=namedtuple('Tick','stamp last size bid ask')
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


