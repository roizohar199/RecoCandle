"""Verify the local TradingView download against receipts, then build a portable data ZIP."""
from collections import Counter
import csv
import hashlib
import json
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parent
PRICES = ("open","high","low","close")


def verify():
    receipt = json.loads((ROOT/"receipts.json").read_bytes())
    paths = set()
    for item in receipt:
        f = ROOT / item["file"]
        if f in paths:
            raise ValueError(f"Duplicate receipt for {f}")
        paths.add(f)
        with f.open(encoding="utf-8-sig") as stream:
            rows = list(csv.DictReader(stream))
        if (len(rows), int(rows[0]["time"]), int(rows[-1]["time"])) != (item["count"],item["min"],item["max"]):
            raise ValueError(f"Downloaded page is incomplete: {f}")
    if paths != {p for folder in ("direct","dated") for p in (ROOT/folder).glob("*.csv")}:
        raise ValueError("Unconfirmed source pages")
    report = json.loads((ROOT/"bars/coverage.json").read_bytes())
    for row in report["files"]:
        path = ROOT / "bars" / row["file"]
        with path.open(encoding="utf8") as stream:
            data = list(csv.DictReader(stream))
        if len(data)!=row["bars"] or (data and (
                data[0]["time_utc"]!=row["first_utc"] or data[-1]["time_utc"]!=row["last_utc"]
                or len({x["time"] for x in data})!=len(data))):
            raise ValueError(f"Bad output {path}")
        if row["kind"] != "derived":
            with_sources = sum(i["count"] for i in receipt if i["file"] in row["sources"])
            if with_sources!=len(data):
                raise ValueError(f"Page count mismatch: {path}")
    # Use a different aggregation path to cross-check dated bars against the independently exported seconds.
    for folder in ("derived_rth", "derived_eth"):
        provenance = json.loads((ROOT/folder/"provenance.json").read_bytes())
        for filename, sha in provenance["sha256"].items():
            if hashlib.sha256((ROOT/folder/filename).read_bytes()).hexdigest() != sha:
                raise ValueError(f"Changed {folder} bar file {filename}")
    checks = {}
    diffs = []
    for interval in ("1m","5m"):
        with (ROOT/f"derived_rth/{interval}.csv").open(encoding="utf8") as f:
            local = {(r["contract"],r["time"]):r for r in csv.DictReader(f)}
        count = Counter()
        for path in (ROOT/"bars/dated").glob(f"*-{interval}.csv"):
            contract=path.stem.split("-")[0]
            with path.open(encoding="utf8") as f:
                for row in csv.DictReader(f):
                    other=local.get((contract,row["time"]))
                    if other is None:
                        continue
                    count["overlap"]+=1
                    max_points = max(abs(float(row[k])-float(other[k])) for k in PRICES)
                    if max_points:
                        count["price_disagreement"]+=1
                        count["largest_price_delta_points"]=max(count["largest_price_delta_points"],max_points)
                    volume_diff = row["volume"]!=other["volume"]
                    if volume_diff:
                        count["volume_disagreement"]+=1
                    if max_points or volume_diff:
                        diffs.append([interval, contract, row["time_utc"], max_points,
                                      *(record[k] for record in (row,other) for k in (*PRICES, "volume"))])
        checks[interval] = dict(count)
    with (ROOT/"overlap_differences.csv").open("w", encoding="utf8", newline="") as out:
        writer=csv.writer(out)
        writer.writerow(["interval","contract","time_utc","max_price_difference_points",
                         *(f"{name}_{k}" for name in ("native","from_seconds") for k in (*PRICES,"volume"))])
        writer.writerows(sorted(diffs))
    (ROOT/"overlap.json").write_text(json.dumps(checks,indent=2),encoding="utf8")
    print("Verified",len(paths),"pages, overlaps",checks)


def bundle():
    names = ["bars","derived_rth","direct","dated","derived_eth","extended","minute_history"]
    selected = sorted(p for name in names for p in (ROOT/name).rglob("*")
                      if p.is_file() and p.suffix in (".csv",".json",".py"))
    selected += [ROOT/name for name in ("combine.py","test_combine.py","verify_and_pack.py",
                                        "extended.py","test_extended.py","minute_history.py","test_minute_history.py",
                                        "receipts.json","overlap.json","overlap_differences.csv","README.md",
                                        "catalog.py","index.html","timeframes.csv")]
    manifest=ROOT/"SHA256SUMS.txt"
    manifest.write_text("".join(hashlib.sha256(p.read_bytes()).hexdigest()+"  "+p.relative_to(ROOT).as_posix()+"\n"
                               for p in selected),encoding="utf8")
    temp=ROOT/"NQ-TradingView.zip.part"
    with ZipFile(temp,"w",compression=ZIP_DEFLATED,compresslevel=4) as z:
        for path in [*selected,manifest]:
            z.write(path,path.relative_to(ROOT).as_posix())
    with ZipFile(temp) as z:
        if z.testzip() is not None or len(z.namelist())!=len(selected)+1:
            raise ValueError("Archive verification failed")
        for line in z.read(manifest.name).decode().splitlines():
            digest,name=line.split("  ",1)
            if hashlib.sha256(z.read(name)).hexdigest()!=digest:
                raise ValueError(f"Bad archive digest for {name}")
    print("Verified ZIP",len(selected)+1,"files", temp.stat().st_size, "bytes")
    temp.replace(ROOT/"NQ-TradingView.zip")


if __name__=="__main__":
    verify()
    from catalog import create
    create()
    bundle()
