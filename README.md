# eBay auction tracker

Two processes share one SQLite file (`tracker.db`, WAL mode):

| File | Role |
|---|---|
| `app.py` | Streamlit UI: preview and add auctions, watchlist, reminder status, settings. Never sends Telegram messages. |
| `bot.py` | Telegram bot: the **only** process that schedules and sends reminders. Also accepts pasted links, `/list`, `/ack`. |
| `db.py` | Shared SQLite layer (watches, alerts, settings, outbox). |
| `ebay.py` | eBay Browse API: OAuth token, `get_item_by_legacy_id`, link and short-link parsing, marketplace mapping. |

## Setup

```powershell
pip install -r requirements.txt
copy .env.example .env   # then fill in the eBay and Telegram credentials
```

## Run

```powershell
python bot.py
```

```powershell
streamlit run app.py
```

**`bot.py` must stay running on an always-on machine.** If it's not running, no reminders go out.
The Streamlit app can be opened and closed whenever you like. Both processes rebuild everything
from the DB, so you can restart either one at any time.

First run: send `/start` to the bot in Telegram. It replies with the chat ID. Put that in
**Alerts → Settings → Telegram chat ID**, then press **Send test message**. Once a chat ID is set,
the bot only accepts commands from that chat.

## How reminders work

- Each watch gets one reminder per offset (default 60 and 15 minutes before the end). If you add
  a watch after an offset's time has already passed, that reminder is marked `expired` instead
  of firing late.
- When a reminder fires, the bot re-fetches the listing and sends the title, current bid, end time
  (MYT) and link, with a **✅ Got it** button.
- If it isn't acknowledged, the bot resends it every *N* minutes (default 3) until it's acked or the
  auction ends. When the auction ends, outstanding reminders become `expired`.
- To acknowledge: tap the button (acks that reminder), or send `/ack` (acks every outstanding
  reminder). The message is edited to show "Acknowledged by &lt;name&gt;".
- If the listing returns 404, the bot sends one warning and stops watching it.
- The bot re-reads the DB every 30 s, so watches and settings changed in Streamlit are picked up.

States: `pending → sent → (sent again…) → acked`, or `pending/sent → expired`.

## Tests

```powershell
python -m unittest -v test_tracker
```

Covers link parsing, alert-time calculation, and the repeat/ack/expire state machine with a fake
clock. No network, temp DB.
