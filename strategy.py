"""Frozen v3 session definitions. All times refer to UTC bar opens."""

from dataclasses import dataclass
import pandas as pd
from engine import atr_values

HOUR = pd.Timedelta(hours=1)


@dataclass(frozen=True)
class Book:
    name: str
    ref: int
    start: int
    cancel: int
    flat: int
    buffer: float
    stop: float
    target: float
    cost: float
    be: float | None = None

    def hourly_spec(self):
        return dict(
            ref_win=(self.ref, self.start),
            ref_off=int(self.flat > 24),
            act_win=(self.start, self.cancel % 24),
            mode="rev",
            trigger="sweep",
            confirm=False,
            buf=self.buffer,
            atr_len=10,
            mult=self.stop,
            tp=self.target,
            exit_hour=(self.flat - 1) % 24,
            be_trigger=self.be,
            weekdays=[0, 1, 2, 3],
            max_hold=48,
            strict_session=True,
        )


GOLD = Book("GOLD", 6, 13, 17, 19, 0.25, 0.75, 1, 0.35, 0.5)
# 06:00 candle closes at 07:00. Expire unfilled orders then as well.
JPY = Book("USDJPY", 19, 22, 31, 31, 1.25, 1, 0.75, 0.024)
BOOKS = {b.name: b for b in (GOLD, JPY)}


@dataclass(frozen=True)
class Plan:
    high: float
    low: float
    atr: float
    sell: float
    buy: float
    risk: float


def plan(hours, book, day, atr=None):
    """Freeze prices before the entry window. No substitution of prior session levels."""
    start = day + book.start * HOUR
    end = hours.index.searchsorted(start)
    if end < 11 or not hours.index[end - 11 : end].equals(
        pd.date_range(start - 11 * HOUR, periods=11, freq="h")
    ):
        raise ValueError("incomplete hourly history")
    if atr is None:
        window = hours.iloc[end - 11 : end]
        if window.isna().any().any() or (window.High.iloc[1:] <= window.Low.iloc[1:]).any():
            raise ValueError("inactive or incomplete candle")
        atr = atr_values(window, 10)
        a = float(atr[-1])
    else:
        a = float(atr[end - 1])
    ref = hours.iloc[end - (book.start - book.ref) : end]
    high, low = float(ref.High.max()), float(ref.Low.min())
    if not (a > 0 and high > low):
        raise ValueError("inactive market")
    return Plan(high, low, a, high + book.buffer * a, low - book.buffer * a, book.stop * a)
