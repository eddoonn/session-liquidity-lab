# USD/JPY demo monitor

[Signal runs](https://github.com/eddoonn/session-liquidity-lab/actions/workflows/usdjpy-alerts.yml) · [Health checks](https://github.com/eddoonn/session-liquidity-lab/actions/workflows/usdjpy-health.yml) · [Latest health report](.github/usdjpy-health.json)

GitHub streams public USD/JPY quotes and sends alerts to the Discord channel configured in the repository secret `DISCORD_WEBHOOK`. Demo trades are manual. The separate order-placement workflow should stay disabled.

## When to expect a warning

The early worker starts at 21:37 UTC Monday–Thursday. The late worker starts at 01:43 UTC Tuesday–Friday and takes over at 02:45 UTC. Either may finish early after a trigger or when no eligible setup remains.

| Event | Discord behavior |
| --- | --- |
| Scheduled signal run fails, times out or is cancelled | A separate workflow sends a warning with a link to the run when GitHub reports its completion. |
| Signal schedule disabled, run missing, still queued or stuck in setup | A startup check at 21:54 or 02:14 UTC warns if it cannot confirm the expected shift. A late start can still recover. |
| No usable quotes for five minutes while monitoring | The worker warns once per interruption and checks for recovery every 15 seconds. Holidays and market closures can also cause this warning. |
| Market data returns | The worker reports recovery when it sees fresh quotes again while monitoring. A missed entry is never sent as a fresh one. |
| Scheduled health check or report fails | The health workflow attempts to send its own warning. |
| No qualifying setup or no price touch | No entry alert is expected. |

Check the linked run when a warning arrives. Delivery depends on GitHub Actions and Discord. A GitHub outage, a disabled health workflow or a broken webhook can prevent the warning itself. GitHub can [delay or drop scheduled jobs](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule).

## Repository activity

GitHub [disables schedules in inactive public repositories after 60 days](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/disable-and-enable-workflows). Each Sunday the report job checks whether 28 days have passed since its last snapshot. When due, it commits the latest 28 days of run counts by outcome to `.github/usdjpy-health.json` on `main`. Counts reflect actual GitHub runs, so unstarted schedules are checked separately. The report contains no prices, positions, account data or webhook information. Only the report job needs repository write access.

The Monday signal worker checks the snapshot separately. A missing, unreadable or 42-day-old report triggers a warning. Inspect the report job and run **report** to retry a due update. The system never automatically re-enables a disabled workflow.

## Controls

- Run **audit** under **USDJPY monitor health** to read workflow status and run counts without posting to Discord.
- Run **check** under **USDJPY demo signals** to check the market feed and Discord destination without posting. **test-discord** sends a real test message.
- To pause alerts intentionally, disable **USDJPY monitor health** first, then **USDJPY demo signals** and cancel ongoing runs. To resume enable both and run **audit**. The Windows popup app is independent.
