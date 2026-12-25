"""Daily research. The desk independently verifies published selectors and entry filters."""
import asyncio
import json
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from openai import AsyncOpenAI

from . import (
    fill_quality,
    learning_archive,
    learning_brackets,
    learning_calls,
    learning_coverage,
    learning_history,
    learning_ideas,
    learning_paper,
    learning_promotion,
    learning_router,
    learning_rules,
)
from .entry_review import EntryReview
from .learning import NY, Record, _closed, _json, _through
from .openai_budget import BudgetGuard

LOG = logging.getLogger(__name__)
METHOD = (
    "היומן היומי מציג עסקאות סגורות לפני עמלות. גם עסקאות ללא סימולציה תקינה יכולות להציע נושא "
    "למחקר. בחירת מודלים ואימות כללים מסתמכים על מדידות סימולציה תקינות בלבד. "
    "החולשות מבוססות על קבוצות של 3 איתותים ומעלה ב־20 ימי נתונים אחרונים. בדוח הראשון נעשה שימוש "
    "רק בעסקאות NQ סגורות עם כמות ידועה. בארכיון דגימה כל 30 שניות, השהיה של שנייה, ללא מניות. "
    "בפייפר דגימה ברגע החלטת הבוט, גם בהמתנה. לכל הצעה בנפרד חוזה אחד, יעד וסטופ של 30 טיקים, "
    "עד 180 שניות, Bid/Ask, טיק לרעה בכניסה וביציאת שוק, עמלה של 3.10 דולר. "
    "בבדיקה נוספת לסטאפים חדשים נבדקות רק החלטות המתנה עם 30/30 עד סטופ או יעד. "
    "היציאות הדינמיות נמדדות מול 30/30 במילוי מדומה משותף ללא קציבת זמן. "
    "השוואות מודלים מותנות באיתות המקורי. סכומי האיתותים אינם תשואה של חשבון."
)
METHOD_EN = (
    "Closed journal trades before fees inform discovery even if replay failed. "
    "Only valid simulation measurements inform model selection and rule validation. "
    "Weaknesses use at least 3 signals per group over the latest 20 observed days. The initial journal "
    "report includes closed NQ trades with known quantities only. Archive scans every 30s with a 1s delay "
    "and no equities. Forward paper uses decision timestamps including WAIT. Each proposal uses one NQ, "
    "30/30 ticks, 180s, bid/ask, one adverse tick on entry and market exits, $3.10 round trip. Model "
    "comparisons are conditional on the original signal. Additional paper checks use untimed 30/30 on "
    "WAIT for new setups and paired untimed exits on eligible signals. Signal totals do not represent account returns."
)


def reports(path: Path, day: str | None = None) -> Record:
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        days = [r[0] for r in db.execute("SELECT day FROM lab_days ORDER BY day DESC")]
        row = db.execute("SELECT report FROM lab_days WHERE day=?", (day or (days[0] if days else ""),)).fetchone()
        return {"days": days, "report": json.loads(row[0]) if row else None}


def _journal(path: Path, through: str) -> list[Record]:
    if not path.is_file():
        return []
    rows = []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='entries'").fetchone():
            return []
        for payload, in db.execute("SELECT payload FROM entries ORDER BY decided_at"):
            r = json.loads(payload)
            quantity, gross = r.get("quantity"), r.get("gross_pnl_usd")
            if (not r.get("closed") or type(quantity) is not int or quantity < 1
                    or type(gross) not in (int, float)
                    or not str(r.get("symbol", "")).split(":")[-1].startswith("NQ")):
                continue
            day = datetime.fromisoformat(r["decided_at"]).astimezone(NY).date().isoformat()
            if day <= through:
                rows.append(dict(day=day, setup="absorption" if r.get("absorption_confirmation") else r["setup"],
                                 side=r["side"], eligible=True, model=r.get("decision_model") or "unknown",
                                 net_usd=round(gross - 3.10 * quantity, 2)))
    return rows


def _next(path: Path, history: Path, through: str) -> tuple[str, list[Record]] | None:
    with closing(sqlite3.connect(path, timeout=2)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='lab_days'").fetchone():
            return None
        row = db.execute("SELECT min(day) FROM decisions WHERE day<=? AND day NOT IN (SELECT day FROM lab_days)",
                         (through,)).fetchone()[0]
        if row:
            if (db.execute("SELECT 1 FROM decisions WHERE day=? AND status='pending'", (row,)).fetchone()
                    or db.execute("SELECT 1 FROM lab_setup_trials WHERE day=? AND result IS NULL", (row,)).fetchone()
                    or db.execute("SELECT 1 FROM lab_brackets WHERE day=? AND result IS NULL", (row,)).fetchone()
                    or db.execute("SELECT 1 FROM lab_tape WHERE day=? AND (buy IS NULL OR sell IS NULL)",
                                  (row,)).fetchone()):
                return None
            return row, []
        if db.execute("SELECT 1 FROM lab_days LIMIT 1").fetchone():
            return None
    journal = _journal(history, through)
    return (journal[-1]["day"], journal) if journal else None


def _read(path: Path, day: str, journal: list[Record], history: Path | None = None) -> Record:
    with closing(sqlite3.connect(path, timeout=2)) as db:
        db.execute("BEGIN")
        prior = db.execute("SELECT report,ideas FROM lab_days WHERE day<? ORDER BY day DESC LIMIT 1",
                           (day,)).fetchone()
        rows = _closed(db, day)
        current = [r for r in rows if r["day"] == day]
        previous = json.loads(prior[0]) if prior else {}
        items = json.loads(prior[1]) if prior else []
        selected = dict(db.execute("SELECT id,selected FROM lab_tape WHERE day=? AND selected IS NOT NULL", (day,)))
        for row in current:
            row["selected"] = selected.get(row["decision_id"])
        counts = db.execute("SELECT count(*),sum(status='invalid'),sum(json_extract(summary,'$.eligible')=0) "
                            "FROM decisions WHERE day=?", (day,)).fetchone()
        sample = journal or rows
        recent = set(sorted({r["day"] for r in sample})[-20:])
        groups = learning_ideas.weaknesses([r for r in sample if r["day"] in recent])
        # Do not combine executed journal P&L and simulated P&L. The historical sample
        # can inform one idea candidate, never a benchmark, policy or forward outcome.
        historical = [] if journal else learning_history.discovery(path, day, {r["day"] for r in rows})
        coverage = learning_coverage.coverage(db, history, day) if history and not journal else None
        evaluation = learning_rules.evaluate(rows, through_day=day)
        return dict(current=current, rows=rows, groups=groups, historical=historical, coverage=coverage,
                    previous=previous, items=items,
                    decisions=len(journal) or counts[0], closed=len(journal) or len(current),
                    invalid=counts[1] or 0, blocked=counts[2] or 0,
                    rules={"active": evaluation["active"], "version": evaluation["version"]})


def _routed(rows: list[Record]) -> Record:
    """Only use the model choice recorded before outcomes. Missing reviews are never treated as WAIT."""
    trades = []
    skipped = unavailable = 0
    for row in rows:
        selected = row.get("selected")
        if not row.get("eligible") or not selected:
            continue
        if selected != row["model"]:
            if row.get("challenger", {}).get("model") != selected:
                unavailable += 1
                continue
            if not learning_router.confirms(row, row["challenger"]):
                skipped += 1
                continue
        trades.append(row)
    return dict(learning_paper.metrics(trades), skipped=skipped, unavailable=unavailable)


def _publish(path: Path, day: str, data: Record, bootstrap: bool, source: str, proposals: list[Record],
             reason: str | None) -> None:
    previous, items = data["previous"], data["items"]
    changes: list[Record] = []
    with closing(sqlite3.connect(path, timeout=2)) as db:
        pairs = {key[5:]: json.loads(result).get("value") for key, result in db.execute(
            "SELECT id,result FROM lab_calls WHERE id LIKE 'pair:%' AND report_day<=? AND result IS NOT NULL",
            (day,))}
        for row in data["rows"]:
            if answer := pairs.get(row["decision_id"]):
                row["challenger"] = answer
        selection = learning_router.evaluate(data["rows"], through_day=day)
        # Include actual confirmations in the forward display, without changing the outcome-blind sample
        # used to select a model. These are still scored at the benchmark price, not the broker fill.
        observed = {key: json.loads(answer) for key, answer in db.execute(
            "SELECT c.id,c.answer FROM lab_confirmations c JOIN decisions d ON c.id=d.id WHERE d.day=?", (day,))}
        forward = [{**row, "challenger": observed[row["decision_id"]]} if row["decision_id"] in observed else row
                   for row in data["current"]]
        old_policy = {r["setup"]: r["model"] for r in previous.get("router", []) if r["model"]}
        for setup in sorted(set(old_policy) | set(selection["policy"])):
            model = selection["policy"].get(setup)
            if old_policy.get(setup) != model:
                changes.append(dict(text=f"בחירת המודל עבור {setup} עברה ל־{model or 'ברירת המחדל'}",
                                    text_en=f"Selector for {setup} changed to {model or 'default'}"))
        if previous and previous["rules"] != data["rules"]:
            changes.append(dict(text="גרסת כלל הסימולציה התעדכנה", text_en="Paper rule version changed"))
        tape = learning_paper.tape(db, day)
        live_days = {r["day"] for r in tape}
        known = {item["rule"]["id"] for item in items}
        new = [p for p in proposals if learning_ideas.idea_id(p) == p["id"] and p["id"] not in known]
        archive_days = set(previous.get("archive_days", []))
        if new:
            archive = [r for r in learning_archive.load(day) if r["day"] not in live_days]
            archive_days = {r["day"] for r in archive}
            history = sorted(archive + tape, key=lambda r: r["decided_at"])
            for rule in new:
                test = learning_paper.score(rule, history, forward=False)
                items.insert(0, dict(rule=rule, source=source, created_day=day, active=True, backtest=test))
            changes.append(dict(text=f"נוספו {len(new)} הצעות לבקטסט ולבדיקה על נתונים חדשים",
                                text_en=f"{len(new)} new proposals entered backtest and forward paper"))
        results: list[Record] = []
        for item in items:
            rule = item["rule"]
            if item["active"]:
                paper = learning_paper.score(rule, tape, forward=True)
                before = item.get("status", "collecting")
                phase = learning_paper.phase(item["backtest"], paper, before)
                if phase != before and phase in {"paused", "passed", "rejected"}:
                    label = {"paused": "הושהה", "passed": "עבר אימות בפייפר", "rejected": "נפסל"}[phase]
                    changes.append(dict(text=f"{rule['title']} {label}", text_en=f"{rule['id']} {phase}"))
                item.update(status=phase, active=phase not in {"paused", "rejected"}, paper=paper)
            item["native"] = learning_paper.native_score(db, day, rule)
            results.append(dict(id=rule["id"], title=rule["title"], rationale=rule["rationale"], side=rule["side"],
                                native=item["native"],
                                description=learning_ideas.describe(rule), description_en=learning_ideas.describe_en(rule),
                                **{k: item[k] for k in ("source", "created_day", "backtest", "status", "paper")}))
        brackets = learning_brackets.evaluate(learning_paper.bracket_rows(db, day), through_day=day)
        if brackets["status"] != previous.get("brackets", {}).get("status", "gathering"):
            change = {"active": "הסטופ והיעד הדינמיים עברו את שתי הבדיקות",
                      "validating": "היציאות הדינמיות עברו לבדיקה על מדגם חדש",
                      "rolled_back": "היציאות הדינמיות הושבתו לאחר ירידה בביצועים",
                      "gathering": "היציאות הדינמיות חזרו לאיסוף מדגם"}[brackets["status"]]
            changes.append(dict(text=change, text_en=f"Dynamic exits changed to {brackets['status']}"))
        at = datetime.now(UTC).isoformat()
        report = dict(day=day, generated_at=at, provisional=bootstrap,
                      source="journal" if bootstrap else "simulation", weaknesses=data["groups"],
                      coverage=data.get("coverage"),
                      historical_research=data.get("historical", []),
                      ideas=results, router=selection["per_setup"], routed=_routed(forward), brackets=brackets,
                      changes=changes, cost=learning_calls.cost(db, day, reason),
                      methodology=METHOD, methodology_en=METHOD_EN,
                      research_days=len(archive_days | live_days), archive_days=sorted(archive_days),
                      **{k: data[k] for k in ("decisions", "closed", "blocked", "invalid", "rules")})
        # Replaying the archive may take seconds. Keep it outside the journal write lock.
        valid = [] if bootstrap else learning_promotion.evaluate(db, day, items, draft_at=datetime.fromisoformat(at))
        report["promoted_ids"] = [rule["id"] for rule in valid]
        report["native_priority"] = next(iter(data.get("native_priorities", [])), None)
        was = set(previous.get("promoted_ids", []))
        enabled = set(report["promoted_ids"])
        for item in items:
            key = item["rule"]["id"]
            if key in was ^ enabled:
                text = "עבר אימות למסחר" if key in enabled else "יצא מרשימת הסטאפים המאומתים"
                changes.append(dict(text=f"{item['rule']['title']} {text}",
                                    text_en=f"{key} {'validated' if key in enabled else 'withdrawn'}"))
        # Use publication time, not start of archive reconstruction, as the forward cutoff.
        at = datetime.now(UTC).isoformat()
        report["generated_at"] = at
        with db:
            db.execute("INSERT OR IGNORE INTO lab_days VALUES(?,?,?,?,?)",
                       (day, at, _json(report), _json(selection["policy"]), _json(items)))


def _native_priorities(path: Path, history: Path, day: str) -> list[Record]:
    samples = fill_quality.daily_strategy_sample(EntryReview(history).native_entries(), path, day)
    actual = learning_ideas.weaknesses(samples)
    replay = learning_ideas.weaknesses([{**row, "net_usd": row["replay_per_contract_usd"]} for row in samples])
    confirmed = {(r["setup"], r["side"], r["model"]): r["net_usd"] for r in replay}
    return [{**row, "replay_net_usd": confirmed[key]} for row in actual
            if (key := (row["setup"], row["side"], row["model"])) in confirmed]


def _questions(data: Record) -> list[Record]:
    """Reserve space in the existing proposal request. Never pool gross and simulated outcomes."""
    actual = learning_ideas._aggregate((data.get("coverage") or {}).get("weaknesses", []))
    groups, archived = data["groups"], data["historical"]
    # Prioritize a current execution weakness even if every comparison was interrupted.
    native = learning_ideas._aggregate(data.get("native_priorities", []))
    ordered = [*native[:1], *actual[:1], *groups[:2], *archived, *actual[1:], *groups[2:]]
    unique: dict[tuple[str, str, str], Record] = {}
    for item in ordered:
        unique.setdefault((item["setup"], item["side"], item["model"]), item)
    return list(unique.values())[:4]


async def catch_up(path: Path, history: Path, client: AsyncOpenAI | None, budget: BudgetGuard | None,
                   now: datetime) -> int:
    through = _through(now)
    generated = 0
    while target := await asyncio.to_thread(_next, path, history, through):
        day, journal = target
        data = await asyncio.to_thread(_read, path, day, journal, history)
        try:
            data["native_priorities"] = await asyncio.to_thread(_native_priorities, path, history, day)
        except (OSError, sqlite3.Error, ValueError):
            LOG.warning("The prior day's native fills could not be matched for setup prioritization")
        review = learning_calls.Reviews(path, day, client, budget)
        source = "local"
        proposals: list[Record] = []
        if (journal or any(r["eligible"] for r in data["current"])
                or (data["coverage"] or {}).get("weaknesses") or data.get("native_priorities")):
            source, proposals = await review.propose(_questions(data))
        if not journal:
            await review.pair(data["current"])
        if not proposals and not review.reason and not any(r["eligible"] for r in data["current"]):
            review.reason = "no_sample"
        await asyncio.to_thread(_publish, path, day, data, bool(journal), source, proposals, review.reason)
        generated += 1
    return generated


async def run(path: Path, history: Path, key: str | None, org: str | None, budget: BudgetGuard | None,
              refresh: Callable[[], Awaitable[None]] | None = None) -> None:
    client = None
    try:
        if key and org and budget:
            client = AsyncOpenAI(api_key=key, organization=org, timeout=25, max_retries=0)
        while True:
            try:
                await catch_up(path, history, client, budget, datetime.now(UTC))
            except Exception as error:
                LOG.error("Daily paper review needs attention (%s)", type(error).__name__)
            if refresh is not None:
                await refresh()
            await asyncio.sleep(60)
    finally:
        if client:
            await client.close()

