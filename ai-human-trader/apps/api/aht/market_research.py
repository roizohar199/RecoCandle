"""Read daily stock data, listing history, public SEC filings, and official USD/ILS rates."""

import argparse
import json
import os
from datetime import date

import httpx
from dotenv import load_dotenv

from .massive_market_data import massive_daily
from .public_market_data import sec_filings, usd_ils_rates
from .vendor_market_data import alpha_listings, simfin_daily


def required_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise ValueError(f"Set {name} in .env")
    return value


def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="source", required=True)
    for source in ("massive", "simfin", "usd-ils"):
        command = sub.add_parser(source)
        if source != "usd-ils":
            command.add_argument("symbol")
        command.add_argument("--start", type=date.fromisoformat, required=True)
        command.add_argument("--end", type=date.fromisoformat, required=True)
    alpha = sub.add_parser("alpha-listings")
    alpha.add_argument("--date", type=date.fromisoformat)
    alpha.add_argument("--state", choices=("active", "delisted"), default="active")
    alpha.add_argument("--symbol")
    sec = sub.add_parser("sec-filings")
    sec.add_argument("cik")
    sec.add_argument("--limit", type=int, default=10)
    args = parser.parse_args()
    try:
        if args.source == "massive":
            result = massive_daily(args.symbol, args.start, args.end, required_env("MASSIVE_API_KEY"))
        elif args.source == "simfin":
            result = simfin_daily(args.symbol, args.start, args.end, required_env("SIMFIN_API_KEY"))
        elif args.source == "alpha-listings":
            result = alpha_listings(required_env("ALPHA_VANTAGE_API_KEY"), args.date, args.state, args.symbol)
        elif args.source == "sec-filings":
            result = sec_filings(args.cik, required_env("SEC_USER_AGENT"), args.limit)
        else:
            result = usd_ils_rates(args.start, args.end)
    except httpx.HTTPStatusError as error:
        parser.exit(1, f"{args.source} returned HTTP {error.response.status_code}\n")
    except httpx.RequestError:
        parser.exit(1, f"Could not reach {args.source}\n")
    except (ValueError, RuntimeError) as error:
        parser.exit(1, f"{error}\n")
    print(json.dumps(result, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
