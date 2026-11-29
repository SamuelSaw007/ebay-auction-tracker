"""Telegram bot: the only process that schedules and sends. All state lives in the DB, so a restart picks up
exactly where it left off. Uses the plain Telegram Bot HTTP API (long polling) via requests.
Run: python bot.py   (keep it running on an always-on machine)"""
import html, logging, os, time
import requests
import db, ebay

log = logging.getLogger('bot')
TOKEN = os.environ.get('TELEGRAM_BOT_TOKEN', '')
SYNC_EVERY = 30


def tg(method, **params):
    r = requests.post(f'https://api.telegram.org/bot{TOKEN}/{method}', json=params, timeout=40)
    d = r.json()
    if not d.get('ok'):
        raise RuntimeError(f"{method}: {d.get('description')}")
    return d['result']


def chat_id():
    return db.setting('chat_id') or os.environ.get('TELEGRAM_CHAT_ID', '')


def send(text, alert_id=None, chat=None):
    """Send to the configured chat; alerts get the ✅ Got it button. Returns the message id."""
    chat = chat or chat_id()
    if not chat:
        raise RuntimeError('No Telegram chat ID configured (set it in the Streamlit Alerts tab)')
    p = dict(chat_id=chat, text=text, parse_mode='HTML', disable_web_page_preview=True)
    if alert_id:
        p['reply_markup'] = {'inline_keyboard': [[{'text': '✅ Got it', 'callback_data': f'ack:{alert_id}'}]]}
    return tg('sendMessage', **p)['message_id']


def alert_text(w, offset_min, now=None, acked_by=None):
    t = (f"⏰ <b>{offset_min}m reminder</b>\n{html.escape(w['title'])}\n"
         f"Current bid: <b>{html.escape(str(w['price']))}</b> ({w['bids']} bids)\n"
         f"Ends: {db.fmt_kl(w['end_ts'])} ({db.left(w['end_ts'], now)} left)\n{html.escape(w['url'])}")
    return t + (f'\n\n✅ Acknowledged by {html.escape(acked_by)}' if acked_by else '')


def tick(now, send=send, fetch=lambda w: ebay.fetch(w['item_id'], w['marketplace'])):
    """One pass of the alert state machine:
    pending --(fire_ts reached)--> sent --(every repeat_min)--> sent ... --(ack)--> acked
    pending/sent --(auction ends / removed / 404)--> expired"""
    for w in db.q('SELECT id FROM watches WHERE active=1 AND end_ts<=?', (now,)):
        db.deactivate(w['id'])
    repeat = int(db.setting('repeat_min')) * 60
    due = db.q("SELECT a.id, a.watch_id, a.offset_min FROM alerts a JOIN watches w ON w.id=a.watch_id"
               " WHERE w.active=1 AND ((a.status='pending' AND a.fire_ts<=?) OR (a.status='sent' AND a.last_sent_ts<=?))"
               " ORDER BY a.fire_ts", (now, now - repeat))
    fresh = {}
    for a in due:
        wid = a['watch_id']
        if wid not in fresh:
            w = db.watch(wid)
            try:
                it = fetch(w)
                db.update_watch(wid, it)
                w = db.watch(wid)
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
            db.mark_sent(a['id'], now, send(alert_text(w, a['offset_min'], now), a['id']))
        except Exception as e:
            log.warning('send alert %s failed, will retry: %s', a['id'], e)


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
        return 'No active watches. Paste an eBay auction link to add one.'
    return '\n\n'.join(f"• <a href=\"{html.escape(w['url'])}\">{html.escape(w['title'])}</a>\n"
                       f"  {html.escape(str(w['price']))} ({w['bids']} bids) — ends {db.fmt_kl(w['end_ts'])}"
                       f" ({db.left(w['end_ts'], now)} left)" for w in rows)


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
    if db.add_watch(it, who, now) is None:
        return 'Already on the watchlist.'
    return (f"👀 Watching: {html.escape(it['title'])}\nCurrent bid: {html.escape(it['price'])} ({it['bids']} bids)\n"
            f"Ends: {db.fmt_kl(it['end_ts'])} ({db.left(it['end_ts'], now)} left)\nReminders: {db.setting('offsets')} min before end")


def handle(u, now):
    allowed = chat_id()
    if 'callback_query' in u:
        cq = u['callback_query']
        if allowed and str(cq['message']['chat']['id']) != allowed:
            return
        who = name(cq['from'])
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
        return send(f'Hi! Paste an eBay auction link to watch it.\n/list — active watches\n/ack — acknowledge all alerts\n\n'
                    f'This chat ID is <code>{chat}</code> — put it in the Streamlit Alerts settings.', chat=chat)
    if allowed and chat != allowed:
        return  # shortcut: only the configured chat may use the bot; no other auth
    who = name(msg.get('from', {}))
    if cmd == '/ack':
        rows = db.ack(who, now)
        edit_acked(rows, who)
        return send(f'✅ Acknowledged {len(rows)} alert(s).' if rows else 'Nothing to acknowledge.', chat=chat)
    if cmd == '/list':
        return send(list_text(now), chat=chat)
    if ebay.find_item(text):
        return send(add_from_text(text, who, now), chat=chat)


def flush_outbox():
    for r in db.q('SELECT * FROM outbox WHERE sent_at IS NULL AND error IS NULL ORDER BY id'):
        try:
            send(r['text'])
            db.x('UPDATE outbox SET sent_at=? WHERE id=?', (int(time.time()), r['id']))
        except Exception as e:
            db.x('UPDATE outbox SET error=? WHERE id=?', (str(e), r['id']))


def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    if not TOKEN:
        raise SystemExit('TELEGRAM_BOT_TOKEN missing from .env')
    db.init()
    offset, last_sync = int(db.setting('tg_offset')), 0
    log.info('bot started; db=%s', db.PATH)
    while True:
        now = time.time()
        try:
            if now - last_sync >= SYNC_EVERY:
                db.ensure_alerts(now)  # picks up watches / setting changes made in Streamlit
                last_sync = now
            tick(now)
            flush_outbox()
        except Exception:
            log.exception('tick failed')
        try:
            updates = tg('getUpdates', offset=offset, timeout=10, allowed_updates=['message', 'callback_query'])
        except Exception as e:
            log.warning('getUpdates failed: %s', e)
            time.sleep(5)
            continue
        for u in updates:
            offset = u['update_id'] + 1
            db.set_setting('tg_offset', offset)  # saved before handling so a bad update isn't replayed forever
            try:
                handle(u, time.time())
            except Exception:
                log.exception('update failed')


if __name__ == '__main__':
    main()
