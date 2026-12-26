"""Opt-in Discord alerts. Never pass webhook URLs into logs or UI messages."""

import re
import time

import pandas as pd
import requests


def valid_hook(value):
    return bool(
        re.fullmatch(
            r"https://(?:discord(?:app)?\.com|(?:ptb|canary)\.discord\.com)/api/(?:v[0-9]+/)?webhooks/[0-9]+/[A-Za-z0-9_.-]{25,}",
            value,
        )
    )


def load_hook(path):
    if path is None:
        return None
    try:
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            key, _, value = line.partition("=")
            if key.strip() != "DISCORD_WEBHOOK":
                continue
            value = value.strip().strip("\"'")
            if valid_hook(value):
                return value
    except (OSError, UnicodeError):
        pass
    return None


def delivery(url, content):
    """Retry only an explicit short rate limit. An ambiguous timeout may already have delivered."""
    payload = {"content": content, "allowed_mentions": {"parse": []}}
    for attempt in range(2):
        try:
            r = requests.post(
                url,
                params={"wait": "true"},
                json=payload,
                timeout=(3, 5),
                allow_redirects=False,
            )
            if r.status_code == 200 and r.json().get("id"):
                return "Discord accepted the message"
            if r.status_code == 429 and attempt == 0:
                delay = float(r.json().get("retry_after", 60))
                if 0 <= delay <= 5:
                    time.sleep(delay + 0.1)
                    continue
            return f"Discord delivery not confirmed (HTTP {r.status_code})"
        except (requests.RequestException, ValueError, TypeError, AttributeError):
            return "Discord delivery unconfirmed · check your channel"


def pretty(rows):
    row = rows[0]
    if row["event"] == "CUTOFF":
        return (
            "07:00 UTC · Demo cutoff",
            "The exit deadline has arrived. Check any open USD/JPY demo position manually.",
        )
    if row["event"] == "MISSED":
        return (
            "Earlier touch · no new signal",
            "A level was already touched before the stream resumed. Further entries are suppressed for this session.",
        )
    title = f"USD/JPY   {row['side']}   {row['reference']:.3f}"
    body = [
        f"GMO quote at {pd.Timestamp(row['quote_time_utc']):%H:%M:%S} UTC   ·   {row['spread_pips']:.1f} pip spread",
        f"Trigger {row['level']:.3f}   ·   NY range {row['ny_ratio']:.2f}×   ·   ATR {row['atr_ratio']:.2f}×",
    ]
    for r in rows:
        body.append(
            f"{r['setup']}     Stop {r['stop']:.3f}     Target {r['target']:.3f}"
        )
    body.extend(
        [
            f"Time exit by {pd.Timestamp(row['flat_utc']):%d %b %H:%M} UTC",
            "Check your demo broker’s current price. No order was placed.",
        ]
    )
    return title, "\n".join(body)
