"""One-day encrypted transfer between the two GitHub-hosted runners."""

import io
import json
import os
import time
import zipfile
from dataclasses import asdict
from pathlib import Path

import pandas as pd
import requests
from cryptography.fernet import Fernet, InvalidToken

from signal_exits import Book
from signal_health import REPO
from signal_retest import Retest

BASE = f"https://api.github.com/repos/{REPO}/actions/artifacts"


class Transfer:
    def __init__(self, day, key, path, probe=False):
        self.day = str(day.date())
        self.path = Path(path)
        self.box = Fernet(key)
        self.claimed = False
        self.name = (
            "probe-"
            + os.getenv("GITHUB_RUN_ID", "local")
            + "-"
            + os.getenv("GITHUB_RUN_ATTEMPT", "1")
            if probe
            else "usdjpy-" + self.day
        )

    def save(self, book):
        state = {"name": self.name, "day": self.day, "claimed": book is not None}
        if book and book.active:
            stamp, bid, ask = book.last
            state.update(rows=book.rows, last=[stamp.isoformat(), bid, ask])
            if book.pending:
                state["pending"] = asdict(book.pending)
        tmp = self.path.with_suffix(".new")
        tmp.write_bytes(self.box.encrypt(json.dumps(state).encode()))
        tmp.replace(self.path)

    def decode(self, content):
        data = json.loads(self.box.decrypt(content))
        if data["name"] != self.name or data["day"] != self.day:
            raise ValueError("Wrong session or environment")
        self.claimed = data["claimed"]
        pending = Retest(**data["pending"]) if data.get("pending") else None
        if not data.get("rows") and not pending:
            return None
        book = Book(data["rows"] or pending.seeds)
        if not data["rows"]:
            book.rows = []
        book.pending = pending
        stamp, bid, ask = data["last"]
        book.last = (pd.Timestamp(stamp), bid, ask)
        if (
            str(book.day.date()) != self.day
            or not book.entry <= book.last[0] < book.flat
        ):
            raise ValueError("Invalid trade window")
        return book

    def fetch(self, token, timeout=100):
        headers = {
            "Authorization": "Bearer " + token,
            "Accept": "application/vnd.github+json",
        }
        deadline = time.monotonic() + timeout
        while True:
            try:
                res = requests.get(
                    BASE, params={"name": self.name}, headers=headers, timeout=8
                )
                res.raise_for_status()
                for artifact in res.json()["artifacts"]:
                    if artifact["expired"] or artifact["name"] != self.name:
                        continue
                    if artifact["workflow_run"]["head_branch"] != "main":
                        continue
                    aid = int(artifact["id"])
                    reply = requests.get(
                        f"{BASE}/{aid}/zip", headers=headers, timeout=10
                    )
                    reply.raise_for_status()
                    with zipfile.ZipFile(io.BytesIO(reply.content)) as z:
                        if z.getinfo(self.path.name).file_size > 32768:
                            raise ValueError("Oversized transfer")
                        return self.decode(z.read(self.path.name))
            except (
                requests.RequestException,
                zipfile.BadZipFile,
                InvalidToken,
                KeyError,
                ValueError,
            ):
                pass
            if time.monotonic() >= deadline:
                raise SystemExit(
                    "Could not confirm the early worker's encrypted position record."
                )
            time.sleep(3)


def configure(day, probe=False):
    key = os.environ.pop("SIGNAL_STATE_KEY", "")
    if not key:
        raise SystemExit("Missing SIGNAL_STATE_KEY")
    transfer = Transfer(
        day, key, Path(os.environ["RUNNER_TEMP"]) / "positions.bin", probe
    )
    if "GITHUB_OUTPUT" in os.environ:
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
            print("artifact=" + transfer.name, file=out)
    return transfer
