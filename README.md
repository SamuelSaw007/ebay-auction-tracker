# eBay auction tracker

Paste an eBay auction link; get Telegram reminders 60 and 15 minutes before it ends, repeated every 3 minutes
until someone taps **✅ Got it**. Fully hosted: no PC needs to stay on.

**Tasks (Trello-style):** the app's **Tasks → Board** page has one board per project/goal, each with its own lists
(To do · Doing · Done to start; rename, add, reorder by dragging a list header, tick which lists count as done).
Drag cards between lists (on a phone, press and hold first), click a card to edit title, notes, PIC, due date or move it.
**All projects** shows progress, deadlines and every open task by urgency; filter anything by PIC. PICs come from
**Tasks → People**. Code: `tasks.py` (data), `ui/board.py` (drag-and-drop component), `ui/tasks_page.py`.

**Daily digest:** every day at 8pm MYT the bot posts the auctions ending in the next 16 hours.

**Max bid:** put an amount after an auction link, e.g. `https://ebay.us/m/abc, max 150 MYR` (also `150 myr`, `RM150`,
`max: 150MYR`, `£80`, `S$200`; a bare `$` asks which dollar; no currency = the listing's), or fill it in on the preview card. A max in another
currency is converted once to the listing's currency at the ECB daily rate (frankfurter.dev). You get one Telegram
message when the bid passes it, and the watch is removed once the bid is 20% over it. Re-paste a watched link with a
new amount to change it.

| Piece | Where it runs | What it does |
|---|---|---|
| `ui/app.py` | Streamlit Community Cloud | Preview/add auctions, watchlist, reminder status, settings. Never sends Telegram messages. |
| `api/telegram.py` | Vercel (webhook) | Telegram calls it instantly on every message / button tap: links, `/list`, `/ack`, ✅. |
| `api/tick.py` | Vercel, called every minute by cron-job.org | Sends due reminders and repeats, expires ended auctions, sends test messages. |
| `db.py` | Supabase Postgres | Shared state. Falls back to a local SQLite file when `DATABASE_URL` is unset (tests). |
| `bot.py` / `ebay.py` | (shared code) | Reminder state machine + Telegram calls / eBay Browse API lookups. |

Reminders can arrive up to ~1 minute off schedule (cron-job.org's smallest interval); they fire up to 30 s early
rather than late. States: `pending → sent → (resent…) → acked`, or `pending/sent → expired`
(auction ended, removed, or 404). A reminder whose time had already passed when the watch was added is `expired`.

## Secrets

All live in `.env` locally (never committed) and are copied into each service's settings:

| Name | Vercel | Streamlit | What |
|---|---|---|---|
| `DATABASE_URL` | ✓ | ✓ | Supabase → **Connect** → **Transaction pooler** URI (port 6543), password filled in |
| `EBAY_APP_ID`, `EBAY_CERT_ID` | ✓ | ✓ | eBay developer keys |
| `TELEGRAM_BOT_TOKEN` | ✓ | | From @BotFather |
| `TELEGRAM_WEBHOOK_SECRET` | ✓ | | Random; Telegram sends it with every webhook call |
| `CRON_SECRET` | ✓ | | Random; cron-job.org sends it as `Authorization: Bearer …` |
| `APP_PASSWORD` | | ✓ | Password for the Streamlit page (unset = no password) |

## Deploy (one time)

1. **Supabase**: new project (pick the Singapore region). Copy the Transaction pooler URI into `DATABASE_URL` in `.env`.
2. **Vercel**: *Add New → Project →* import this GitHub repo, framework preset **Other**, add the Vercel secrets
   above under *Environment Variables*, deploy. Note the URL, e.g. `https://ebay-auction-tracker.vercel.app`.
3. **Create tables + connect Telegram** (locally, with `.env` filled in):
   ```powershell
   pip install -r ui/requirements.txt
   python setup_webhook.py https://<your-project>.vercel.app
   ```
4. **cron-job.org**: new cron job, URL `https://<your-project>.vercel.app/api/tick`, every 1 minute,
   *Advanced → Headers*: `Authorization` = `Bearer <CRON_SECRET>`. Turn on failure notifications.
5. **Streamlit Community Cloud**: *Create app →* this repo, branch `main`, main file `ui/app.py`.
   *Advanced settings → Secrets* (TOML):
   ```toml
   DATABASE_URL = "postgresql://..."
   EBAY_APP_ID = "..."
   EBAY_CERT_ID = "..."
   APP_PASSWORD = "..."
   ```
6. **Telegram group**: in @BotFather `/setprivacy` → your bot → **Disable** (so it sees pasted links), add the bot to
   the group, send `/start` there, and paste the chat ID it replies with into the Streamlit **Alerts → Settings**.
   Press **Send test message**.

Pushing to `main` redeploys Vercel and Streamlit automatically.

## Local use

```powershell
streamlit run ui/app.py
```

```powershell
python bot.py
```

(`bot.py` runs a single tick, i.e. what cron-job.org triggers each minute.)

## Tests

```powershell
python -m unittest -v test_tracker
```

Link parsing, alert-time calculation, the repeat/ack/expire state machine with a fake clock, the overlapping-tick
lock and request-secret checks. Uses a temp SQLite DB, never Supabase or the network.
