import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import cv2
import numpy as np
from numpy.typing import NDArray

from .market import Market

Image = NDArray[np.uint8]


@dataclass(frozen=True)
class ChartInput:
    frames: dict[str, list[dict[str, Any]]]
    label: str
    levels: dict[str, Any]
    coverage_started_at: float | None = None

    @classmethod
    def capture(cls, market: Market, timeframes: tuple[str, ...], label: str) -> "ChartInput":
        return cls(market.chart_data(timeframes, 52), label, market.levels())


def render_chart(frame: str, data: ChartInput) -> Image:
    image = np.full((270, 460, 3), (25, 20, 18), dtype=np.uint8)
    canvas_color = (160, 155, 147)
    cv2.putText(image, f"{data.label}  |  {frame}", (12, 20), cv2.FONT_HERSHEY_SIMPLEX,
                0.44, (220, 222, 225), 1, cv2.LINE_AA)
    candles = data.frames[frame]
    if not candles:
        return image
    lo = min(float(candle["low"]) for candle in candles)
    hi = max(float(candle["high"]) for candle in candles)
    span = max(hi - lo, 0.25)
    volume = max(1, max(int(candle["volume"]) for candle in candles))

    def y(price: float) -> int:
        return 206 - round(170 * (price - lo) / span)

    for step in range(5):
        level = lo + span * step / 4
        row = y(level)
        cv2.line(image, (12, row), (389, row), (56, 48, 42), 1)
        cv2.putText(image, f"{level:.2f}", (392, row + 4), cv2.FONT_HERSHEY_SIMPLEX, 0.36,
                    canvas_color, 1, cv2.LINE_AA)
    points = []
    stride = 369 / len(candles)
    for index, candle in enumerate(candles):
        x = 17 + round(index * stride)
        color = (173, 220, 82) if candle["close"] >= candle["open"] else (117, 94, 244)
        cv2.line(image, (x, y(candle["low"])), (x, y(candle["high"])), color, 1)
        half = max(1, round(stride * 0.27))
        cv2.rectangle(image, (x - half, y(candle["open"])), (x + half, y(candle["close"])), color, -1)
        height = round(29 * candle["volume"] / volume)
        cv2.line(image, (x, 246), (x, 246 - height), color, 2)
        if lo <= candle["vwap"] <= hi:
            points.append((x, y(candle["vwap"])))
    if len(points) > 1:
        cv2.polylines(image, [np.array(points, dtype=np.int32)], False, (220, 166, 126), 1)
    for key, color in (("poc", (147, 145, 239)), ("session_high", (116, 151, 111)),
                       ("session_low", (113, 100, 153))):
        price_level = data.levels.get(key)
        if price_level is not None and lo <= price_level <= hi:
            cv2.line(image, (12, y(price_level)), (386, y(price_level)), color, 1)
    return image


def encoded(image: Image) -> bytes:
    success, buffer = cv2.imencode(".png", image)
    if not success:
        raise RuntimeError("Image encoding failed")
    return buffer.tobytes()


class ChartRenderer(Protocol):
    def render(self, data: ChartInput) -> tuple[bytes, dict[str, bytes]]: ...


class OpenCVChartRenderer:
    def render(self, data: ChartInput) -> tuple[bytes, dict[str, bytes]]:
        frames = {frame: render_chart(frame, data) for frame in data.frames}
        mosaic = np.full((((len(frames) + 1) // 2) * 270, 920, 3), (16, 14, 13), dtype=np.uint8)
        for index, image in enumerate(frames.values()):
            top, left = index // 2 * 270, index % 2 * 460
            mosaic[top:top + 270, left:left + 460] = image
        return encoded(mosaic), {frame: encoded(image) for frame, image in frames.items()}


def visual_change(previous: bytes, current: bytes) -> float:
    a = cv2.imdecode(np.frombuffer(previous, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
    b = cv2.imdecode(np.frombuffer(current, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
    if a is None or b is None or a.shape != b.shape:
        return 1.0
    return float(cv2.absdiff(a, b).mean() / 255)


async def archive(directory: Path, snapshot_id: str, frames: dict[str, bytes]) -> list[str]:
    def write() -> list[str]:
        directory.mkdir(parents=True, exist_ok=True)
        names = []
        for frame, image in frames.items():
            name = f"{snapshot_id}-{frame}.png"
            path = directory / name
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(image)
            tmp.replace(path)
            names.append(name)
        return names

    return await asyncio.to_thread(write)
