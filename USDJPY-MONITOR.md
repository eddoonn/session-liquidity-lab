# USD/JPY demo monitor

[Signal runs](https://github.com/eddoonn/session-liquidity-lab/actions/workflows/usdjpy-alerts.yml) · [Health checks](https://github.com/eddoonn/session-liquidity-lab/actions/workflows/usdjpy-health.yml) · [Latest health report](.github/usdjpy-health.json)

GitHub streams public USD/JPY quotes and sends alerts to the Discord channel configured in the repository secret `DISCORD_WEBHOOK`. Demo trades are manual. The separate order-placement workflow should stay disabled.

## 🟡 EXPERIMENTAL · 5M CONFIRMATION + RETEST

The Original (wide New York range) and Optimized (high volatility) signals still arrive on the first touch. The GitHub workers also watch for one experimental entry per qualifying setup. Its Discord entry and every result start with the yellow experimental label. This tracks a separate demo scenario even if the immediate trade has already closed.

1. After the first touch, wait for a completed five-minute candle on the UTC clock. Its last bid must close above the buy trigger or its last ask below the sell trigger. The candle containing the touch can qualify.
2. A subsequent fresh quote must trade strictly through the initial entry price. The ask must be lower for a buy or the bid higher for a sell. A touch at the same price is insufficient. Only a qualifying retest sends a second entry alert.
3. The window includes the 15 one-minute bars after the touch minute. Optimized entries must arrive before 03:00 UTC and Original entries before 07:00 UTC. A disconnect or a quote gap over 20 seconds cancels a pending retest. A stale crossing is never sent later.

The simulated limit fill uses the first-touch price, with price improvement if the new minute opens through it. Stop and target distances remain the same. Both setups can share one experimental entry, with separate results in R. The encrypted handoff includes any pending retest and open trades. The monitor does not submit a limit order. Manual fills can differ from the simulation.

## Reading an exit

After Discord confirms a **DEMO ENTRY**, the monitor follows each qualifying setup independently. A shared entry can produce two different exit messages. A missed touch, the Windows sample and connectivity tests create no live tracking record.

- **TP** uses the target shown in the entry alert. **SL** uses the first observed executable price at or through the stop, so the loss can exceed 1R.
- **SESSION CLOSE** uses the last fresh quote before 07:00 UTC for each setup still open. The Optimized setup's 03:00 limit applies only to entries.
- **1R** is the distance from the indicated entry to the stop shown in Discord. For a buy, divide exit bid minus entry ask by that distance. For a sell, divide entry bid minus exit ask by that distance. Prices include the quoted spread. No extra broker fees, financing or manual execution delay are applied.

These are simulated results from the [GMO quote feed](https://api.coin.z.com/fxdocs/en/). The monitor cannot see or close a broker position. Check your own fills and manage your demo position separately.

During interruptions the tracker checks one-minute bid or ask history and labels reconstructed outcomes as estimates. If a candle leaves the first hit ambiguous or there is no reliable close, the result is unconfirmed. If a worker fails, inspect open positions manually.

The first worker passes any remaining positions to the second through an encrypted GitHub Actions artifact with one-day retention. Both workers use the repository secret `SIGNAL_STATE_KEY`. Keep the key unchanged during the session. The health report contains no trade details. The Windows app remains a separate entry monitor.

## When to expect a warning

The early worker can start from 21:10 UTC Monday–Thursday for the 22:00 opening. The late worker can start from 01:27 UTC Tuesday–Friday and takes over at 02:45 UTC. Both can finish early when no trades or eligible setups remain.

GitHub has delivered scheduled runs more than six hours late. A small clock job is scheduled every 30 minutes at :17 and :47, from 13:17 through 02:47 UTC. The first arrival can queue both shifts in advance. Each uses GitHub environment wait timers in combinations of 30, 60, 120, 240 and 480 minutes, with the repository environments named `usdjpy-demo-wait-<minutes>`. These environments contain no secrets. The timer jobs have no repository permissions. Both shifts belong to the same session and can start independently even if there are no further cron arrivals overnight.

The scheduler rounds each delay up to the next half hour. If a worker is still missing from 21:43 or 02:05 UTC, subsequent arrivals attempt direct recovery. The start time and session date are rechecked after the timers and before the feed starts. A booking, a timer or a successful clock job alone does not establish coverage. Check the worker's **Watch quotes or verify connectivity** step.

Each worker holds a separate GitHub concurrency lock and checks again before posting a two-day startup record containing only its shift, session date and time. The watchdog checks this record and the quote step. The encrypted position handoff remains separate. An interrupted worker that already claimed its shift does not automatically restart, to avoid duplicate alerts. Review that run and any open demo positions manually.

| Event | Discord behavior |
| --- | --- |
| Scheduled signal run fails, times out or is cancelled | A separate workflow sends a warning with a link to the run when GitHub reports its completion. |
| Signal schedule disabled, shift missing, delayed or stuck in setup | The 21:54 and 02:14 UTC checks warn if a worker is missing or started after its coverage deadline. A delayed check can also report a gap after the session. Warnings can confirm no entry was due only after a successful early worker explicitly verified that both filters excluded the session. |
| No usable quotes for five minutes while monitoring | The worker warns once per interruption and checks for recovery every 15 seconds. Unconfirmed closures and maintenance still count as interruptions. |
| Verified Christmas or New Year closure before the reference hour | The worker logs the reason and finishes without sending a feed warning or creating an entry. The late worker requires an authenticated empty handoff first. |
| Market data returns | The worker reports recovery when it sees fresh quotes again while monitoring. A missed entry is never sent as a fresh one. |
| Scheduled health check or report fails | The health workflow attempts to send its own warning. |
| No qualifying setup or no price touch | No entry alert is expected. |

Check the linked run when a warning arrives. Delivery depends on GitHub Actions and Discord. A GitHub outage, a disabled health workflow or a broken webhook can prevent the warning itself. GitHub can [delay or drop scheduled jobs](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule).

For sessions beginning on 24 or 31 December UTC, the monitor checks for the pattern in [GMO’s year-end schedule](https://coin.z.com/jp/news/2026/12/16905/). After 22:01 UTC, both the service and the USD/JPY ticker must report a fresh `CLOSE`. Both bid and ask histories must end at 20:58 or 20:59 UTC with no later candles. That leaves no 21:59 close for computing the entry levels. Once the monitor has valid levels, later feed interruptions still trigger warnings. The monitor never infers a closure from the date alone.

## Repository activity

GitHub [disables schedules in inactive public repositories after 60 days](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/disable-and-enable-workflows). Each Sunday the report job checks whether 28 days have passed since its last snapshot. When due, it commits the latest 28 days of run counts by outcome to `.github/usdjpy-health.json` on `main`. Counts reflect actual GitHub runs, so unstarted schedules are checked separately. The report contains no prices, positions, account data or webhook information. Only the report job needs repository write access.

The Monday signal worker checks the snapshot separately. A missing, unreadable or 42-day-old report triggers a warning. Inspect the report job and run **report** to retry a due update. The system never automatically re-enables a disabled workflow.

## Controls

- Run **audit** under **USDJPY monitor health** to read workflow status and run counts without posting to Discord. Counts include idle clock runs.
- Run **recover** under **USDJPY demo signals** from 13:00 UTC to queue the current session or recover an unclaimed worker. The same time checks, first-touch suppression and encrypted handoff apply. This can send real demo alerts for new signals. It cannot recover past entries or bypass a missing position record.
- Run **check** under **USDJPY demo signals** to check the market feed, Discord destination, encrypted transfer, experimental retest and simulated exits without posting. **test-discord** sends a real test message.
- To pause alerts intentionally, disable **USDJPY monitor health** first, then **USDJPY demo signals** and cancel ongoing runs. To resume enable both and run **audit**. The Windows popup app is independent.
