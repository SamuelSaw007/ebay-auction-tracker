"""Task board data (Trello-style): projects, each with two lists (To do, Done), holding ordered tasks.
A task is "done" when it sits in the list marked is_done. Used by the web app (webapi.py) and (later) the bot."""
import time
import db

DEFAULT_LISTS = (('To do', 0), ('Done', 1))
COLORS = {'Maroon': '#b0384b', 'Coral': '#dc6a5c', 'Amber': '#d99a2b', 'Green': '#3f9e6e', 'Teal': '#2f8f9d',
          'Blue': '#4a74c9', 'Violet': '#8460c4', 'Grey': '#8a7f84'}


# ---- people (PICs) ----
def people(include_inactive=False):
    return db.q('SELECT * FROM people' + ('' if include_inactive else ' WHERE active=1') + ' ORDER BY name')


def save_people(rows):
    """rows: [{'id': id or None, 'name', 'tg_user'}] = the full active list. Missing ids are deactivated, not
    deleted, so old tasks keep their PIC name."""
    with db.tx() as run:
        keep = set()
        for r in rows:
            name = (r.get('name') or '').strip()
            if not name:
                continue
            tg = (r.get('tg_user') or '').strip().lstrip('@') or None
            if r.get('id'):
                run('UPDATE people SET name=?, tg_user=?, active=1 WHERE id=?', (name, tg, r['id']))
                keep.add(r['id'])
            else:
                keep.add(run('INSERT INTO people(name, tg_user) VALUES(?, ?) RETURNING id', (name, tg))[0]['id'])
        for p in run('SELECT id FROM people WHERE active=1'):
            if p['id'] not in keep:
                run('UPDATE people SET active=0 WHERE id=?', (p['id'],))


# ---- projects ----
def projects(archived=False):
    return db.q('SELECT * FROM projects WHERE archived=? ORDER BY position, id', (int(archived),))


def project(pid):
    r = db.q('SELECT * FROM projects WHERE id=?', (pid,))
    return r[0] if r else None


def create_project(name, color=None, deadline_ts=None, pics=None, notes=None, now=None):
    with db.tx() as run:
        pos = run('SELECT COALESCE(MAX(position), 0) + 1 AS p FROM projects')[0]['p']
        pid = run('INSERT INTO projects(name, color, deadline_ts, pics, notes, position, created_at)'
                  ' VALUES(?, ?, ?, ?, ?, ?, ?) RETURNING id',
                  (name.strip(), color, deadline_ts, pics, notes, pos, int(now or time.time())))[0]['id']
        for i, (n, done) in enumerate(DEFAULT_LISTS):
            run('INSERT INTO lists(project_id, name, position, is_done) VALUES(?, ?, ?, ?)', (pid, n, i, done))
    return pid


def update_project(pid, **fields):
    """fields among name, color, deadline_ts, pics, notes, archived."""
    cols = [c for c in fields if c in ('name', 'color', 'deadline_ts', 'pics', 'notes', 'archived')]
    if cols:
        db.q(f"UPDATE projects SET {', '.join(c + '=?' for c in cols)} WHERE id=?", (*[fields[c] for c in cols], pid))


def delete_project(pid):
    with db.tx() as run:
        for t in ('tasks', 'lists'):
            run(f'DELETE FROM {t} WHERE project_id=?', (pid,))
        run('DELETE FROM projects WHERE id=?', (pid,))


# ---- lists (columns) ----
def lists(pid):
    return db.q('SELECT * FROM lists WHERE project_id=? ORDER BY position, id', (pid,))


def snapshot():
    """Everything the web board needs, in one transaction (one DB round trip set)."""
    with db.tx() as run:
        return {'people': run('SELECT * FROM people ORDER BY name'),
                'projects': run('SELECT * FROM projects ORDER BY position, id'),
                'lists': run('SELECT * FROM lists ORDER BY position, id'),
                'tasks': run('SELECT * FROM tasks ORDER BY position, id')}


def reorder_projects(ids):
    with db.tx() as run:
        for i, pid in enumerate(ids):
            run('UPDATE projects SET position=? WHERE id=?', (i, int(pid)))


def pic_list(pics):
    """PICs are stored as comma-separated people ids ("3,5"); one task or project can have several."""
    return [int(i) for i in (pics or '').split(',') if i]


def two_lists(run):
    """Every project has exactly To do + Done (the user wants just those two statuses). Cards in any other list
    join To do or Done by that list's done flag. Idempotent; run from db.init."""
    for p in run('SELECT id FROM projects'):
        ls = run('SELECT id, is_done FROM lists WHERE project_id=? ORDER BY position, id', (p['id'],))
        for name, flag in DEFAULT_LISTS:
            mine = [l['id'] for l in ls if l['is_done'] == flag]
            lid = mine[0] if mine else run('INSERT INTO lists(project_id, name, position, is_done) VALUES(?, ?, ?, ?)'
                                           ' RETURNING id', (p['id'], name, flag, flag))[0]['id']
            run('UPDATE lists SET name=?, position=? WHERE id=?', (name, flag, lid))
            for other in mine[1:]:
                run('UPDATE tasks SET list_id=? WHERE list_id=?', (lid, other))
                run('DELETE FROM lists WHERE id=?', (other,))


def _sync_done(run, pid, now=None):
    """done_at follows the list: set when a task lands in a done list, cleared when it leaves."""
    now = int(now or time.time())
    run('UPDATE tasks SET done_at=? WHERE project_id=? AND done_at IS NULL'
        ' AND list_id IN (SELECT id FROM lists WHERE is_done=1)', (now, pid))
    run('UPDATE tasks SET done_at=NULL WHERE project_id=? AND done_at IS NOT NULL'
        ' AND list_id IN (SELECT id FROM lists WHERE is_done=0)', (pid,))


# ---- tasks ----
def task(tid):
    r = db.q('SELECT * FROM tasks WHERE id=?', (tid,))
    return r[0] if r else None


def add_task(pid, list_id, title, by=None, pics=None, due_ts=None, notes=None, now=None):
    with db.tx() as run:
        pos = run('SELECT COALESCE(MAX(position), 0) + 1 AS p FROM tasks WHERE list_id=?', (list_id,))[0]['p']
        tid = run('INSERT INTO tasks(project_id, list_id, title, notes, pics, due_ts, position, created_at, created_by)'
                  ' VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id',
                  (pid, list_id, title.strip(), notes, pics, due_ts, pos, int(now or time.time()), by))[0]['id']
        _sync_done(run, pid, now)
    return tid


def update_task(tid, now=None, **fields):
    """fields among title, notes, pics, due_ts, urgency, list_id, project_id. Changing list/project puts it at the end."""
    t = task(tid)
    cols = [c for c in fields if c in ('title', 'notes', 'pics', 'due_ts', 'urgency', 'list_id', 'project_id')]
    if not t or not cols:
        return
    with db.tx() as run:
        if fields.get('project_id', t['project_id']) != t['project_id'] and 'list_id' not in fields:
            fields['list_id'] = run('SELECT id FROM lists WHERE project_id=? ORDER BY position, id LIMIT 1',
                                    (fields['project_id'],))[0]['id']
            cols.append('list_id')
        if fields.get('list_id', t['list_id']) != t['list_id']:
            fields['position'] = run('SELECT COALESCE(MAX(position), 0) + 1 AS p FROM tasks WHERE list_id=?',
                                     (fields['list_id'],))[0]['p']
            cols.append('position')
        run(f"UPDATE tasks SET {', '.join(c + '=?' for c in cols)} WHERE id=?", (*[fields[c] for c in cols], tid))
        for pid in {t['project_id'], fields.get('project_id', t['project_id'])}:
            _sync_done(run, pid, now)


def move_task(tid, list_id, before_id=None, after_id=None, now=None):
    """Drop a task into list_id between two neighbours (as displayed, maybe filtered). Uses a position halfway
    between them, so hidden (filtered-out) cards keep their places."""
    with db.tx() as run:
        pos = {r['id']: r['position'] for r in run('SELECT id, position FROM tasks WHERE list_id=?', (list_id,))}
        a, b = pos.get(before_id), pos.get(after_id)  # a: card above, b: card below
        new = (a + b) / 2 if a is not None and b is not None else a + 1 if a is not None else b - 1 if b is not None else 0
        pid = run('UPDATE tasks SET list_id=?, position=? WHERE id=? RETURNING project_id', (list_id, new, tid))[0]['project_id']
        _sync_done(run, pid, now)


def complete_task(tid, now=None):
    """Move to the project's Done list."""
    t = task(tid)
    update_task(tid, now=now, list_id=next(l['id'] for l in lists(t['project_id']) if l['is_done']))


def delete_task(tid):
    db.q('DELETE FROM tasks WHERE id=?', (tid,))


def project_tasks(pid):
    return db.q('SELECT t.*, l.is_done FROM tasks t JOIN lists l ON l.id=t.list_id WHERE t.project_id=?'
                ' ORDER BY t.position, t.id', (pid,))


def open_tasks(pic_ids=None):
    """Not-done tasks across active projects, soonest due first (no due date last)."""
    rows = db.q('SELECT t.*, p.name AS project, p.color AS color, l.name AS list FROM tasks t'
                ' JOIN lists l ON l.id=t.list_id JOIN projects p ON p.id=t.project_id'
                ' WHERE l.is_done=0 AND p.archived=0 ORDER BY t.due_ts IS NULL, t.due_ts, t.id')
    return [r for r in rows if not pic_ids or set(pic_ids) & set(pic_list(r['pics']))]


def stats(now=None):
    """{project_id: {'total', 'done', 'overdue', 'next_due'}} for the overview cards."""
    now = now or time.time()
    out = {}
    for r in db.q('SELECT t.project_id, t.due_ts, l.is_done FROM tasks t JOIN lists l ON l.id=t.list_id'):
        s = out.setdefault(r['project_id'], {'total': 0, 'done': 0, 'overdue': 0, 'next_due': None})
        s['total'] += 1
        if r['is_done']:
            s['done'] += 1
        elif r['due_ts']:
            if r['due_ts'] < now:
                s['overdue'] += 1
            elif s['next_due'] is None or r['due_ts'] < s['next_due']:
                s['next_due'] = r['due_ts']
    return out
