# eBay auction tracker

Paste an eBay auction link; get Telegram reminders 60 and 15 minutes before it ends, repeated every 3 minutes
until someone taps **✅ Got it**. Fully hosted: no PC needs to stay on.

**Web app** (`public/`, served by Vercel at the project URL, one password): Watchlist, Calendar, Tasks, Alerts,
Settings. Every click updates the screen at once and saves in the background (`api/app.py` → `webapi.py`); it
refreshes every 20 s to show others' changes. On a phone, *Add to Home Screen* makes it an app icon.

**Tasks (Trello-style):** the **Tasks** page has one board per project/goal with two columns, **To do** and
**Done**. Drag cards between them (on a phone, press and hold first); drag the project chips in the top bar to reorder
projects. Click a card to edit title, notes, PICs (several people allowed), urgency (Low/Medium/High), due date, or move
it to another project. **All projects** shows progress, deadlines and every open task by date, most urgent first; filter
by PIC. PICs come from **People** (button on the Tasks page). Code: `tasks.py` (data), `public/app.js` (UI, SortableJS for dragging).

**Notes:** a group-chat style feed for notes and announcements. Pick who you're posting as; tick 📌 to pin an
announcement to the top (or pin/unpin any message later). Refreshes every 20 s without touching what you're typing.

**Trello reminders** (`trello.py`, run by every cron tick): Telegram messages for Trello cards with a due date,
by default 1 day and 1 hour before plus a "due now" message; card members can be @mentioned. Skips completed cards
and cards in a list whose name contains "done". Needs `TRELLO_KEY` + `TRELLO_TOKEN`; boards, times and mentions are
set in the web app's **Settings**, which also shows the last check's status.

**Daily digests:** at 8am MYT the bot posts Trello cards due in the next 3 days; at 8pm MYT, the auctions ending in the
next 16 hours. Neither sends anything when there is nothing to list.

**Max bid:** put an amount after an auction link, e.g. `https://ebay.us/m/abc, max 150 MYR` (also `150 myr`, `RM150`,
`max: 150MYR`, `£80`, `S$200`; a bare `$` asks which dollar; no currency = the listing's), or fill it in on the preview card. A max in another
currency is converted once to the listing's currency at the ECB daily rate (frankfurter.dev). You get one Telegram
message when the bid passes it, and the watch is removed once the bid is 20% over it. Re-paste a watched link with a
new amount to change it.

**Prices are in the seller's own currency**, whichever eBay site the link is from: an ebay.co.uk link to a US
seller's item is tracked as `9.99 USD`, not eBay's converted `7.82 GBP` (which drifts with exchange rates even when
nobody bids). The max bid is stored in that currency too. When a watch's currency changes on a refresh (e.g. watches
added before this), its max bid is carried over first (re-derived from what was typed, or converted at the ECB rate),
so no over-max alert fires by mistake; a display currency equal to the new one is cleared.

**Notification currency:** put just a currency code after a link, e.g. `https://ebay.us/m/abc USD` (also `, usd`,
`RM`; a bare `$` asks which dollar). That watch's Telegram messages (reminders, over-max and removal notices, price
drops, `/list`, the 8pm digest) then show prices in that currency at the current ECB rate, with eBay's price in
brackets, e.g. `225.00 MYR (50.00 USD)`. It adds the watch if it isn't watched yet; re-paste with another code to
change it, or with the listing's own currency to go back. Stored per watch in `watches.show_cur`.

| Piece | Where it runs | What it does |
|---|---|---|
| `public/` + `api/app.py` | Vercel | The web app: watchlist, calendar, tasks, reminder status, settings. Never sends Telegram messages. |
| `api/telegram.py` | Vercel (webhook) | Telegram calls it instantly on every message / button tap: links, `/list`, `/ack`, ✅. |
| `api/tick.py` | Vercel, called every minute by cron-job.org | Sends due reminders and repeats, expires ended auctions, sends test messages. |
| `db.py` | Supabase Postgres | Shared state. Falls back to a local SQLite file when `DATABASE_URL` is unset (tests). |
| `bot.py` / `ebay.py` | (shared code) | Reminder state machine + Telegram calls / eBay Browse API lookups. |

Reminders can arrive up to ~1 minute off schedule (cron-job.org's smallest interval); they fire up to 30 s early
rather than late. States: `pending → sent → (resent…) → acked`, or `pending/sent → expired`
(auction ended, removed, or 404). A reminder whose time had already passed when the watch was added is `expired`.

## Secrets

All live in `.env` locally (never committed) and are copied into Vercel → Settings → Environment Variables:

| Name | What |
|---|---|
| `DATABASE_URL` | Supabase → **Connect** → **Transaction pooler** URI (port 6543), password filled in |
| `EBAY_APP_ID`, `EBAY_CERT_ID` | eBay developer keys |
| `TELEGRAM_BOT_TOKEN` | From @BotFather |
| `TELEGRAM_WEBHOOK_SECRET` | Random; Telegram sends it with every webhook call |
| `CRON_SECRET` | Random; cron-job.org sends it as `Authorization: Bearer …` |
| `APP_PASSWORD` | Web app password (unset = nobody can log in). Changing it logs everyone out. |
| `TRELLO_KEY`, `TRELLO_TOKEN` | Optional, for Trello reminders: trello.com/power-ups/admin → a Power-Up → API key, then *Token* (read access is enough) |

## Deploy (one time)

1. **Supabase**: new project (pick the Singapore region). Copy the Transaction pooler URI into `DATABASE_URL` in `.env`.
2. **Vercel**: *Add New → Project →* import this GitHub repo, framework preset **Other**, add the Vercel secrets
   above under *Environment Variables*, deploy. Note the URL, e.g. `https://shapeswatches.vercel.app`.
3. **Create tables + connect Telegram** (locally, with `.env` filled in):
   ```powershell
   pip install -r requirements.txt
   python setup_webhook.py https://<your-project>.vercel.app
   ```
4. **cron-job.org**: new cron job, URL `https://<your-project>.vercel.app/api/tick`, every 1 minute,
   *Advanced → Headers*: `Authorization` = `Bearer <CRON_SECRET>`. Turn on failure notifications.
5. **Telegram group**: in @BotFather `/setprivacy` → your bot → **Disable** (so it sees pasted links), add the bot to
   the group, send `/start` there, and paste the chat ID it replies with into the web app's **Settings**.
   Press **Send test message**.

Pushing to `main` redeploys Vercel automatically.

## Local use

```powershell
python local_server.py   # web app on http://localhost:8622, using .env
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
