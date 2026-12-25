"""A local Hebrew data index with links into this archive. No external assets."""
import csv
import json
from pathlib import Path
from html import escape

ROOT = Path(__file__).resolve().parent
INTERVALS = {"1m":"דקה", "5m":"5 דקות", "15m":"15 דקות", "30m":"30 דקות", "1h":"שעה", "4h":"4 שעות", "1D":"יום"}


def read(path):
    return json.loads((ROOT/path).read_bytes())


def make_row(interval, source, path, n, first, last):
    if not (ROOT/path).is_file():
        raise ValueError(path)
    return dict(interval=interval, source=source, file=path, bars=n, first_open_utc=first, last_open_utc=last)


def create():
    native = {r["interval"]: r for r in read("bars/coverage.json")["files"] if r["kind"] == "continuous"}
    ext = read("extended/coverage.json")
    minutes = read("minute_history/summary.json")
    with (ROOT/"minute_history/sessions.csv").open(encoding="utf8") as f:
        days = list(csv.DictReader(f))
    if sum(int(x["bars"]) for x in days)!=minutes["bars"]:
        raise ValueError("Session totals disagree")
    overlap = read("overlap.json")
    records, rows = [], []
    for i, title in INTERVALS.items():
        n=native[i]
        direct=make_row(i,"continuous", "bars/"+n["file"], n["bars"], n["first_utc"], n["last_utc"])
        if i=="1m":
            selected=make_row(i, "per_session", "minute_history/1m.csv",minutes["bars"],days[0]["first_utc"],days[-1]["last_utc"])
            label="מקור אחד לכל סשן"
        elif i in ext["frames"]:
            v = ext["frames"][i]
            selected=make_row(i,v["source"],"extended/"+i+".csv",v["bars"],v["first_utc"],v["last_utc"])
            label="חוזים רבעוניים" if i=="5m" else "חושב מ־5 דקות"
        else:
            selected=direct
            label="<bdi>NQ1!</bdi> ישיר"
        records.append(selected)
        if selected != direct:
            records.append(direct)
        rows.append(f"""<tr><th>{title}</th><td>{label}</td><td dir="ltr">{selected['first_open_utc'][:10]}</td>
          <td dir="ltr">{selected['last_open_utc'][:10]}</td><td>{selected['bars']:,}</td>
          <td><a href="{selected['file']}">קובץ CSV</a></td>
          <td><a href="{direct['file']}">{direct['bars']:,} נרות</a></td></tr>""")
    with (ROOT/"timeframes.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(records[0]))
        w.writeheader()
        w.writerows(records)
    missed = ", ".join(ext["missing_contracts"])
    warning = f"<p class='warn'>חוזים חסרים בסדרה הרבעונית <bdi>{escape(missed)}</bdi></p>" if missed else ""
    if ext.get("reconstructed_contracts"):
        restored = escape(", ".join(ext["reconstructed_contracts"]))
        warning += (f"<p class='warn'>נרות 5, 15 ו־30 דקות בחוזה <bdi>{restored}</bdi> שוחזרו משניות. "
                    "יש פער בין 13.12.2024 לתחילת הכיסוי ב־05.01.2025 לפי UTC. "
                    "קובץ הדקה כולל גם ימים חלקיים. הסדרות אינן רציפות.</p>")
    counts = " · ".join(f"{i} &nbsp; {v.get('price_disagreement',0):,} / {v['overlap']:,}" for i,v in overlap.items() if 'overlap' in v)
    page = """<!doctype html>
<html lang="he" dir="rtl"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>ארכיון NQ · TradingView</title><style>
body{background:#0b1019;color:#f0f4fb;font:16px/1.6 Arial,sans-serif;margin:auto;max-width:1100px;padding:4vw}
h1{font-size:clamp(28px,5vw,44px);margin:.2em 0}h2{font-size:21px;margin:28px 0 6px}
p{margin:4px 0 16px;color:#c3cfe2}bdi{direction:ltr}a{color:#8ac6ff;text-underline-offset:.2em}
small{color:#6ae2bf;font-weight:bold}div{overflow:auto;border:1px solid #273850;border-radius:12px}
table{border-collapse:collapse;width:100%;white-space:nowrap;background:#111a29;font-variant-numeric:tabular-nums}
th,td{border-bottom:1px solid #273850;text-align:right;padding:12px}
thead th{color:#9fb1ce;font-size:14px;background:#162338}tr:hover{background:#1b2b43}.warn{color:#ffc66b}
</style></head><body>
<small>TradingView · NQ · 25.12.2026</small><h1>ארכיון נרות NQ</h1>
<p>שבעה טווחים עם מחיר פתיחה, גבוה, נמוך, סגירה ונפח. התאריכים בטבלה לפי רגע פתיחת הנר ב־UTC. נר יומי יכול להיפתח בערב לפני יום המסחר.</p>
<div><table><thead><tr><th>טווח</th><th>מקור</th><th>פתיחה ראשונה</th><th>פתיחה אחרונה</th><th>נרות</th><th>סדרה ארוכה</th><th>הורדה ישירה <bdi>NQ1!</bdi></th></tr></thead>
<tbody>""" + "".join(rows) + f"""</tbody></table></div>
{warning}
<h2>איך להשתמש בנתונים</h2>
<p>בסדרת הדקה יש {minutes["days"]:,} ימי מסחר עם נתונים מלאים או חלקיים. נבחר בכל יום הקובץ עם מספר הדקות הגדול ביותר. <a href="minute_history/sessions.csv">מקור וכיסוי לפי יום</a> · <a href="derived_eth/gaps.csv">פערים בשחזור מנתוני שנייה</a></p>
<p>ב־5, 15 ו־30 דקות נשמר שם החוזה בכל שורה. אין התאמת מחירי עבר במעבר לחוזה הבא. <a href="extended/rolls.csv">מועדי גלגול</a> · <a href="extended/coverage.csv">כיסוי יומי</a> · <a href="bars/coverage.csv">כל קובצי המקור</a></p>
<p>לבדיקות בשעות 09:30–16:00 בניו יורק בלבד זמינים 433 סשנים שעברו בדיקת שלמות מחמירה. <a href="derived_rth/1m.csv">דקה בשעות הרגילות</a> · <a href="derived_rth/coverage.csv">כיסוי בכל הטווחים</a></p>
<h2>בקרת איכות</h2>
<p>מספר נרות עם פער במחיר מתוך הנרות החופפים בין החוזה הרבעוני לשחזור משניות בשעות הרגילות <bdi>{counts}</bdi>. <a href="overlap_differences.csv">כל הפערים במחיר ובנפח</a></p>
<p>יש הפסקות במסחר וחוסרים בנתונים. אין השלמת מחירים מלאכותית. אין להסיק מנר מה קדם למה כשהסטופ והיעד בתוך אותו נר.</p>
<p><a href="README.md">הסברים מלאים</a> · <a href="timeframes.csv">טבלת טווחים</a> · <a href="SHA256SUMS.txt">בדיקת שלמות</a></p></body></html>"""
    (ROOT/"index.html").write_text(page,encoding="utf8")


if __name__=="__main__":
    create()
