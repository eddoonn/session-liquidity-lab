"""One optional simulated retest of a confirmed first-touch Discord entry."""

from dataclasses import dataclass

import pandas as pd

from signal_delivery import pretty
from signals import HOUR, MAX_AGE, MIN

LABEL = "🟡 EXPERIMENTAL · 5M CONFIRMATION + RETEST"


@dataclass
class Retest:
    seeds: list[dict]
    confirmed: str | None = None

    def __post_init__(self):
        first = self.seeds[0]
        self.buy = first["side"] == "BUY"
        self.level = first["level"]
        self.limit = first["reference"]
        # The minute following the sweep is minute 1. Minute 15 is included.
        expiry = pd.Timestamp(first["quote_time_utc"]).floor("min") + 16 * MIN
        day = pd.Timestamp(first["session"], tz="UTC")
        self.cutoffs = {
            r["setup"]: min(
                expiry, day + (27 if r["setup"] == "Optimized" else 31) * HOUR
            )
            for r in self.seeds
        }

    def advance(self, previous, quote, now):
        stamp, bid, ask = quote
        prev, last_bid, last_ask = previous
        if stamp <= prev or not self.seeds:
            return []
        if max(now, stamp) >= max(self.cutoffs.values()):
            self.seeds = []
            return []
        if self.confirmed is None:
            # Only the final tick BEFORE the UTC boundary can confirm the candle.
            if prev.floor("5min") == stamp.floor("5min"):
                return []
            inside = last_bid > self.level if self.buy else last_ask < self.level
            if not inside:
                return []
            self.confirmed = stamp.floor("5min").isoformat()
        if not (ask < self.limit if self.buy else bid > self.limit):
            return []
        # Consume the first strict cross even if delivery would now be stale.
        seeds, self.seeds = self.seeds, []
        if not -2 <= (now - stamp).total_seconds() <= MAX_AGE:
            return []
        # Match the research limit fill, allowing improvement at a new minute's open.
        price = (
            (ask if self.buy else bid)
            if stamp.floor("min") > prev.floor("min")
            else self.limit
        )
        shift = price - self.limit
        return [
            dict(
                r,
                variant=LABEL,
                sweep_time=r["quote_time_utc"],
                sweep_price=self.limit,
                confirmed=self.confirmed,
                time_utc=now.isoformat(),
                quote_time_utc=stamp.isoformat(),
                bid=bid,
                ask=ask,
                spread_pips=(ask - bid) * 100,
                reference=price,
                stop=r["stop"] + shift,
                target=r["target"] + shift,
            )
            for r in seeds
            if max(now, stamp) < self.cutoffs[r["setup"]]
        ]


def retest_message(rows):
    r = rows[0]
    title, body = pretty(rows)
    setups = " + ".join(x["setup"] for x in rows)
    return (
        f"**{LABEL}**\n**DEMO ENTRY · {title}** · {setups}\n"
        f"Session {r['session']} UTC · Sweep {r['sweep_price']:.3f} at {pd.Timestamp(r['sweep_time']):%H:%M:%S} UTC\n"
        f"5m close confirmed at {pd.Timestamp(r['confirmed']):%H:%M} UTC · Simulated limit fill\n"
        f"{body}"
    )
