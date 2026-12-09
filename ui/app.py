"""Streamlit UI. Reads/writes the shared DB only — never sends Telegram messages (the Vercel bot does that).
Run: streamlit run ui/app.py"""
import base64, glob, hmac, html, importlib, mimetypes, os, re, sys, time
from datetime import datetime, time as dtime, timedelta
import streamlit as st

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
import db, ebay, tasks, board, tasks_page

# Streamlit Cloud pulls new code and reruns this script without restarting, so db.py / ebay.py would stay the
# old version in memory (e.g. "module 'db' has no attribute ..."). Reload them whenever their file changed.
for _m in (ebay, db, tasks, board, tasks_page):  # dependencies first
    _mt = os.path.getmtime(_m.__file__)
    if getattr(_m, '_loaded_mtime', None) != _mt:
        importlib.reload(_m)
        _m._loaded_mtime = _mt

LOGO = next(iter(sorted(glob.glob(os.path.join(HERE, 'static', 'logo.*')))), None)
st.set_page_config(page_title='Shapes · eBay tracker', page_icon=LOGO or '⏰', layout='wide')


@st.cache_resource
def data_uri(path):
    """Embed an image in the page itself: on Streamlit Cloud the app runs in a frame under an extra path,
    where relative static-file URLs (app/static/...) don't resolve."""
    with open(path, 'rb') as f:
        return f"data:{mimetypes.guess_type(path)[0] or 'image/jpeg'};base64,{base64.b64encode(f.read()).decode()}"


LOGO_URI = data_uri(LOGO) if LOGO else ''

# Logo blurred into a page background under a maroon gradient (blur so its "SHAPES." text doesn't compete);
# gradient sidebar and primary buttons. ::before/::after sit behind the content inside .stApp's isolated stack.
BG = f"url('{LOGO_URI}') center / cover" if LOGO else 'none'
st.markdown(f"""<style>
.stApp {{ background: #140a0f; isolation: isolate; }}
.stApp::before {{ content: ''; position: fixed; inset: -40px; z-index: -1; background: {BG}; filter: blur(18px) saturate(1.15); }}
.stApp::after {{ content: ''; position: fixed; inset: 0; z-index: -1;
  background: linear-gradient(160deg, rgba(20,10,15,.80) 0%, rgba(74,24,42,.58) 45%, rgba(20,10,15,.90) 100%); }}
[data-testid="stHeader"] {{ background: transparent; }}
[data-testid="stSidebar"] {{ background: linear-gradient(180deg, rgba(74,24,42,.95) 0%, rgba(36,14,24,.97) 55%, rgba(20,10,15,.98) 100%); }}
[data-testid="stVerticalBlockBorderWrapper"] {{ background: rgba(36,18,27,.55); backdrop-filter: blur(6px); }}
[data-testid="stMarkdownContainer"] a {{ color: #f2a9b3; }}
button[kind^="primary"] {{ background: linear-gradient(135deg, #8e2a3d 0%, #c9524f 100%); border: none; }}
button[kind^="primary"]:hover {{ background: linear-gradient(135deg, #a3324a 0%, #dc6a5c 100%); }}
</style>""", unsafe_allow_html=True)


def password_gate():
    """APP_PASSWORD (Streamlit secret / .env) protects the public URL; unset = no gate (local use)."""
    want = os.environ.get('APP_PASSWORD', '')
    if not want or st.session_state.get('authed'):
        return
    _, mid, _ = st.columns([1, 1, 1])
    with mid:
        if LOGO:
            st.html(f'<img src="{LOGO_URI}" alt="Shapes" style="width:100%; border-radius:14px; display:block">')
        with st.form('login'):
            pw = st.text_input('Password', type='password')
            ok = st.form_submit_button('Enter', type='primary', width='stretch')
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
        link = st.text_input('eBay link (full URL, share link like ebay.io/…, or item number)')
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
            if it['auction']:
                st.markdown(f"**Auction** · current bid **{md(it['price'])}** · {it['bids']} bids  \n**Ends:** {db.fmt_kl(it['end_ts'])}")
                countdown(it['end_ts'])
                lcur = ebay.currency(it['price'])
                a, b = st.columns([3, 1])
                amt = a.number_input('Max bid, optional', min_value=0.0, value=None, step=10.0,
                                     help="You'll get a Telegram message when the bid passes it, "
                                     "and the watch is removed once the bid is 20% over it.")
                cur = b.selectbox('Currency', list(dict.fromkeys(c for c in (lcur, 'MYR', 'USD', 'GBP', 'EUR', 'SGD', 'AUD') if c)))
            else:
                amt = None
                st.markdown(f"**Buy It Now** · **{md(it['price'])}**  \n"
                            f"Checked every 15 min; you'll get a Telegram message if the price drops or it sells.")
            p = ebay.price_value(it['price'])
            if st.button('Confirm & add', type='primary'):
                mx = typed = None
                if amt:
                    try:
                        mx = round(ebay.convert(amt, cur, lcur), 2) if lcur and cur != lcur else amt
                        typed = f'{amt:,.2f} {cur}' if lcur and cur != lcur else None
                    except ValueError as e:
                        st.error(str(e))
                        return
                if ebay.problem(it):
                    st.error(ebay.problem(it))
                elif mx and p is not None and p >= mx * 1.2:
                    st.error(f"The bid is already {p / mx - 1:.0%} over that max; it would be removed straight away.")
                elif db.add_watch(it, 'streamlit', max_bid=mx or None, max_input=typed) is None:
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
    widths = [1, 5, 2, 3, 2, 1]
    if rows:
        for c, h in zip(st.columns(widths), ['', 'Title', 'Price', 'Ends at (MYT)', 'Time left', '']):
            c.markdown(f'**{h}**')
    for w in rows:
        c = st.columns(widths, vertical_alignment='center')
        if w['image_url']:
            c[0].image(re.sub(r's-l\d+', 's-l225', w['image_url']), width=72)  # eBay serves smaller sizes by URL
        c[1].markdown(f"[{md(w['title'])}]({w['url']})  \n" +
                      (':gray-badge[Auction]' if w['auction'] else ':red-badge[Buy It Now]') +
                      (f" :{'red' if (ebay.price_value(w['price']) or 0) > w['max_bid'] else 'green'}"
                       f"-badge[Max {w['max_bid']:,.2f}{' = ' + w['max_input'] if w.get('max_input') else ''}]" if w.get('max_bid') else ''))
        if w['auction']:
            c[2].write(f"{w['price']} ({w['bids']} bids)")
            c[3].write(db.fmt_kl(w['end_ts']))
            c[4].write(db.left(w['end_ts']))
        else:
            c[2].write(w['price'])
            c[3].write('No end time' if not w['end_ts'] else db.fmt_kl(w['end_ts']))
            c[4].caption(f"checked {db.left(time.time(), w['checked_ts']) if w['checked_ts'] else '—'} ago")
        if c[5].button(':material/delete:', key=f"rm{w['id']}", help='Remove from watchlist'):
            db.deactivate(w['id'])
            st.rerun()

    ended = db.ended_watches()
    with st.expander(f'Ended / removed ({len(ended)})'):
        if ended:
            st.dataframe([{'': w['image_url'], 'Title': w['title'], 'Type': 'Auction' if w['auction'] else 'Buy It Now',
                           'Link': w['url'], 'Last price': w['price'],
                           'Ended / last checked (MYT)': db.fmt_kl(w['end_ts'] if w['auction'] else w['checked_ts'])} for w in ended],
                         column_config={'': st.column_config.ImageColumn(width='small'),
                                        'Link': st.column_config.LinkColumn(display_text='open')}, hide_index=True)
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
        offs = st.text_input('Reminder offsets (minutes before end, comma-separated)', db.setting('offsets'),
                             help='Each one sends a Telegram reminder that many minutes before an auction ends.')
        acks = st.text_input('Reminders that need ✅ (repeat until acknowledged)', db.setting('ack_offsets'),
                             help='These get a ✅ Got it button and repeat until someone taps it or the auction ends. '
                                  'The others are sent once. Leave empty for none.')
        rep = st.number_input('Repeat unacknowledged reminders every (minutes)', 1, 120, int(db.setting('repeat_min')))
        chat = st.text_input('Telegram chat ID', db.setting('chat_id'), help='Send /start to the bot to see this chat ID.')
        if st.form_submit_button('Save'):
            try:
                vals = db.parse_offsets(offs)
                ack_vals = db.parse_offsets(acks, allow_empty=True)
                if not set(ack_vals) <= set(vals):
                    raise ValueError('Every reminder that needs ✅ must also be in the reminder offsets.')
            except ValueError as e:
                st.error(str(e))
            else:
                db.set_setting('offsets', ','.join(map(str, vals)))
                db.set_setting('ack_offsets', ','.join(map(str, ack_vals)))
                db.set_setting('repeat_min', int(rep))
                db.set_setting('chat_id', chat.strip())
                db.ensure_alerts()
                st.success('Saved. Reminders whose time already passed are marked expired.')
    if st.button('Send test message'):
        db.queue_test()
        st.success('Queued — it goes out on the next cron tick (within about a minute).')
    lt = db.setting('last_tick')
    ago = int(time.time()) - int(lt) if lt else None
    if ago is None:
        st.warning('The cron job has never called the bot: reminders and test messages will not go out.')
    elif ago > 180:
        st.warning(f'Last cron tick was {ago // 60} min ago ({db.fmt_kl(int(lt))}): check the cron-job.org job.')
    else:
        st.caption(f'Cron healthy: last tick {ago} s ago.')
    last = db.last_outbox()
    if last:
        state = (f"sent {db.fmt_kl(last['sent_at'])}" if last['sent_at'] else
                 f"failed: {last['error']}" if last['error'] else 'waiting for the bot…')
        st.caption(f'Last test message: {state}')


def sidebar_clock():
    """TOS-style live card: Kuala Lumpur time + countdown to the next auction ending (runs in the browser)."""
    rows = db.active_watches()
    nxt = [w for w in rows if w['auction'] and w['end_ts'] > time.time()][:1]
    end_ms = nxt[0]['end_ts'] * 1000 if nxt else 0
    label = f"NEXT AUCTION ENDS · {len(rows)} WATCHED" if nxt else f'NO AUCTIONS · {len(rows)} WATCHED'
    st.iframe(f"""
        <html><head><style>
          html, body {{ margin:0; padding:0; overflow:hidden; background:transparent; user-select:none; }}
          .card {{ font-family:'Segoe UI',system-ui,-apple-system,Roboto,Arial,sans-serif; font-variant-numeric:tabular-nums;
                   box-sizing:border-box; padding:12px 14px; background:rgba(42,18,28,0.72); border:1px solid #4a2232; border-radius:14px; }}
          .pill {{ display:flex; align-items:center; gap:8px; color:#b89aa5; font-size:0.66rem; letter-spacing:0.12em; }}
          .dot {{ width:8px; height:8px; border-radius:50%; background:#f08a6c; box-shadow:0 0 10px #f08a6c; animation:pulse 2s infinite; }}
          @keyframes pulse {{ 50% {{ opacity:0.35; }} }}
          @media (prefers-reduced-motion: reduce) {{ .dot {{ animation:none; }} }}
          .label {{ color:#b89aa5; font-size:0.62rem; letter-spacing:0.12em; margin-top:10px; }}
          .time {{ color:#e8707e; font-size:1.55rem; font-weight:700; line-height:1.25; text-shadow:0 0 14px rgba(232,112,126,0.35); }}
          .count {{ color:#f5e9ec; font-size:1.2rem; font-weight:650; line-height:1.25; }}
        </style></head><body>
          <div class="card">
            <div class="pill"><span class="dot"></span><span style="color:#f08a6c;font-weight:700;">KUALA LUMPUR</span><span>&middot; MYT</span></div>
            <div id="t" class="time">--:--:--</div>
            <div class="label">{label}</div>
            <div id="c" class="count">{'--:--:--' if nxt else '&mdash;'}</div>
          </div>
          <script>
            const end = {end_ms}, pad = n => String(n).padStart(2, '0');
            function tick() {{
              const now = new Date();
              document.getElementById('t').textContent = now.toLocaleTimeString('en-MY', {{timeZone:'Asia/Kuala_Lumpur', hour12:true, hour:'2-digit', minute:'2-digit', second:'2-digit'}});
              if (!end) return;
              const s = Math.max(0, Math.floor((end - now) / 1000)), d = Math.floor(s / 86400);
              document.getElementById('c').textContent = (d ? d + 'd ' : '') + pad(Math.floor(s % 86400 / 3600)) + ':' + pad(Math.floor(s % 3600 / 60)) + ':' + pad(s % 60);
            }}
            tick(); setInterval(tick, 1000);
          </script>
        </body></html>""", height=122)


def page_watchlist():
    preview_section()
    watchlist()


def page_alerts():
    alert_status()


def week_html(days, by_day, today, now):
    """7-day grid; days with an auction ending are highlighted, today is outlined."""
    cells = []
    for d in days:
        evs = ''.join(
            f'<a class="ev{" done" if w["end_ts"] <= now else ""}" href="{html.escape(w["url"])}" target="_blank">'
            f'<img src="{html.escape(re.sub(r"s-l[0-9]+", "s-l140", w["image_url"] or ""))}" alt="">'
            f'<span><b>{datetime.fromtimestamp(w["end_ts"], db.KL):%H:%M}</b> · {html.escape(w["title"])}'
            f'<em>{html.escape(str(w["price"]))} · {w["bids"]} bids{" · ended" if w["end_ts"] <= now else ""}</em></span></a>'
            for w in by_day.get(d, []))
        cls = 'day' + (' has' if d in by_day else '') + (' today' if d == today else '') + (' past' if d < today else '')
        cells.append(f'<div class="{cls}"><div class="hd"><span>{d:%a}</span><b>{d.day}</b><span>{d:%b}</span>'
                     f'{f"<i>{len(by_day[d])}</i>" if d in by_day else ""}</div>{evs or "<div class=none>—</div>"}</div>')
    return f"""<style>
      .cal {{ display:grid; grid-template-columns:repeat(7, minmax(0, 1fr)); gap:10px; }}
      .day {{ min-height:150px; padding:10px; border-radius:14px; background:rgba(36,18,27,.45); border:1px solid rgba(90,40,56,.45); }}
      .day.past {{ opacity:.55; }}
      .day.has {{ background:linear-gradient(160deg, rgba(176,56,75,.55) 0%, rgba(74,24,42,.65) 100%); border-color:#c9524f;
                 box-shadow:0 0 18px rgba(201,82,79,.25); }}
      .day.today {{ outline:2px solid #f08a6c; outline-offset:2px; }}
      .hd {{ display:flex; align-items:baseline; gap:6px; color:#d8b9c2; font-size:.72rem; letter-spacing:.08em;
             text-transform:uppercase; margin-bottom:8px; }}
      .hd b {{ color:#f5e9ec; font-size:1.35rem; letter-spacing:0; }}
      .hd i {{ margin-left:auto; font-style:normal; background:#f08a6c; color:#140a0f; border-radius:9px; padding:0 7px; font-weight:700; }}
      .ev {{ display:flex; gap:8px; align-items:flex-start; padding:6px; margin-top:6px; border-radius:10px;
             background:rgba(20,10,15,.45); color:#f5e9ec !important; text-decoration:none; font-size:.78rem; line-height:1.3; }}
      .ev:hover {{ background:rgba(20,10,15,.7); }}
      .ev.done {{ opacity:.6; }}
      .ev img {{ width:34px; height:34px; object-fit:cover; border-radius:6px; flex:none; }}
      .ev span {{ overflow:hidden; display:-webkit-box; -webkit-line-clamp:4; -webkit-box-orient:vertical; }}
      .ev b {{ color:#f2a9b3; }}
      .ev em {{ display:block; font-style:normal; color:#d8b9c2; font-size:.72rem; margin-top:2px; }}
      .none {{ color:#7d5d68; font-size:.8rem; }}
      @media (max-width: 900px) {{  /* phones: one column, empty days collapse to a single row */
        .cal {{ grid-template-columns:1fr; gap:6px; }}
        .day {{ min-height:0; }}
        .day:not(.has) {{ display:flex; align-items:baseline; gap:10px; padding:6px 10px; }}
        .day:not(.has) .hd {{ margin-bottom:0; }} }}
    </style><div class="cal">{''.join(cells)}</div>"""


def page_calendar():
    st.subheader('Auction calendar')
    off = st.session_state.setdefault('week_off', 0)
    today = datetime.now(db.KL).date()
    monday = today - timedelta(days=today.weekday()) + timedelta(weeks=off)
    days = [monday + timedelta(days=i) for i in range(7)]
    start = int(datetime.combine(monday, dtime.min, db.KL).timestamp())
    now = int(time.time())
    rows = db.auctions_between(start, start + 7 * 86400, now)
    by_day = {}
    for w in rows:
        by_day.setdefault(datetime.fromtimestamp(w['end_ts'], db.KL).date(), []).append(w)

    prev, label, nxt = st.columns([1, 4, 1], vertical_alignment='center')
    if prev.button(':material/chevron_left: Prev', width='stretch'):
        st.session_state.week_off -= 1
        st.rerun()
    label.markdown(f"<div style='text-align:center'><b>{days[0]:%d %b} – {days[-1]:%d %b %Y}</b> · MYT · "
                   f"{len(rows)} auction{'s' if len(rows) != 1 else ''} ending</div>", unsafe_allow_html=True)
    if nxt.button('Next :material/chevron_right:', width='stretch'):
        st.session_state.week_off += 1
        st.rerun()
    if off and st.button('Back to this week'):
        st.session_state.week_off = 0
        st.rerun()
    st.html(week_html(days, by_day, today, now))


pages = {
    'Auctions': [st.Page(page_watchlist, title='Watchlist', url_path='watchlist', icon=':material/gavel:', default=True),
                 st.Page(page_calendar, title='Calendar', url_path='calendar', icon=':material/calendar_month:')],
    'Tasks': [st.Page(tasks_page.page_tasks, title='Board', url_path='tasks', icon=':material/view_kanban:'),
              st.Page(tasks_page.page_people, title='People', url_path='people', icon=':material/group:')],
    'Tools': [st.Page(page_alerts, title='Alerts', url_path='alerts', icon=':material/notifications:'),
              st.Page(settings_section, title='Settings', url_path='settings', icon=':material/settings:')],
}
nav = st.navigation(pages, expanded=True)
st.logo(os.path.join(HERE, 'static', 'wordmark.svg'), size='large')  # "SHAPES." in the logo's bold sans
with st.sidebar:
    sidebar_clock()
nav.run()
