"""Local Windows desktop and sound alerts for manual demo testing."""

import argparse
import json
import os
import queue
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import pandas as pd

from signal_delivery import delivery, load_hook, pretty
from signals import HOUR, MODES, Journal, monitor, session, stream, trigger, utc

NAVY = "#102e3b"
INK = "#143947"
MUTED = "#526b76"
TEAL = "#006f61"
PAPER = "#edf3f2"
WHITE = "#ffffff"
GOLD = "#ecbd6b"
TITLE = "USD/JPY · Demo signal desk"
HOME = (
    Path(os.getenv("LOCALAPPDATA", str(Path.home()))) / "SessionLiquidityLab" / "USDJPY"
)


def sample():
    day = pd.Timestamp("2026-12-21", tz="UTC")
    at = day + 22 * HOUR + pd.Timedelta(minutes=12)
    return trigger(
        {
            "atr": 0.18,
            "sell": 150.40,
            "buy": 149.30,
            "atr_ratio": 1.37,
            "ny_ratio": 1.26,
        },
        day,
        (at, 150.405, 150.411),
        MODES[0],
        at,
    )


def label(parent, text, size=11, bold=False, bg=WHITE, fg=INK, **kwargs):
    widget = tk.Label(
        parent,
        text=text,
        bg=bg,
        fg=fg,
        anchor="w",
        justify="left",
        font=("Segoe UI", size, "bold" if bold else "normal"),
        **kwargs,
    )
    widget.pack(fill="x")
    return widget


def button(parent, text, fn, primary=False):
    b = tk.Button(
        parent,
        text=text,
        command=fn,
        bg=TEAL if primary else "#dfeae9",
        fg=WHITE if primary else INK,
        activebackground=NAVY,
        activeforeground=WHITE,
        relief="flat",
        font=("Segoe UI", 10, "bold"),
        cursor="hand2",
        padx=14,
        pady=7,
    )
    b.pack(side="left", padx=(0, 8))
    return b


class Desk:
    def __init__(self, root, folder=HOME, run=True, discord_env=None):
        self.root = root
        self.folder = folder
        self.log = Journal(folder)
        self.q = queue.Queue()
        self.stop = threading.Event()
        self.last_status = ""
        self.last_tick = None
        self.mode = MODES[0]
        self.active = None
        self.popups = []
        self.discord_env = discord_env
        root.title(TITLE)
        root.configure(bg=PAPER)
        root.geometry("755x700")
        root.minsize(720, 675)
        root.protocol("WM_DELETE_WINDOW", self.close)
        head = tk.Frame(root, bg=NAVY, padx=23, pady=15)
        head.pack(fill="x")
        label(head, "ASIA–NY    /    MANUAL DEMO ONLY", 10, True, NAVY, "#93dbc9")
        label(head, "USD/JPY signal desk", 22, True, NAVY, WHITE)
        self.clock = label(head, "", 10, False, NAVY, "#d3e6ec")
        controls = tk.Frame(root, bg=PAPER)
        controls.pack(fill="x", padx=22, pady=(16, 10))
        tk.Label(
            controls, text="Notify for", font=("Segoe UI", 11), fg=INK, bg=PAPER
        ).pack(side="left")
        self.select = ttk.Combobox(
            controls, state="readonly", values=MODES, width=23, font=("Segoe UI", 11)
        )
        self.select.current(0)
        self.select.pack(side="left", padx=10)
        self.select.bind("<<ComboboxSelected>>", self.change)
        self.sound = tk.BooleanVar(value=True)
        tk.Checkbutton(
            controls,
            variable=self.sound,
            text="Sound",
            bg=PAPER,
            fg=INK,
            font=("Segoe UI", 10),
        ).pack(side="right")
        panel = tk.Frame(root, bg=WHITE, padx=17, pady=11)
        panel.pack(fill="x", padx=22, pady=(0, 10))
        self.status = label(
            panel, "Starting monitor…", 13, True, WHITE, TEAL, wraplength=615
        )
        self.schedule = label(panel, "", 11)
        self.quote = label(
            panel, "Waiting for the live window", 10, False, WHITE, MUTED
        )
        self.zones = label(panel, "Entry levels freeze at 22:00 UTC", 12, True)
        self.filter = label(
            panel,
            "Original  ·  Wide NY range     /     Optimized  ·  High volatility",
            10,
            False,
            WHITE,
            MUTED,
        )
        box = tk.Frame(root, bg=WHITE, padx=17, pady=12)
        box.pack(fill="both", expand=True, padx=22, pady=(0, 10))
        label(box, "LAST RECORDED EVENT", 9, True, WHITE, MUTED)
        self.heading = label(box, "No signals recorded", 14, True)
        self.body = label(
            box,
            "This monitor sends an alert on the first qualifying quote.\nYou place and manage demo trades manually.",
            10,
            False,
            WHITE,
            INK,
            wraplength=610,
        )
        last = self.log.latest()
        if last:
            self.record(last)
        state = (
            "Windows only"
            if discord_env is None
            else (
                "Discord enabled · Windows enabled"
                if load_hook(discord_env)
                else "Discord configuration unavailable · Windows enabled"
            )
        )
        self.delivery = label(root, "     " + state, 10, True, PAPER, TEAL, pady=6)
        foot = tk.Frame(root, bg=PAPER)
        foot.pack(fill="x", padx=22, pady=(0, 7))
        button(foot, "Test popup", lambda: self.popup(sample(), True), True)
        if discord_env:
            button(foot, "Test Discord", self.test_discord)
        button(foot, "Check feed", self.check)
        button(foot, "Export CSV", self.export)
        button(foot, "Exit monitor", self.close)
        self.info = label(
            root,
            "     Keep this app open and the computer awake. Minimize to keep monitoring.",
            10,
            False,
            PAPER,
            MUTED,
            pady=7,
        )
        self.tick()
        if run:
            threading.Thread(target=self.run, daemon=True).start()

    def test_discord(self):
        if messagebox.askyesno(
            "Test Discord",
            "Send a clearly marked test message to your configured Discord channel?",
        ):
            self.push(
                "TEST ONLY · USD/JPY demo notifications are connected. No trade was triggered."
            )

    def push(self, content):
        def work():
            url = load_hook(self.discord_env)
            msg = (
                delivery(url, content)
                if url
                else "Discord unavailable · check the webhook setting"
            )
            self.q.put(("delivery", msg))

        threading.Thread(target=work, daemon=True).start()

    def change(self, event):
        self.mode = self.select.get()

    def run(self):
        try:
            monitor(self.folder, lambda: self.mode, self.send, self.stop)
        except Exception as e:  # noqa: BLE001 - make worker failure visible
            self.send(
                "status", "Stopped · " + type(e).__name__ + " · reopen the monitor"
            )

    def send(self, kind, data):
        if kind == "status":
            if data == self.last_status:
                return
            self.last_status = data
        self.q.put((kind, data))
        if kind == "alert" and self.discord_env:
            title, body = pretty(data)
            names = " + ".join(r["setup"] for r in data if "setup" in r)
            self.push(
                f"**DEMO · {title}** {names}\nSession {data[0]['session']} UTC\n{body}"
            )

    def check(self):
        self.info.config(text="     Checking the public USD/JPY stream…")

        def probe():
            try:
                with stream() as socket:
                    q = json.loads(socket.recv(timeout=8))
                    if q.get("symbol") != "USD_JPY":
                        raise ValueError()
                    msg = (
                        "Feed reached · "
                        + str(q.get("status", "Unknown"))
                        + " · "
                        + pd.Timestamp(q["timestamp"]).strftime("%H:%M:%S UTC")
                    )
            except Exception as e:  # noqa: BLE001 - report a failed connectivity check in the UI
                msg = "Feed unavailable · " + type(e).__name__
            self.send("info", msg)

        threading.Thread(target=probe, daemon=True).start()

    def record(self, rows):
        title, body = pretty(rows)
        self.heading.config(text=rows[0]["session"] + "   ·   " + title)
        self.body.config(text=body)

    def popup(self, rows, test=False):
        title, body = pretty(rows)
        top = tk.Toplevel(self.root)
        self.popups.append(top)
        top.title("Test only" if test else "Demo alert · USD/JPY")
        top.attributes("-topmost", True)
        top.configure(bg=NAVY, padx=22, pady=20)
        label(
            top,
            "TEST ONLY    /    SIMULATED QUOTE"
            if test
            else "DEMO ONLY    /    " + rows[0]["session"],
            11,
            True,
            NAVY,
            GOLD,
        )
        label(top, title, 20, True, NAVY, WHITE, pady=10)
        label(top, body, 12, False, NAVY, WHITE, wraplength=560)
        area = tk.Frame(top, bg=NAVY)
        area.pack(fill="x", pady=(15, 0))

        def dismiss():
            self.popups.remove(top)
            top.destroy()

        top.protocol("WM_DELETE_WINDOW", dismiss)
        button(area, "Dismiss", dismiss)
        top.lift()
        if self.sound.get():
            if sys.platform == "win32":
                import winsound

                winsound.PlaySound(
                    "SystemExclamation", winsound.SND_ASYNC | winsound.SND_ALIAS
                )
            else:
                self.root.bell()

    def export(self):
        file = filedialog.asksaveasfilename(
            defaultextension=".csv", initialfile="USDJPY-demo-events.csv"
        )
        if file:
            try:
                self.log.export(file)
            except OSError as e:
                messagebox.showerror("Export unavailable", str(e))
            else:
                self.info.config(text="     Exported " + Path(file).name)

    def tick(self):
        now = utc()
        self.clock.config(
            text=f"{now:%a %d %b %Y    %H:%M:%S} UTC     ·     Public GMO quotes     ·     Orders disabled"
        )
        day = session(now)
        self.schedule.config(
            text=f"{day:%a %d %b}   ·   Entries from 22:00 UTC     ·     Close by {day + 31 * HOUR:%a %H:%M} UTC"
        )
        while not self.q.empty():
            k, x = self.q.get_nowait()
            if k == "status":
                self.status.config(
                    text=x,
                    fg="#993729" if x.startswith(("Not armed", "Stopped")) else TEAL,
                )
            if k == "info":
                self.info.config(text="     " + x)
            if k == "delivery":
                self.delivery.config(
                    text="     " + x, fg=TEAL if "accepted" in x else "#993729"
                )
            if k == "reset":
                self.active = None
                self.last_tick = None
                self.zones.config(text="Entry levels freeze at 22:00 UTC")
                self.filter.config(
                    text="Original  ·  Wide NY range     /     Optimized  ·  High volatility"
                )
                self.quote.config(text="Stream scheduled for 21:58 UTC")
            if k == "quote":
                self.last_tick = x
            if k == "plan":
                self.active = x
                self.zones.config(
                    text=f"Buy ≤ {x['buy']:.3f}    /    Sell ≥ {x['sell']:.3f}    ·    ATR {100 * x['atr']:.1f} pips"
                )
                self.filter.config(
                    text=f"NY range {x['ny_ratio']:.2f}×    ·    Volatility {x['atr_ratio']:.2f}×    ·    Each filter requires > 1.20×"
                )
            if k == "alert":
                self.record(x)
                self.popup(x)
        if self.last_tick:
            stamp, bid, ask = self.last_tick
            age = (now - stamp).total_seconds()
            self.quote.config(
                text=f"Bid {bid:.3f}   /   Ask {ask:.3f}      ·      {stamp:%H:%M:%S} UTC"
                + ("   ·   Stale" if age > 8 else "")
            )
        self.root.after(150, self.tick)

    def close(self):
        self.stop.set()
        self.root.destroy()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--discord-env",
        type=Path,
        help="Use DISCORD_WEBHOOK from this file. Only the path is passed at launch.",
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Open a synthetic, local-only test alert",
    )
    args = parser.parse_args()
    if sys.platform == "win32" and not args.self_test:
        import ctypes

        user = ctypes.windll.user32
        user.FindWindowW.restype = ctypes.c_void_p
        handle = user.FindWindowW(None, TITLE)
        if handle:
            user.ShowWindow(ctypes.c_void_p(handle), 9)
            user.SetForegroundWindow(ctypes.c_void_p(handle))
            return
    app = tk.Tk()
    desk = Desk(
        app,
        run=not args.self_test,
        discord_env=None if args.self_test else args.discord_env,
    )
    if args.self_test:
        app.title("Simulation · " + TITLE)
        desk.status.config(text="Test mode · no feed connection")
        desk.popup(sample(), True)
    app.mainloop()


if __name__ == "__main__":
    main()
