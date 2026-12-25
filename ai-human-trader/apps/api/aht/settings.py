import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

from .crosstrade import CrossTradeSettings

DEFAULT_MODEL = "gpt-4.1-mini-2025-04-14"
logger = logging.getLogger("aht")


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return json.dumps({"ts": self.formatTime(record), "level": record.levelname,
                           "component": record.name, "event": record.getMessage()})


def configure_logging() -> None:
    if logger.handlers:
        return
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False


@dataclass(frozen=True)
class Settings:
    ui_token: str
    bridge_secret: str
    database_url: str
    redis_url: str | None
    origin: str
    artifact_dir: Path
    openai_key: str | None = None
    model: str = DEFAULT_MODEL
    pricing: tuple[float, float] | None = (0.40, 1.60)
    provider_ai_allowed: bool = False
    crosstrade: CrossTradeSettings | None = None
    external_market_feed: bool = False

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv()
        token = os.getenv("AHT_UI_TOKEN", "")
        bridge = os.getenv("AHT_BRIDGE_SECRET", "")
        if len(token) < 32 or len(bridge) < 32 or token == bridge:
            raise RuntimeError("Run scripts/install.ps1 to generate distinct local credentials")
        Path("var").mkdir(exist_ok=True)
        model = os.getenv("AHT_OPENAI_MODEL") or DEFAULT_MODEL
        incoming = os.getenv("AHT_INPUT_USD_PER_MILLION")
        outgoing = os.getenv("AHT_OUTPUT_USD_PER_MILLION")
        pricing = (0.40, 1.60) if model == DEFAULT_MODEL else None
        if incoming and outgoing:
            pricing = (float(incoming), float(outgoing))
        if pricing and not all(0 < value < 10000 for value in pricing):
            raise ValueError("Both OpenAI rates must be positive, finite USD values")
        cross_values = [os.getenv(name, "").strip() for name in (
            "AHT_CROSSTRADE_DEMO_ACCOUNT", "AHT_CROSSTRADE_TOKEN",
        )]
        crosstrade = CrossTradeSettings(*cross_values) if all(cross_values) else None
        return cls(
            token, bridge, os.getenv("AHT_DATABASE_URL") or "sqlite+aiosqlite:///var/trader.db",
            os.getenv("AHT_REDIS_URL") or None,
            (os.getenv("AHT_ORIGIN") or "http://127.0.0.1:5173").rstrip("/"),
            Path(os.getenv("AHT_ARTIFACT_DIR") or "var/evidence"),
            os.getenv("OPENAI_API_KEY") or None, model, pricing,
            os.getenv("AHT_ALLOW_PROVIDER_AI", "false").lower() == "true",
            crosstrade, os.getenv("AHT_EXTERNAL_MARKET_FEED", "false").lower() == "true",
        )
