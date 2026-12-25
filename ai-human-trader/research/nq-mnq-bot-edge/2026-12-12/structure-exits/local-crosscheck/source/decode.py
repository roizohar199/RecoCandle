"""Read and reconcile lossless one-second tapes exported from TradingView Deep."""

import argparse
from collections import Counter
import csv
from datetime import datetime, timezone
import gzip
from hashlib import sha256
import heapq
from itertools import groupby
import json
from pathlib import Path
import re
from zoneinfo import ZoneInfo


ALPHABET = b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz-_"
DIGITS = bytes(range(256)).translate(bytes.maketrans(ALPHABET, bytes(range(64))))
VALID_DIGITS = frozenset(ALPHABET)
VALID_SYMBOL = re.compile(r"CME_MINI:M?NQ(?:[HMUZ]\d{4}|1!)\Z")
TURBO_BUCKETS = (60, 120, 180, 240, 300)
MODULUS = 1_000_000_007
FIELDS = ("epoch", "open_ticks", "high_ticks", "low_ticks", "close_ticks", "volume")


def price(parts, offset):
    return (parts[offset] << 12) + (parts[offset + 1] << 6) + parts[offset + 2]


def packet_fields(marker, expected_symbol=None):
    label, content = marker.split("|", 1)
    if label == "JT1":
        symbol, batch_text, last_text, count_text, checksum_text, payload = content.split("|", 5)
        seconds, offset_length = 30, 1
    elif label == "JT2":
        symbol, second_text, batch_text, last_text, count_text, checksum_text, payload = content.split("|", 6)
        seconds, offset_length = int(second_text), 2
        if seconds not in TURBO_BUCKETS:
            raise ValueError(f"Unsupported Turbo bucket size {seconds}")
    else:
        raise ValueError(f"Unknown tape packet {label}")
    batch, last, count, checksum = map(int, (batch_text, last_text, count_text, checksum_text))
    if (not VALID_SYMBOL.fullmatch(symbol) or
            (expected_symbol is not None and symbol != expected_symbol) or
            batch <= 0 or batch % seconds or not batch <= last < batch + seconds or
            not 1 <= count <= seconds or len(payload) != count * (offset_length + 16) or
            not 0 <= checksum < MODULUS):
        raise ValueError(f"Malformed or foreign tape packet {marker[:120]}")
    return symbol, batch, last, count, checksum, payload, offset_length


def read_packet(marker, expected_symbol=None):
    symbol, batch, last, count, checksum, payload, offset_length = packet_fields(marker, expected_symbol)
    raw = payload.encode("ascii")
    if not set(raw) <= VALID_DIGITS:
        raise ValueError(f"Invalid payload digit at {batch}")
    digits = raw.translate(DIGITS)
    bars, calculated = [], 0
    previous = batch - 1
    for idx in range(0, len(digits), offset_length + 16):
        bar_offset = digits[idx] if offset_length == 1 else (digits[idx] << 6) + digits[idx + 1]
        stamp = batch + bar_offset
        fields = idx + offset_length
        o, h, low, c = (price(digits, fields + offset) for offset in (0, 3, 6, 9))
        volume = (digits[fields + 12] << 18) + price(digits, fields + 13)
        if not (previous < stamp <= last and 0 < low <= min(o, c) <= max(o, c) <= h):
            raise ValueError(f"Out-of-order timestamp or invalid OHLC at {stamp}")
        bars.append((stamp, o, h, low, c, volume))
        previous = stamp
        calculated = (calculated * 31 + stamp + 3 * o + 5 * h + 7 * low + 11 * c + 13 * volume) % MODULUS
    if previous != last or calculated != checksum:
        raise ValueError(f"Final timestamp or tape checksum failed at {batch}")
    return symbol, batch, bars


def report_markers(path):
    """Read paired native trades, tolerating one unresolved packet only at report end."""
    last_trade = exits = 0
    open_tail = False
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        fields = {"Type", "Signal", "Trade number", "Date and time"}
        if not reader.fieldnames or not fields <= set(reader.fieldnames):
            raise ValueError(f"Missing TradingView trade columns in {path.name}")
        for number, trade_rows in groupby(reader, key=lambda row: row["Trade number"]):
            if open_tail or int(number) <= last_trade:
                raise ValueError(f"Nonchronological trade {number} or an open position before the end of {path.name}")
            last_trade = int(number)
            entry = exit_row = None
            for row in trade_rows:
                kind = row["Type"].strip().casefold()
                if kind == "entry long" and row["Signal"] == "JT1 synthetic entry" and entry is None:
                    entry = row
                elif kind == "exit long" and exit_row is None:
                    exit_row = row
                else:
                    raise ValueError(f"Unexpected synthetic row in {path.name} at trade {number}")
            if entry is None or exit_row is None:
                raise ValueError(f"Unpaired entry or exit in {path.name} at trade {number}")
            marker = exit_row["Signal"].strip()
            if marker == "Open" and exit_row["Date and time"] == "Open":
                open_tail = True
            elif marker.startswith(("JT1|", "JT2|")):
                exits += 1
                yield marker
            else:
                raise ValueError(f"Unlabeled synthetic exit in {path.name} at trade {number}")
    if not exits:
        raise ValueError(f"{path.name} has no closed transport packets")


def read_tape(path, symbol=None):
    """Yield exact ordered (epoch_s, OHLC ticks, volume) tuples from one native report."""
    previous_batch = -1
    for marker in report_markers(Path(path)):
        found, batch, bars = read_packet(marker, symbol)
        if batch <= previous_batch:
            raise ValueError(f"Repeated or nonchronological packets at {batch}")
        symbol = found
        previous_batch = batch
        yield from bars


def merged_tape(paths, symbol=None):
    """Stream one contract across clips and verify every overlap, including missing bars."""
    if symbol is None:
        raise ValueError("Specify the identical contract when merging native reports.")
    iterators = [iter(read_tape(path, symbol)) for path in paths]
    pending = [(next(stream), idx) for idx, stream in enumerate(iterators)]
    heapq.heapify(pending)
    active = set()
    while pending:
        bar, idx = heapq.heappop(pending)
        stamp = bar[0]
        present = {idx}
        while pending and pending[0][0][0] == stamp:
            other_bar, other_idx = heapq.heappop(pending)
            if other_bar != bar:
                raise ValueError(f"Disagreeing observations in overlapping tapes at {stamp}")
            present.add(other_idx)
        if not active <= present:
            raise ValueError(f"An overlapping tape omitted an observed second at {stamp}")
        yield bar
        for idx in present:
            upcoming = next(iterators[idx], None)
            if upcoming is None:
                active.discard(idx)
            else:
                active.add(idx)
                heapq.heappush(pending, (upcoming, idx))


def iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def audit(rows, destination=None, first_epoch=None, end_epoch=None):
    ny = ZoneInfo("America/New_York")
    output = gzip.open(destination, "wt", encoding="utf-8", newline="") if destination else None
    count, first, last = 0, None, None
    dates, cash_minutes = Counter(), set()
    try:
        writer = csv.writer(output) if output else None
        if writer:
            writer.writerow(FIELDS)
        for bar in rows:
            epoch = bar[0]
            if (first_epoch is not None and epoch < first_epoch) or (end_epoch is not None and epoch >= end_epoch):
                continue
            if first is None:
                first = epoch
            last = epoch
            count += 1
            ny_time = datetime.fromtimestamp(epoch, ny)
            dates[ny_time.date().isoformat()] += 1
            if 9 * 60 + 30 <= ny_time.hour * 60 + ny_time.minute < 16 * 60:
                cash_minutes.add(epoch // 60)
            if writer:
                writer.writerow(bar)
    finally:
        if output:
            output.close()
    if first is None:
        raise ValueError("No decoded bars in the requested interval")
    return {"bars": count, "first_utc": iso(first), "last_utc": iso(last), "bars_by_cash_calendar_date_ny": dates,
            "distinct_minutes_in_cash_hours": len(cash_minutes)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", type=Path, nargs="+")
    parser.add_argument("--symbol", help="CME_MINI dated symbol of the supplied files")
    parser.add_argument("--csv-gz", type=Path)
    parser.add_argument("--first-epoch", type=int, help="Optional lower scoring bound, inclusive")
    parser.add_argument("--end-epoch", type=int, help="Optional upper scoring bound, exclusive")
    args = parser.parse_args()
    if len(args.paths) > 1 and args.symbol is None:
        parser.error("--symbol is required when merging multiple charts")
    source = read_tape(args.paths[0], args.symbol) if len(args.paths) == 1 else merged_tape(args.paths, args.symbol)
    result = audit(source, args.csv_gz, args.first_epoch, args.end_epoch)
    result["source_sha256"] = {str(path): sha256(path.read_bytes()).hexdigest() for path in args.paths}
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
