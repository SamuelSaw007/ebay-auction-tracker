"""Tasks section of the Shapes app: all-projects overview, per-project drag-and-drop board, task/project
dialogs and the people (PIC) list. Data lives in tasks.py; the board widget in board.py."""
import time
import zlib
from datetime import datetime, time as dtime, timedelta
import streamlit as st
import db, tasks
import board as board_ui  # module attribute, so a reloaded board.py is picked up

AVATAR = ['#b0384b', '#4a74c9', '#3f9e6e', '#8460c4', '#d99a2b', '#2f8f9d', '#dc6a5c', '#6d8a3a']
END_OF_DAY = dtime(23, 59)


# ---- small helpers ----
def esc(s):
    for ch in '\\[]$*_`':
        s = s.replace(ch, '\\' + ch)
    return s


def initials(name):
    parts = name.split()
    return (parts[0][0] + (parts[-1][0] if len(parts) > 1 else parts[0][1:2])).upper() if parts else '?'


def avatar_color(name):
    return AVATAR[zlib.crc32(name.encode()) % len(AVATAR)]


def due_label(ts, now=None):
    """'Today 18:00', 'Tomorrow', 'Fri 12 Dec' (time shown unless it's the end-of-day default)."""
    d, today = datetime.fromtimestamp(ts, db.KL), datetime.fromtimestamp(now or time.time(), db.KL).date()
    days = (d.date() - today).days
    day = ('Today' if days == 0 else 'Tomorrow' if days == 1 else 'Yesterday' if days == -1 else
           d.strftime('%a %d %b') + (d.strftime(' %Y') if d.year != today.year else ''))
    return day + ('' if (d.hour, d.minute) == (23, 59) else d.strftime(' %H:%M'))


def due_state(ts, done, now=None):
    now = now or time.time()
    return 'done' if done else 'overdue' if ts < now else 'soon' if ts - now < 48 * 3600 else ''


def deadline_text(ts, now=None):
    now = now or time.time()
    days = (datetime.fromtimestamp(ts, db.KL).date() - datetime.fromtimestamp(now, db.KL).date()).days
    return (f':red[overdue by {-days} day{"s" * (days != -1)}]' if days < 0 else ':orange[due today]' if days == 0 else
            f':orange[{days} day{"s" * (days != 1)} left]' if days <= 3 else f'{days} days left')


def to_ts(d, t=None):
    return int(datetime.combine(d, t or END_OF_DAY, tzinfo=db.KL).timestamp()) if d else None


def from_ts(ts):
    """-> (date, time or None for the end-of-day default)."""
    if not ts:
        return None, None
    d = datetime.fromtimestamp(ts, db.KL)
    return d.date(), (None if (d.hour, d.minute) == (23, 59) else d.time().replace(second=0))


def people_map():
    return {p['id']: p for p in tasks.people(include_inactive=True)}


def pic_select(label, current, key):
    active = tasks.people()
    opts = [None] + [p['id'] for p in active] + ([current] if current and current not in {p['id'] for p in active} else [])
    names = people_map()
    return st.selectbox(label, opts, index=opts.index(current) if current in opts else 0, key=key,
                        format_func=lambda i: '— nobody —' if i is None else names[i]['name'],
                        help='Add people on the People page.')


def date_time_inputs(label, ts, key, with_time=True):
    d0, t0 = from_ts(ts)
    c1, c2 = st.columns([3, 2]) if with_time else (st.container(), None)
    d = c1.date_input(label, value=d0, key=key + 'd', format='DD/MM/YYYY')
    t = c2.time_input('Time (optional)', value=t0, key=key + 't', step=900) if with_time else None
    return to_ts(d, t)


# ---- dialogs ----
@st.dialog('Task', width='large')
def task_dialog(tid):
    t = tasks.task(tid)
    if not t:
        st.warning('This task was deleted.')
        return
    projs = tasks.projects()
    title = st.text_input('Title', t['title'], key=f'td_title{tid}')
    notes = st.text_area('Notes', t['notes'] or '', key=f'td_notes{tid}', height=110, placeholder='Details, links, checklist…')
    c1, c2 = st.columns(2)
    with c1:
        pic = pic_select('PIC (person in charge)', t['pic_id'], f'td_pic{tid}')
    with c2:
        pid = st.selectbox('Project', [p['id'] for p in projs], key=f'td_proj{tid}',
                           index=next((i for i, p in enumerate(projs) if p['id'] == t['project_id']), 0),
                           format_func=lambda i: next(p['name'] for p in projs if p['id'] == i))
    ls = tasks.lists(pid)
    if pid == t['project_id']:
        lid = st.selectbox('List', [l['id'] for l in ls], index=[l['id'] for l in ls].index(t['list_id']), key=f'td_list{tid}',
                           format_func=lambda i: next(l['name'] for l in ls if l['id'] == i))
    else:
        lid = None
        st.caption(f"Moves to the first list of that project: **{esc(ls[0]['name'])}**.")
    due = date_time_inputs('Due date', t['due_ts'], f'td_due{tid}')
    meta = f"Created {db.fmt_kl(t['created_at'])}" + (f" by {t['created_by']}" if t['created_by'] else '')
    st.caption(meta + (f" · done {db.fmt_kl(t['done_at'])}" if t['done_at'] else ''))
    b1, b2, b3 = st.columns([2, 2, 1.4])
    if b1.button('Save', type='primary', width='stretch', disabled=not title.strip()):
        fields = dict(title=title.strip(), notes=notes.strip() or None, pic_id=pic, due_ts=due)
        fields.update(project_id=pid) if pid != t['project_id'] else fields.update(list_id=lid)
        tasks.update_task(tid, **fields)
        st.rerun()
    if not t['done_at'] and b2.button('✓ Mark done', width='stretch'):
        tasks.complete_task(tid)
        st.toast(f"Done: {t['title']}")
        st.rerun()
    with b3.popover('Delete', width='stretch'):
        st.write('Delete this task for good?')
        if st.button('Yes, delete', type='primary', key=f'td_del{tid}'):
            tasks.delete_task(tid)
            st.rerun()


@st.dialog('Project', width='large')
def project_dialog(pid=None):
    p = tasks.project(pid) if pid else {}
    name = st.text_input('Project / goal name', p.get('name', ''), key=f'pd_name{pid}', placeholder='e.g. Launch online shop')
    c1, c2 = st.columns(2)
    names = list(tasks.COLORS)
    with c1:
        color = st.selectbox('Colour', names, key=f'pd_color{pid}',
                             index=next((i for i, n in enumerate(names) if tasks.COLORS[n] == p.get('color')), 0))
        st.html(f'<div style="height:6px;border-radius:3px;background:{tasks.COLORS[color]}"></div>')
    with c2:
        pic = pic_select('PIC (owner)', p.get('pic_id'), f'pd_pic{pid}')
    deadline = date_time_inputs('Deadline (optional)', p.get('deadline_ts'), f'pd_dl{pid}', with_time=False)
    notes = st.text_area('Goal / notes', p.get('notes') or '', key=f'pd_notes{pid}', height=80)
    rows = None
    if pid:
        st.markdown('**Lists (columns)**')
        st.caption('Rename, add (last row) or delete lists. Tick "Done" for lists that mean finished. '
                   'Reorder by dragging a list header on the board. Cards in a deleted list move to the first list.')
        cur = tasks.lists(pid)
        edited = st.data_editor([{'id': l['id'], 'List': l['name'], 'Done': bool(l['is_done'])} for l in cur],
                                key=f'pd_lists{pid}', num_rows='dynamic', hide_index=True, width='stretch',
                                column_config={'id': None, 'List': st.column_config.TextColumn(required=True),
                                               'Done': st.column_config.CheckboxColumn(width='small', default=False)})
        rows = [{'id': r.get('id'), 'name': r.get('List'), 'is_done': r.get('Done')} for r in edited]
    else:
        st.caption('Starts with To do · Doing · Done; you can rename or add lists afterwards.')
    b1, b2 = st.columns([3, 1])
    if b1.button('Save' if pid else 'Create project', type='primary', width='stretch', disabled=not name.strip()):
        fields = dict(name=name.strip(), color=tasks.COLORS[color], deadline_ts=deadline, pic_id=pic,
                      notes=notes.strip() or None)
        if pid:
            err = tasks.save_lists(pid, rows)
            if err:
                st.error(err)
                return
            tasks.update_project(pid, **fields)
        else:
            st.session_state.goto_proj = tasks.create_project(**fields)
        st.rerun()
    if pid and b2.button('Archive', width='stretch', help='Hide it from the board; restore any time from the overview.'):
        tasks.update_project(pid, archived=1)
        st.session_state.goto_proj = 0
        st.rerun()


# ---- board events (run before the page script, so the board redraws with fresh data) ----
def on_board_event(key, pid):
    ev = (st.session_state.get(key) or {}).get('event')
    if not ev:
        return
    kind = ev.get('type')
    if kind == 'move':
        tasks.move_task(int(ev['task']), int(ev['list']), ev.get('before'), ev.get('after'))
    elif kind == 'reorder':
        tasks.reorder_lists(pid, ev['lists'])
    elif kind == 'add' and ev.get('title', '').strip():
        tasks.add_task(pid, int(ev['list']), ev['title'][:300], by='web')
    elif kind == 'addlist' and ev.get('name', '').strip():
        tasks.add_list(pid, ev['name'][:80])
    elif kind == 'open':
        st.session_state.edit_task = int(ev['task'])


def pick_row(key):
    rows = st.session_state[key].selection.rows
    if rows:
        st.session_state.edit_task = st.session_state.open_ids[rows[0]]
    st.session_state.ot_n = st.session_state.get('ot_n', 0) + 1  # new key = cleared selection, so closing doesn't reopen


# ---- views ----
def overview(pics, now):
    projs, stats, names = tasks.projects(), tasks.stats(now), people_map()
    if not projs:
        st.info('No projects yet. Create one for each goal; each gets its own board of lists and cards.')
    for i in range(0, len(projs), 3):
        for col, p in zip(st.columns(3), projs[i:i + 3]):
            s = stats.get(p['id'], {'total': 0, 'done': 0, 'overdue': 0, 'next_due': None})
            with col.container(border=True):
                st.html(f"<div style='height:5px;border-radius:3px;background:{p['color'] or '#b0384b'}'></div>")
                st.markdown(f"#### {esc(p['name'])}")
                bits = []
                if p['pic_id'] in names:
                    bits.append(f"👤 {esc(names[p['pic_id']]['name'])}")
                if p['deadline_ts']:
                    bits.append(f"🎯 {due_label(p['deadline_ts'], now)} · {deadline_text(p['deadline_ts'], now)}")
                st.markdown('  \n'.join(bits) or ':gray[No owner or deadline]')
                st.progress(s['done'] / s['total'] if s['total'] else 0.0,
                            text=f"{s['done']}/{s['total']} done" + (f" · :red[{s['overdue']} overdue]" if s['overdue'] else ''))
                if st.button('Open board', key=f"open{p['id']}", width='stretch'):
                    st.session_state.goto_proj = p['id']
                    st.rerun()

    st.subheader('Open tasks' + (' (filtered)' if pics else ''))
    rows = tasks.open_tasks(set(pics) if pics else None)
    if not rows:
        st.caption('Nothing open. 🎉')
    else:
        def when(r):
            if not r['due_ts']:
                return '5 · No date'
            days = (datetime.fromtimestamp(r['due_ts'], db.KL).date() - datetime.fromtimestamp(now, db.KL).date()).days
            return ('1 · Overdue' if r['due_ts'] < now else '2 · Today' if days == 0 else
                    '3 · Next 7 days' if days <= 7 else '4 · Later')
        ordered = sorted(rows, key=lambda r: (when(r), r['due_ts'] or 0))
        st.session_state.open_ids = [r['id'] for r in ordered]
        key = f"open_tasks{st.session_state.get('ot_n', 0)}"
        st.dataframe(
            [{'When': when(r)[4:], 'Due': due_label(r['due_ts'], now) if r['due_ts'] else '', 'Task': r['title'],
              'Project': r['project'], 'List': r['list'], 'PIC': names[r['pic_id']]['name'] if r['pic_id'] in names else ''}
             for r in ordered],
            hide_index=True, width='stretch', on_select=lambda: pick_row(key), selection_mode='single-row', key=key)
        st.caption('Select a row to open the task.')

    archived = tasks.projects(archived=True)
    if archived:
        with st.expander(f'Archived projects ({len(archived)})'):
            for p in archived:
                c1, c2, c3 = st.columns([4, 1.3, 1.3], vertical_alignment='center')
                c1.write(p['name'])
                if c2.button('Restore', key=f"unarch{p['id']}"):
                    tasks.update_project(p['id'], archived=0)
                    st.rerun()
                with c3.popover('Delete'):
                    st.write(f"Delete **{esc(p['name'])}** and all its tasks for good?")
                    if st.button('Yes, delete', type='primary', key=f"del{p['id']}"):
                        tasks.delete_project(p['id'])
                        st.rerun()


def project_board(p, pics, now):
    names, stats = people_map(), tasks.stats(now).get(p['id'], {'total': 0, 'done': 0, 'overdue': 0})
    bits = [f"**{stats['done']}/{stats['total']} done**"] + ([f":red[{stats['overdue']} overdue]"] if stats['overdue'] else [])
    if p['pic_id'] in names:
        bits.append(f"👤 {esc(names[p['pic_id']]['name'])}")
    if p['deadline_ts']:
        bits.append(f"🎯 {due_label(p['deadline_ts'], now)} ({deadline_text(p['deadline_ts'], now)})")
    st.markdown(' · '.join(bits))
    if p['notes']:
        st.caption(esc(p['notes']))
    done_lists = {l['id'] for l in tasks.lists(p['id']) if l['is_done']}
    by_list = {}
    for t in tasks.project_tasks(p['id']):
        if pics and t['pic_id'] not in pics:
            continue
        pic = names.get(t['pic_id'])
        by_list.setdefault(t['list_id'], []).append({
            'id': t['id'], 'title': t['title'], 'notes': bool(t['notes']), 'done': t['list_id'] in done_lists,
            'due': due_label(t['due_ts'], now) if t['due_ts'] else '',
            'due_state': due_state(t['due_ts'], t['list_id'] in done_lists, now) if t['due_ts'] else '',
            'pic': pic['name'] if pic else '', 'initials': initials(pic['name']) if pic else '',
            'pic_color': avatar_color(pic['name']) if pic else ''})
    key = f"board{p['id']}"
    board_ui.board({'project': p['id'], 'color': p['color'] or '#b0384b',
           'lists': [{'id': l['id'], 'name': l['name'], 'done': bool(l['is_done']), 'tasks': by_list.get(l['id'], [])}
                     for l in tasks.lists(p['id'])]},
          key=key, on_event=lambda: on_board_event(key, p['id']))
    st.caption('Drag cards between lists, or drag a list by its header. Click a card to edit it. '
               'On a phone, press and hold a card briefly before dragging.')


def page_tasks():
    now = time.time()
    projs = tasks.projects()
    ids = [p['id'] for p in projs]
    if 'proj' not in st.session_state and st.query_params.get('p', '').isdigit():  # bookmark / page refresh
        st.session_state.goto_proj = int(st.query_params['p'])
    if 'goto_proj' in st.session_state:  # set by buttons/dialogs; the picker can't be changed after it's drawn
        st.session_state.proj = st.session_state.pop('goto_proj')
    if st.session_state.get('proj') not in ids:
        st.session_state.proj = 0  # 0 = all projects (a None option would show as an empty picker)
    c1, c2, c3 = st.columns([3, 1.2, 1.2], vertical_alignment='bottom')
    pid = c1.selectbox('Project', [0] + ids, key='proj',
                       format_func=lambda i: '📋 All projects' if not i else next(p['name'] for p in projs if p['id'] == i))
    if pid:
        st.query_params['p'] = str(pid)
    else:
        st.query_params.pop('p', None)
    if c2.button('＋ New project', width='stretch'):
        project_dialog()
    if pid and c3.button('Edit project', width='stretch', icon=':material/edit:'):
        project_dialog(pid)
    people = tasks.people()
    pics = st.pills('Filter by PIC', [p['id'] for p in people], selection_mode='multi', key='pic_filter',
                    format_func=lambda i: next(p['name'] for p in people if p['id'] == i)) if people else []
    if pid:
        project_board(next(p for p in projs if p['id'] == pid), set(pics), now)
    else:
        overview(pics, now)
    tid = st.session_state.pop('edit_task', None)
    if tid:
        task_dialog(tid)


def page_people():
    st.subheader('People')
    st.caption('The people who can be PIC (person in charge) of tasks and projects. The Telegram username is optional; '
               'it will be used to @mention people in task reminders.')
    open_count = {}
    for t in tasks.open_tasks():
        open_count[t['pic_id']] = open_count.get(t['pic_id'], 0) + 1
    rows = [{'id': p['id'], 'Name': p['name'], 'Telegram username': p['tg_user'] or '',
             'Open tasks': open_count.get(p['id'], 0)} for p in tasks.people()]
    with st.form('people'):
        edited = st.data_editor(rows or [{'id': None, 'Name': '', 'Telegram username': '', 'Open tasks': 0}],
                                num_rows='dynamic', hide_index=True, width='stretch', key='people_editor',
                                column_config={'id': None, 'Name': st.column_config.TextColumn(required=True),
                                               'Telegram username': st.column_config.TextColumn(help='e.g. @sam, optional'),
                                               'Open tasks': st.column_config.NumberColumn(disabled=True, width='small')})
        if st.form_submit_button('Save people', type='primary'):
            names = [r['Name'].strip().lower() for r in edited if (r.get('Name') or '').strip()]
            if len(names) != len(set(names)):
                st.error('Two people have the same name; make them distinct so they can be told apart.')
            else:
                tasks.save_people([{'id': r.get('id'), 'name': r.get('Name'), 'tg_user': r.get('Telegram username')}
                                   for r in edited])
                st.toast('People saved. Removed people stay on their old tasks but can no longer be picked.')
                st.rerun()
