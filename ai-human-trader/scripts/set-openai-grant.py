"""Record the active monthly Pro grant balance from OpenAI Credit Grants."""

import argparse
from datetime import UTC, date, datetime, time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

from aht.openai_budget import BudgetGuard

GRANT_MICROS = 100_000_000


def balance_micros(text: str) -> int:
    try:
        amount = Decimal(text)
        if not amount.is_finite() or not 0 <= amount <= 100:
            raise ValueError
        return int(amount * 1_000_000)
    except (InvalidOperation, ValueError) as error:
        raise argparse.ArgumentTypeError("Enter the verified US dollar balance between 0 and 100") from error


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--remaining", required=True, type=balance_micros,
                        help="USD remaining on the current Pro grant line, excluding purchased credits")
    parser.add_argument("--cycle-start", type=date.fromisoformat,
                        help="Pro billing cycle start date, required when initializing the ledger")
    args = parser.parse_args()
    path = Path(__file__).resolve().parents[1] / "var" / "openai-budget.sqlite3"
    now = datetime.now(UTC)
    if path.exists():
        budget = BudgetGuard(path)
        if budget.snapshot(now).authorized:
            budget.tighten_remaining(now, args.remaining)
        else:
            budget.authorize_period(now, GRANT_MICROS - args.remaining)
    else:
        if args.cycle_start is None:
            parser.error("--cycle-start is required for the initial ledger")
        anchor = datetime.combine(args.cycle_start, time.min, tzinfo=ZoneInfo("Asia/Jerusalem"))
        first = anchor.astimezone(UTC)
        if first > now or (now - first).days > 30:
            parser.error("--cycle-start must be the current billing period")
        budget = BudgetGuard.initialize(path, monthly_limit_micros=GRANT_MICROS, renewal_anchor=anchor,
                                        opening_spent_micros=GRANT_MICROS - args.remaining)
    snapshot = budget.snapshot(now)
    print(f"Bot allowance: ${snapshot.remaining_micros / 1_000_000:.2f}; "
          f"ends {snapshot.period_end.astimezone(ZoneInfo('Asia/Jerusalem')).isoformat()}")


if __name__ == "__main__":
    main()
