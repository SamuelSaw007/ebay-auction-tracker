"""Streamlit UI. Reads/writes the shared DB only — never sends Telegram messages (the Vercel bot does that).
Run: streamlit run ui/app.py"""
import hmac, os, sys, time
import streamlit as st

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import db, ebay

st.set_page_config(page_title='eBay auction tracker', page_icon='⏰', layout='wide')


def password_gate():
    """APP_PASSWORD (Streamlit secret / .env) protects the public URL; unset = no gate (local use)."""
    want = os.environ.get('APP_PASSWORD', '')
    if not want or st.session_state.get('authed'):
        return
    with st.form('login'):
        pw = st.text_input('Password', type='password')
        ok = st.form_submit_button('Enter')
    if ok and hmac.compare_digest(pw.encode(), want.encode()):
        st.session_state.authed = True
        st.rerun()
    if ok:
        st.error('Wrong password.')
    st.stop()


password_gate()
st.cache_resource(db.init)()  # create tables once per server, not on every rerun


def md(s):
    """Escape text for st.markdown (titles often contain $ and brackets)."""
    for ch in '\\[]$*_`':
        s = s.replace(ch, '\\' + ch)
    return s


@st.fragment(run_every='1s')
def countdown(end_ts):
    st.metric('Time left', db.left(end_ts))


def preview_section():
    with st.form('lookup', border=False):
        link = st.text_input('eBay link (full URL, ebay.us short link, or item number)')
        go = st.form_submit_button('Preview')
    if go:
        st.session_state.pop('preview', None)
        try:
            it = ebay.lookup(link)
            err = ebay.problem(it) or ('This item is already on the watchlist.' if db.is_watched(it['item_id']) else None)
            if err:
                st.error(err)
            else:
                st.session_state.preview = it
        except ValueError as e:
            st.error(str(e))
        except Exception as e:
            st.error(f'eBay lookup failed: {e}')

    it = st.session_state.get('preview')
    if not it:
        return
    with st.container(border=True):
        img, info = st.columns([1, 3])
        if it['image_url']:
            img.image(it['image_url'])
        with info:
            st.markdown(f"#### [{md(it['title'])}]({it['url']})")
            st.markdown(f"**Current bid:** {md(it['price'])} · {it['bids']} bids  \n**Ends:** {db.fmt_kl(it['end_ts'])}")
            countdown(it['end_ts'])
            if st.button('Confirm & add', type='primary'):
                if time.time() >= it['end_ts']:
                    st.error('This auction has already ended.')
                elif db.add_watch(it, 'streamlit') is None:
                    st.error('This item is already on the watchlist.')
                else:
                    st.session_state.pop('preview')
                    st.toast(f"Added: {it['title']}")
                    st.rerun()


@st.fragment(run_every='30s')
def watchlist():
    rows = db.active_watches()
    st.subheader(f'Active watches ({len(rows)})')
    if not rows:
        st.info('No active watches yet.')
    widths = [5, 2, 3, 2, 1]
    if rows:
        for c, h in zip(st.columns(widths), ['Title', 'Price (bids)', 'Ends at (MYT)', 'Time left', '']):
            c.markdown(f'**{h}**')
    for w in rows:
        c = st.columns(widths, vertical_alignment='center')
        c[0].markdown(f"[{md(w['title'])}]({w['url']})")
        c[1].write(f"{w['price']} ({w['bids']})")
        c[2].write(db.fmt_kl(w['end_ts']))
        c[3].write(db.left(w['end_ts']))
        if c[4].button('Remove', key=f"rm{w['id']}"):
            db.deactivate(w['id'])
            st.rerun()

    ended = db.ended_watches()
    with st.expander(f'Ended / removed ({len(ended)})'):
        if ended:
            st.dataframe([{'Title': w['title'], 'Link': w['url'], 'Last price': w['price'], 'Bids': w['bids'],
                           'Ended (MYT)': db.fmt_kl(w['end_ts'])} for w in ended],
                         column_config={'Link': st.column_config.LinkColumn(display_text='open')}, hide_index=True)
        else:
            st.caption('Nothing yet.')


@st.fragment(run_every='15s')
def alert_status():
    rows = db.alerts_view()
    st.subheader('Reminder status')
    if not rows:
        st.info('No reminders yet — add a watch first.')
        return
    fmt = lambda ts: db.fmt_kl(ts) if ts else ''
    st.dataframe([{'Watch': r['title'], 'Active': bool(r['active']), 'Reminder': f"{r['offset_min']}m",
                   'Fires at': fmt(r['fire_ts']), 'Status': r['status'], 'Sends': r['send_count'],
                   'Last sent': fmt(r['last_sent_ts']), 'Acked by': r['acked_by'] or '', 'Acked at': fmt(r['acked_at'])}
                  for r in rows], hide_index=True)


def settings_section():
    st.subheader('Settings')
    with st.form('settings'):
        offs = st.text_input('Reminder offsets (minutes before end, comma-separated)', db.setting('offsets'))
        rep = st.number_input('Repeat unacknowledged reminders every (minutes)', 1, 120, int(db.setting('repeat_min')))
        chat = st.text_input('Telegram chat ID', db.setting('chat_id'), help='Send /start to the bot to see this chat ID.')
        if st.form_submit_button('Save'):
            try:
                vals = db.parse_offsets(offs)
            except ValueError as e:
                st.error(str(e))
            else:
                db.set_setting('offsets', ','.join(map(str, vals)))
                db.set_setting('repeat_min', int(rep))
                db.set_setting('chat_id', chat.strip())
                db.ensure_alerts()
                st.success('Saved. Reminders whose time already passed are marked expired.')
    if st.button('Send test message'):
        db.queue_test()
        st.success('Queued — it goes out on the next cron tick (within about a minute).')
    last = db.last_outbox()
    if last:
        state = (f"sent {db.fmt_kl(last['sent_at'])}" if last['sent_at'] else
                 f"failed: {last['error']}" if last['error'] else 'waiting for the bot…')
        st.caption(f'Last test message: {state}')


watch_tab, alert_tab = st.tabs(['Watchlist', 'Alerts'])
with watch_tab:
    preview_section()
    watchlist()
with alert_tab:
    alert_status()
    settings_section()
