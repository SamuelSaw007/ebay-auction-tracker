"""Telegram bot logic: the only code that schedules and sends. Stateless; everything lives in the DB.
Runs serverless on Vercel: api/telegram.py (webhook) calls handle(), api/tick.py (cron-job.org, every minute)
calls run_tick(). `python bot.py` runs one tick locally for debugging."""
import hmac, html, logging, os, re, time
from datetime import datetime
import requests
import db, ebay, trello

log = logging.getLogger('bot')
TOKEN = os.environ.get('TELEGRAM_BOT_TOKEN', '')
SLACK = 30  # shortcut: cron ticks once a minute, so fire up to 30 s early rather than up to a minute late
OVER = 1.2  # an auction is removed once its price is 20% over the max bid


def authorized(given, env_name):
    """Constant-time check of a request secret against an env var; refuses when the env var is unset."""
    want = os.environ.get(env_name, '')
    return bool(want) and hmac.compare_digest((given or '').encode(), want.encode())


def tg(method, **params):
    r = requests.post(f'https://api.telegram.org/bot{TOKEN}/{method}', json=params, timeout=40)
    d = r.json()
    if not d.get('ok'):
        raise RuntimeError(f"{method}: {d.get('description')}")
    return d['result']


def chat_id():
    return db.setting('chat_id') or os.environ.get('TELEGRAM_CHAT_ID', '')


def send(text, alert_id=None, chat=None, buttons=None):
    """Send to the configured chat; alerts get the ✅ Got it button, or pass rows of [(label, callback_data)].
    Returns the message id."""
    chat = chat or chat_id()
    if not chat:
        raise RuntimeError('No Telegram chat ID configured (set it in the web app Settings page)')
    p = dict(chat_id=chat, text=text, parse_mode='HTML', disable_web_page_preview=True)
    if alert_id:
        buttons = [[('✅ Got it', f'ack:{alert_id}')]]
    if buttons:
        p['reply_markup'] = {'inline_keyboard': [[{'text': t, 'callback_data': d} for t, d in row] for row in buttons]}
    return tg('sendMessage', **p)['message_id']


def alert_text(w, offset_min, now=None, acked_by=None, needs_ack=False):
    head = ('🚨 <b>1 minute left!</b>' if offset_min <= 1 else
            f"⏰ <b>{offset_min}m reminder</b>" + (' · tap ✅ to stop the repeats' if needs_ack else ''))
    t = (f"{head}\n{html.escape(w['title'])}\n"
         f"Current bid: <b>{shown_price(w)}</b> ({w['bids']} bids)\n"
         + (f"Your max: <b>{max_label(w)}</b>{' ⚠️ exceeded' if over_max(w) else ''}\n"
            if w.get('max_bid') else '') +
         f"Ends: {db.fmt_kl(w['end_ts'])} ({db.left(w['end_ts'], now)} left)\n{html.escape(w['url'])}")
    return t + (f'\n\n✅ Acknowledged by {html.escape(acked_by)}' if acked_by else '')


def money(value, like_price):
    """500 with '809.95 USD' -> '500.00 USD' (a max bid is in the listing's currency)."""
    cur = str(like_price).split()[1:2]
    return f"{value:,.2f}{' ' + cur[0] if cur else ''}"


_rates = {}  # (from, to) -> (fetched_at, rate)


def rate(frm, to):
    """ECB rate, cached for an hour so a /list of many watches makes one lookup per currency pair."""
    hit = _rates.get((frm, to))
    if not hit or time.time() - hit[0] > 3600:
        hit = _rates[(frm, to)] = (time.time(), ebay.convert(1, frm, to))
    return hit[1]


def shown(w, value, price=None):
    """An amount in the listing's currency, as this watch wants it shown: in its chosen currency (show_cur) with the
    listing's in brackets, e.g. '201.83 MYR (45.00 USD)'. Falls back to the listing's currency if conversion fails."""
    price = price or w['price']
    native, frm, to = money(value, price), ebay.currency(price), w.get('show_cur')
    if not to or not frm or to == frm:
        return native
    try:
        return f'{value * rate(frm, to):,.2f} {to} ({native})'
    except ValueError as e:
        log.warning('show %s in %s failed: %s', frm, to, e)
        return native


def shown_price(w, price=None):
    """A price string like '45.00 USD' in the watch's chosen currency; HTML-escaped."""
    price = str(price or w['price'])
    v = ebay.price_value(price)
    return html.escape(price if v is None else shown(w, v, price))


def max_label(w):
    """'36.39 USD' or, when typed in another currency, '36.39 USD (150.00 MYR)'; in show_cur when one is set."""
    if w.get('show_cur'):
        return html.escape(shown(w, w['max_bid']))
    return money(w['max_bid'], w['price']) + (f" ({html.escape(w['max_input'])})" if w.get('max_input') else '')


def over_max(w):
    p = ebay.price_value(w['price'])
    return bool(w.get('max_bid')) and p is not None and p > w['max_bid']


CUR_ALIAS = {'RM': 'MYR', '$': '$','US$': 'USD', 'S$': 'SGD', 'SG$': 'SGD', 'A$': 'AUD', 'AU$': 'AUD', 'C$': 'CAD',
             'CA$': 'CAD', 'HK$': 'HKD', 'NZ$': 'NZD', '£': 'GBP', '€': 'EUR', '¥': 'JPY'}
NOT_CUR = {'MAX', 'BID', 'FOR', 'AND', 'THE', 'PLS', 'TOP', 'LIM'}  # 3-letter words that aren't currency codes
MAX_RE = re.compile(r'(?<![\w.,])(?:(?P<pre>[a-z]{1,3}\$|[a-z]{2,3}|[$£€¥])\s*[:=]?\s*)?'
                    r'(?P<num>\d{1,3}(?:,\d{3})+|\d{1,8})(?P<dec>\.\d{1,2})?(?![\d.,]?\d)'
                    r'(?:\s*(?P<post>[a-z]{2,3})\b)?', re.I)


def cur_code(token):
    t = (token or '').upper()
    return CUR_ALIAS.get(t) or (t if len(t) == 3 and t.isalpha() and t not in NOT_CUR else None)


def parse_show_cur(text):
    """'<link> USD' / '<link>, usd' (a currency code and nothing else) -> 'USD'; '$' if just a bare $; else None."""
    rest = re.sub(r'\S*(?:/|ebay\.)\S*', ' ', text).strip(' \t\n,.;:')
    return cur_code(rest) if rest and ' ' not in rest else None


def parse_max(text):
    """Max bid typed next to a link -> (amount, currency code or None for the listing's own currency), or None.
    Takes '<link> 500', '<link>, max 150 MYR', 'max: 150myr', 'RM150', 'myr 150', 'US$1,250.50', '£80'.
    Links are stripped first; a bare 12-digit item number is too long to be read as an amount."""
    m = MAX_RE.search(re.sub(r'\S*(?:/|ebay\.)\S*', ' ', text))
    if not m:
        return None
    return float(m['num'].replace(',', '') + (m['dec'] or '')), cur_code(m['post']) or cur_code(m['pre'])


def to_listing_currency(amount, cur, price):
    """A max bid typed in `cur` (None = the listing's own) -> (max in the listing's currency, typed label or None).
    shortcut: converted once, at today's rate; set it again to refresh. Raises ValueError (unknown currency etc.)."""
    listing_cur = ebay.currency(price)
    if cur and listing_cur and cur != listing_cur:
        return round(ebay.convert(amount, cur, listing_cur), 2), f'{amount:,.2f} {cur}'
    return amount, None


def refresh(w, it, now):
    """Store a fresh fetch. If the listing's currency changed (e.g. a watch saved in the eBay site's currency before
    prices switched to the seller's own), carry the max bid over to the new currency first so no alert misfires:
    re-derived from what was typed when we have it, else converted at the ECB rate. A display currency equal to the
    new one is cleared (it's the default now). Raises ValueError, storing nothing, if the max can't be converted."""
    old, new = ebay.currency(w['price']), ebay.currency(it['price'])
    if old and new and old != new:
        if w.get('max_bid'):
            typed = re.fullmatch(r'([\d,]+(?:\.\d+)?) ([A-Z]{3})', w.get('max_input') or '')
            amount, cur = (float(typed[1].replace(',', '')), typed[2]) if typed else (w['max_bid'], old)
            mx, label = to_listing_currency(amount, cur, it['price'])
            db.q('UPDATE watches SET max_bid=?, max_input=? WHERE id=?', (mx, label, w['id']))
        if w.get('show_cur') == new:
            db.q('UPDATE watches SET show_cur=NULL WHERE id=?', (w['id'],))
        log.info('watch %s: currency %s -> %s, max %s -> %s', w['id'], old, new, w.get('max_bid'),
                 db.watch(w['id'])['max_bid'])
    db.update_watch(w['id'], it, int(now))


def apply_max(w, now, send=send):
    """After a price refresh: notify once when the bid passes the max; remove at max x OVER.
    Returns the watch, or None if it was removed."""
    p, m = ebay.price_value(w['price']), w.get('max_bid')
    if not m or p is None:
        return w
    link = f"{html.escape(w['title'])}\n{html.escape(w['url'])}"
    if p >= m * OVER:
        db.deactivate(w['id'])  # one message only, even if the send fails
        send(f"🗑 <b>Removed</b>: bid {shown_price(w)} is {p / m - 1:.0%} over your max {max_label(w)}"
             f" (limit +{OVER - 1:.0%})\n{link}")
        return None
    if p > m and not w['max_state']:
        db.q('UPDATE watches SET max_state=1 WHERE id=?', (w['id'],))
        send(f"⚠️ <b>Over your max bid</b>: {shown_price(w)} &gt; {max_label(w)}\n"
             f"It will be removed automatically at {html.escape(shown(w, m * OVER))} (+{OVER - 1:.0%}).\n{link}")
    return w


def fetch_watch(w):
    return ebay.fetch(w['item_id'], w['marketplace'])


def tick(now, send=send, fetch=fetch_watch):
    """One pass of the alert state machine (auctions only):
    offsets in ack_offsets:  pending --(fire_ts)--> sent --(every repeat_min)--> sent ... --(ack)--> acked
    other offsets (60m, 1m): pending --(fire_ts)--> delivered   (sent once, no button)
    pending/sent --(auction ends / removed / 404)--> expired"""
    for w in db.q('SELECT id FROM watches WHERE active=1 AND auction=1 AND end_ts<=?', (now,)):
        db.deactivate(w['id'])
    repeat = int(db.setting('repeat_min')) * 60
    ack_offs = set(db.parse_offsets(db.setting('ack_offsets'), allow_empty=True))
    due = db.q("SELECT a.id, a.watch_id, a.offset_min, a.status FROM alerts a JOIN watches w ON w.id=a.watch_id"
               " WHERE w.active=1 AND ((a.status='pending' AND a.fire_ts<=?) OR (a.status='sent' AND a.last_sent_ts<=?))"
               " ORDER BY a.fire_ts", (now + SLACK, now - repeat + SLACK))
    # After missed ticks several reminders can be due at once: send only the latest, mark older ones missed.
    latest = {}
    for a in due:
        if a['status'] == 'pending':
            latest[a['watch_id']] = min(latest.get(a['watch_id'], a['offset_min']), a['offset_min'])
    for a in [a for a in due if a['status'] == 'pending' and a['offset_min'] > latest[a['watch_id']]]:
        db.q("UPDATE alerts SET status='expired' WHERE id=? AND status='pending'", (a['id'],))
        due.remove(a)
    fresh = {}
    for a in due:
        wid = a['watch_id']
        if wid not in fresh:
            w = db.watch(wid)
            try:
                it = fetch(w)
                refresh(w, it, now)
                w = db.watch(wid)
                if w['end_ts'] > now:
                    try:
                        w = apply_max(w, now, send)
                    except Exception as e:
                        log.warning('max-bid notice %s failed: %s', w['item_id'], e)
                    if w is None:  # removed: 20% over the max, so no reminder
                        fresh[wid] = None
                        continue
            except ebay.NotFound:
                fresh[wid] = None
                db.deactivate(wid)  # one warning only, even if the send fails
                try:
                    send(f"⚠️ Listing no longer exists (404) — stopped watching:\n{html.escape(w['title'])}\n{html.escape(w['url'])}")
                except Exception as e:
                    log.warning('404 warning send failed: %s', e)
                continue
            except Exception as e:
                log.warning('refresh %s failed, using stored price: %s', w['item_id'], e)
            if w['end_ts'] <= now:
                db.deactivate(wid)
                w = None
            fresh[wid] = w
        w = fresh[wid]
        if w is None:
            continue
        try:
            needs_ack = a['offset_min'] in ack_offs
            mid = send(alert_text(w, a['offset_min'], now, needs_ack=needs_ack), a['id'] if needs_ack else None)
            db.mark_sent(a['id'], now, mid, 'sent' if needs_ack else 'delivered')
        except Exception as e:
            log.warning('send alert %s failed, will retry: %s', a['id'], e)


BIN_EVERY = 15 * 60  # shortcut: eBay allows 5,000 lookups/day; 15 min x 50 Buy It Now watches = 4,800. Lower it for fewer watches.


def check_bins(now, send=send, fetch=fetch_watch):
    """Buy It Now watches: re-check each every BIN_EVERY; message on a price drop, and once when sold/ended."""
    for w in db.q('SELECT * FROM watches WHERE active=1 AND auction=0 AND COALESCE(checked_ts, 0) <= ?', (now - BIN_EVERY,)):
        link = f"{html.escape(w['title'])}\n{html.escape(w['url'])}"
        try:
            it = fetch(w)
        except ebay.NotFound:
            it = None
        except Exception as e:
            log.warning('Buy It Now check %s failed: %s', w['item_id'], e)
            db.q('UPDATE watches SET checked_ts=? WHERE id=?', (int(now), w['id']))  # back off; retry next interval
            continue
        try:
            if it is None or not it['available'] or 0 < it['end_ts'] <= now:
                if it:
                    refresh(w, it, now)
                db.deactivate(w['id'])  # one message only, even if the send fails
                send(f"🛑 <b>Sold or ended</b> (last price {shown_price(w, (it or w)['price'])})\n{link}")
                continue
            refresh(w, it, now)
            old, new = ebay.price_value(w['price']), ebay.price_value(it['price'])
            if old and new is not None and new < old and ebay.currency(w['price']) == ebay.currency(it['price']):
                send(f"📉 <b>Price drop</b>: {shown_price(w)} → <b>{shown_price(w, it['price'])}</b>"
                     f" (−{(old - new) / old:.0%})\n{link}")
        except Exception as e:
            log.warning('Buy It Now notify %s failed: %s', w['item_id'], e)


def check_max(now, send=send, fetch=fetch_watch):
    """Auctions with a max bid: re-check every 5 min, every minute in the last 15 min."""
    for w in db.q('SELECT * FROM watches WHERE active=1 AND auction=1 AND max_bid IS NOT NULL AND end_ts > ?'
                  ' AND COALESCE(checked_ts, 0) <= ? - CASE WHEN end_ts - ? <= 900 THEN 50 ELSE 290 END',
                  (now, now, now)):
        try:
            it = fetch(w)
        except ebay.NotFound:
            continue  # the reminder path sends the 404 warning
        except Exception as e:
            log.warning('max-bid check %s failed: %s', w['item_id'], e)
            continue
        try:
            refresh(w, it, now)
            apply_max(db.watch(w['id']), now, send)
        except Exception as e:
            log.warning('max-bid notice %s failed: %s', w['item_id'], e)


def edit_acked(rows, who, extra_msg_ids=()):
    for r in rows:
        w = db.watch(r['watch_id'])
        for mid in {r['last_msg_id'], *extra_msg_ids} - {None}:
            try:
                tg('editMessageText', chat_id=chat_id(), message_id=mid, parse_mode='HTML',
                   disable_web_page_preview=True, text=alert_text(w, r['offset_min'], acked_by=who))
            except Exception as e:
                log.info('edit %s failed: %s', mid, e)


def name(user):
    return ' '.join(filter(None, [user.get('first_name'), user.get('last_name')])) or user.get('username') or str(user['id'])


def list_text(now):
    rows = db.active_watches()
    if not rows:
        return 'No active watches. Paste an eBay link to add one.'
    return '\n\n'.join(f"• <a href=\"{html.escape(w['url'])}\">{html.escape(w['title'])}</a>\n  " +
                       (f"{shown_price(w)} ({w['bids']} bids)"
                        + (f" · max {max_label(w)}{' ⚠️' if over_max(w) else ''}" if w['max_bid'] else '') +
                        f" — ends {db.fmt_kl(w['end_ts'])} ({db.left(w['end_ts'], now)} left)" if w['auction'] else
                        f"Buy It Now {shown_price(w)}") for w in rows)


DIGEST_HOUR, DIGEST_SPAN = 20, 16 * 3600  # 8pm MYT: auctions ending in the next 16 h


def digest(now, send=send):
    """Once a day, on the first tick in the 8pm MYT hour (skipped if cron is down that whole hour)."""
    t = datetime.fromtimestamp(now, db.KL)
    if t.hour != DIGEST_HOUR or db.setting('digest_day') == t.date().isoformat():
        return
    db.set_setting('digest_day', t.date().isoformat())  # one digest only, even if the send fails
    rows = [w for w in db.auctions_between(now, now + DIGEST_SPAN, now) if w['active']]
    if not rows:
        return
    send(f'🗓 <b>Auctions ending in the next 16 hours ({len(rows)})</b>\n\n' + '\n\n'.join(
        f"• <b>{datetime.fromtimestamp(w['end_ts'], db.KL):%a %H:%M}</b> ({db.left(w['end_ts'], now)} left)"
        f" <a href=\"{html.escape(w['url'])}\">{html.escape(w['title'])}</a>\n  {shown_price(w)}"
        f" ({w['bids']} bids)" + (f" · max {max_label(w)}{' ⚠️' if over_max(w) else ''}" if w['max_bid'] else '')
        for w in rows))


def add_from_text(text, who, now):
    try:
        it = ebay.lookup(text)
    except ValueError as e:
        return str(e)
    except Exception as e:
        return f'eBay lookup failed: {e}'
    err = ebay.problem(it, now)
    if err:
        return err
    show = parse_show_cur(text)
    if show:
        return set_show_cur(it, show, who, now)
    got = parse_max(text) if it['auction'] else None  # max bid only applies to auctions
    mx = typed = None
    if got and got[0] > 0:
        amount, cur = got
        if cur == '$':  # bare $: USD, SGD and AUD are all "$", so don't guess
            return (f'Which dollar? Add a currency code, e.g. <code>link max {amount:g} USD</code>'
                    f' (or SGD, AUD). Nothing was added.')
        try:
            mx, typed = to_listing_currency(amount, cur, it['price'])
        except ValueError as e:
            return f'Not added: {html.escape(str(e))}'
    label = lambda: max_label({'max_bid': mx, 'price': it['price'], 'max_input': typed})
    p = ebay.price_value(it['price'])
    if mx and p is not None and p >= mx * OVER:
        return (f"Not added: the bid is already {html.escape(it['price'])}, {p / mx - 1:.0%} over your max"
                f" {label()} (auto-remove limit is +{OVER - 1:.0%}).")
    if db.add_watch(it, who, now, mx, typed) is None:
        old = next(iter(db.q('SELECT id FROM watches WHERE item_id=? AND active=1', (it['item_id'],))), None)
        if mx and old:  # re-pasting a watched auction with an amount changes its max
            db.set_max(old['id'], mx, typed)
            return f"Max bid set to <b>{label()}</b> for {html.escape(it['title'])}."
        return 'Already on the watchlist.' + (' Paste the link with an amount (e.g. <code>link, max 150 MYR</code>) to set a max bid.'
                                              if it['auction'] else '')
    if not it['auction']:
        return (f"👀 Watching (Buy It Now): {html.escape(it['title'])}\nPrice: {html.escape(it['price'])}\n"
                f"I'll message here if the price drops or it sells (checked every {BIN_EVERY // 60} min).")
    return (f"👀 Watching: {html.escape(it['title'])}\nCurrent bid: {html.escape(it['price'])} ({it['bids']} bids)\n" +
            (f"Max bid: <b>{label()}</b> (warned when passed, removed at {money(mx * OVER, it['price'])})\n"
             if mx else '') +
            f"Ends: {db.fmt_kl(it['end_ts'])} ({db.left(it['end_ts'], now)} left)\nReminders: {db.setting('offsets')} min before end")


def set_show_cur(it, cur, who, now):
    """'<link> USD': notifications for this watch show prices in USD (adds the watch first if it isn't watched)."""
    if cur == '$':  # USD, SGD and AUD are all "$", so don't guess
        return 'Which dollar? Use a currency code, e.g. <code>link USD</code> (or SGD, AUD). Nothing was changed.'
    lcur = ebay.currency(it['price'])
    try:
        if lcur and cur != lcur:
            ebay.convert(1, lcur, cur)  # unknown codes fail here, not in every later notification
    except ValueError as e:
        return f'Not changed: {html.escape(str(e))}'
    new = db.add_watch(it, who, now)
    wid = new or next(iter(db.q('SELECT id FROM watches WHERE item_id=? AND active=1', (it['item_id'],))), {}).get('id')
    if not wid:
        return 'Already on the watchlist.'
    db.q('UPDATE watches SET show_cur=? WHERE id=?', (None if cur == lcur else cur, wid))
    w = db.watch(wid)
    return ((f"👀 Watching: {html.escape(it['title'])}\n" if new else f"{html.escape(it['title'])}\n") +
            f"{'Current bid' if it['auction'] else 'Price'}: {shown_price(w)}\n"
            f"Notifications for this watch now show prices in <b>{cur}</b>"
            + (' (the listing\'s own currency)' if cur == lcur else ' (eBay price in brackets)') + '.'
            + (f"\nEnds: {db.fmt_kl(it['end_ts'])} ({db.left(it['end_ts'], now)} left)" if new and it['auction'] else ''))


def remove_menu(chat):
    """/remove with no argument: one 🗑 button per active watch."""
    rows = db.active_watches()
    if not rows:
        return send('Nothing on the watchlist to remove.', chat=chat)
    buttons = [[(f"🗑 {w['title'][:45]}{'…' if len(w['title']) > 45 else ''}", f"rm:{w['id']}")] for w in rows]
    if len(rows) > 1:
        buttons.append([(f'🗑 Remove all ({len(rows)})', 'rmall')])
    return send('Tap a watch to remove it:', chat=chat, buttons=buttons)


def remove_all_callback(cq, who):
    """'rmall' asks to confirm (a stray tap in the group must not wipe the list); 'rmall!' removes; 'rmno' cancels."""
    chat, mid, data = cq['message']['chat']['id'], cq['message']['message_id'], cq['data']
    edit = lambda text, buttons=None: tg('editMessageText', chat_id=chat, message_id=mid, parse_mode='HTML', text=text,
                                         **({'reply_markup': {'inline_keyboard': [[{'text': t, 'callback_data': d}
                                             for t, d in row] for row in buttons]}} if buttons else {}))
    rows = db.active_watches()
    if data == 'rmno':
        tg('answerCallbackQuery', callback_query_id=cq['id'], text='Cancelled')
        return edit('Cancelled. Nothing was removed.')
    if not rows:
        tg('answerCallbackQuery', callback_query_id=cq['id'], text='Nothing to remove')
        return edit('The watchlist is already empty.')
    if data == 'rmall':
        tg('answerCallbackQuery', callback_query_id=cq['id'])
        return edit(f'Remove <b>all {len(rows)}</b> watches? Their reminders and price checks stop.',
                    [[('🗑 Yes, remove all', 'rmall!'), ('Cancel', 'rmno')]])
    for w in rows:
        db.deactivate(w['id'])
    tg('answerCallbackQuery', callback_query_id=cq['id'], text='Removed all')
    return edit(f'🗑 Removed all {len(rows)} watches (by {html.escape(who)}):\n' +
                '\n'.join(f"• {html.escape(w['title'])}" for w in rows))


def remove_item(arg, who, chat):
    """/remove <link or item number>."""
    try:
        hit = ebay.find_item(arg)
    except Exception as e:
        return send(f'Could not read that link: {html.escape(str(e))}', chat=chat)
    w = hit and next(iter(db.q('SELECT * FROM watches WHERE item_id=? AND active=1', (hit[0],))), None)
    if not w:
        return send("That item isn't on the watchlist. Send /remove on its own to pick from a list.", chat=chat)
    db.deactivate(w['id'])
    return send(f"🗑 Removed: {html.escape(w['title'])} (by {html.escape(who)})", chat=chat)


def handle(u, now):
    allowed = chat_id()
    if 'callback_query' in u:
        cq = u['callback_query']
        if allowed and str(cq['message']['chat']['id']) != allowed:
            return
        who = name(cq['from'])
        if cq.get('data') in ('rmall', 'rmall!', 'rmno'):
            return remove_all_callback(cq, who)
        if cq.get('data', '').startswith('rm:'):  # 🗑 button from the /remove menu
            try:
                w = db.watch(int(cq['data'][3:]))
            except ValueError:
                w = None
            if not w or not w['active']:
                return tg('answerCallbackQuery', callback_query_id=cq['id'], text='Already removed')
            db.deactivate(w['id'])
            tg('answerCallbackQuery', callback_query_id=cq['id'], text='Removed')
            return tg('editMessageText', chat_id=cq['message']['chat']['id'], message_id=cq['message']['message_id'],
                      parse_mode='HTML', text=f"🗑 Removed: {html.escape(w['title'])} (by {html.escape(who)})")
        try:
            rows = db.ack(who, now, int(cq.get('data', '').split(':')[1]))
        except (IndexError, ValueError):
            rows = []
        tg('answerCallbackQuery', callback_query_id=cq['id'], text='Acknowledged' if rows else 'Already handled')
        edit_acked(rows, who, [cq['message']['message_id']])
        return
    msg = u.get('message') or {}
    text, chat = msg.get('text', ''), str(msg.get('chat', {}).get('id', ''))
    if not text:
        return
    cmd = text.split()[0].split('@')[0].lower()
    if cmd == '/start':
        return send(f'Hi! Paste an eBay link (auction or Buy It Now) to watch it. Put an amount after an auction link'
                    f' (e.g. <code>link, max 150 MYR</code>; no currency = the listing\'s) to set your max bid.'
                    f' Put just a currency code after a link (e.g. <code>link USD</code>) to get that watch\'s'
                    f' notifications in that currency.\n/list — active watches\n'
                    f'/remove — remove a watch (or /remove &lt;link&gt;)\n/ack — acknowledge all alerts\n\n'
                    f'This chat ID is <code>{chat}</code> — put it in the web app Settings page.', chat=chat)
    if allowed and chat != allowed:
        return  # shortcut: only the configured chat may use the bot; no other auth
    who = name(msg.get('from', {}))
    if cmd == '/ack':
        rows = db.ack(who, now)
        edit_acked(rows, who)
        return send(f'✅ Acknowledged {len(rows)} alert(s).' if rows else 'Nothing to acknowledge.', chat=chat)
    if cmd == '/list':
        return send(list_text(now), chat=chat)
    if cmd == '/remove':  # before link detection: "/remove <link>" must not add the link
        arg = text.split(maxsplit=1)[1] if len(text.split(maxsplit=1)) > 1 else ''
        return remove_item(arg, who, chat) if arg else remove_menu(chat)
    if ebay.find_item(text):
        return send(add_from_text(text, who, now), chat=chat)


def flush_outbox():
    for r in db.q('SELECT * FROM outbox WHERE sent_at IS NULL AND error IS NULL ORDER BY id'):
        try:
            send(r['text'])
            db.q('UPDATE outbox SET sent_at=? WHERE id=?', (int(time.time()), r['id']))
        except Exception as e:
            db.q('UPDATE outbox SET error=? WHERE id=?', (str(e), r['id']))


def run_tick(now=None):
    """One cron call: pick up new watches/settings from the UI, send due reminders, send test messages."""
    now = now or time.time()
    if not db.claim_tick(now):
        return 'busy'  # previous call still running
    try:
        db.set_setting('last_tick', int(now))  # shown in the UI so a dead cron job is visible
        db.ensure_alerts(now)
        tick(now)
        check_bins(now)
        check_max(now)
        try:
            digest(now)
        except Exception as e:
            log.warning('daily digest failed: %s', e)
        try:
            trello.check(now, send)
        except Exception as e:
            log.warning('trello reminders failed: %s', e)
        flush_outbox()
        return 'ok'
    finally:
        db.release_tick()


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    db.init()
    print(run_tick())
