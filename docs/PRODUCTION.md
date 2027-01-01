# Moving the Layer to production

Caliber moves first, alone. Other apps stay on staging until production has been steady for two weeks.
Each step marked **owner** needs the owner's yes or their own hands. Nothing here has been done yet.

## What production needs

| Part | Setting | Why |
|---|---|---|
| Web service | A paid plan, as staging has. Not the free plan | A free service sleeps when idle, so the first call waits or fails |
| Health check path | `/healthz` | A new version takes over only once it answers, and a stuck one is restarted |
| Auto deploy | Off | Staging first, then production by hand |
| History store | Its own Key Value store: saves to disk, `noeviction`, same region | Weekly limits, learning and the call record must survive a restart. Never shared with staging |

Allow about 0.7 KB a call for the call record. 256 MB holds 400 days at several hundred calls a day, with room for the rest.

## Settings

| Name | Production |
|---|---|
| `AJ_ENVIRONMENT` | `production` |
| `AJ_LLM_GATEWAY_ENABLED` | `true` |
| `AJ_LLM_GATEWAY_KEYS` | `calibre:<new key>` only. A new key, not staging's |
| `AJ_LLM_ADMIN_KEY` | A new key, not staging's |
| `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `OPENROUTER_API_KEY` | Production's own keys, each with a spending limit at the company |
| `AJ_LLM_PERSONAL_DATA_PROVIDERS`, `AJ_LLM_CODE_PROVIDERS` | The same as staging |
| `AJ_LLM_APP_WEEKLY_LIMITS` | `{"calibre": <owner's amount>}` |
| `AJ_LLM_BRAIN_USD_PER_DAY` | `0.50`. Staging goes on doing most of the testing |
| `AJ_LLM_ALERT_URL` | The owner's Slack address |
| `AJ_LLM_WATCH_URLS` | Staging's address. On staging: production's |
| `AJ_LLM_CALL_LOG_DAYS` | `400`, so there is a year of calls to audit |
| `AJ_LLM_STATE_REDIS_URL` | The store staging's history is in now |
| `AJ_LLM_STATE_REDIS_MOVE_TO` | Production's own store |
| `AJ_LLM_STATE_FROM_ENVIRONMENT` | Staging's own `AJ_ENVIRONMENT`, `staging`. Production starts from what it has learned about models. Spend, limits, benched companies, the call record and sent alerts stay behind |

Leave out everything that starts with `AJ_LLM_LAYER_`: it belongs to the staging certification.

## Steps

1. **Owner:** approve the paid plan and the store.
2. **Owner:** put in the settings above. Secrets go straight into the host's page, never into a chat or a file.
3. Deploy the version staging is running. The log must say `history_moved keys=N`. `history_not_moved` means the name or staging's store is wrong, and `history_move_unknown` that production's own store can't be reached: in both cases nothing was copied, so correct it and deploy again. Then set `AJ_LLM_STATE_REDIS_URL` to production's own store too, and remove the two copying settings, so production no longer holds staging's address.
4. Check `/readyz`: it must say `ready`, with every part `ok`. The first alert, "alerts are on", must reach Slack.
5. Set `AJ_LLM_WATCH_URLS` on staging to production's address.
6. Send test calls with Caliber's new key: one ordinary, one streamed, one with the weekly limit at 0 to see it refuse. Put the limit back.
7. Check that Caliber has its backup: its `/health` must say `llm_backup: true`.
8. **Owner:** give the word. Change `CALIBER_LLM_LAYER_URL` and `CALIBER_LLM_LAYER_KEY` on production Caliber.
9. Watch the first day: errors, speed and spend on the dashboard, next to staging's last week.

**Going back** takes a minute: put the two Caliber settings back to staging's. Staging keeps Caliber's old key until production has been steady for two weeks.

## Data

- Questions and answers are never kept: not in the log, the history or the alerts. The exceptions are short, in memory only, and gone at a restart: conversations on `/v1/responses` (30 minutes), and the latest code review until the brain's next round.
- Each call leaves a row: app, purpose, kind of data, company, model, tokens, cost, time and result.
- Personal data goes only to the companies in `AJ_LLM_PERSONAL_DATA_PROVIDERS`, and code only to those in `AJ_LLM_CODE_PROVIDERS`. Caliber also takes names and numbers that identify people out before it calls.
- The companies have rules of their own. Some keep what is sent for up to 30 days to check for abuse: see `keeps_data` in `providers.json`.
- `GET /v1/admin/usage/owner` shows every use of the owner's key, and every refused try.

## Then the other apps

One at a time, each with its own key and weekly limit, and each with a backup of its own if it must not stop.
