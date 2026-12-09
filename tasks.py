"""Task board data (Trello-style): projects, each with its own ordered lists (columns), holding ordered tasks.
A task is "done" when it sits in a list marked is_done. Used by the web app (webapi.py) and (later) the bot."""
import time
import db

DEFAULT_LISTS = (('To do', 0), ('Doing', 0), ('Done', 1))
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


def create_project(name, color=None, deadline_ts=None, pic_id=None, notes=None, now=None):
    with db.tx() as run:
        pos = run('SELECT COALESCE(MAX(position), 0) + 1 AS p FROM projects')[0]['p']
        pid = run('INSERT INTO projects(name, color, deadline_ts, pic_id, notes, position, created_at)'
                  ' VALUES(?, ?, ?, ?, ?, ?, ?) RETURNING id',
                  (name.strip(), color, deadline_ts, pic_id, notes, pos, int(now or time.time())))[0]['id']
        for i, (n, done) in enumerate(DEFAULT_LISTS):
            run('INSERT INTO lists(project_id, name, position, is_done) VALUES(?, ?, ?, ?)', (pid, n, i, done))
    return pid


def update_project(pid, **fields):
    """fields among name, color, deadline_ts, pic_id, notes, archived."""
    cols = [c for c in fields if c in ('name', 'color', 'deadline_ts', 'pic_id', 'notes', 'archived')]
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


def save_lists(pid, rows):
    """rows: [{'id': id or None, 'name', 'is_done'}] in display order = the project's full set of lists.
    Tasks in a removed list move to the first remaining list. Returns an error string, or None."""
    rows = [r for r in rows if (r.get('name') or '').strip()]
    if not rows:
        return 'A project needs at least one list.'
    with db.tx() as run:
        ids = []
        for i, r in enumerate(rows):
            vals = (r['name'].strip(), i, int(bool(r.get('is_done'))))
            if r.get('id'):
                run('UPDATE lists SET name=?, position=?, is_done=? WHERE id=? AND project_id=?', (*vals, r['id'], pid))
                ids.append(r['id'])
            else:
                ids.append(run('INSERT INTO lists(project_id, name, position, is_done) VALUES(?, ?, ?, ?) RETURNING id',
                               (pid, *vals))[0]['id'])
        gone = [l['id'] for l in run('SELECT id FROM lists WHERE project_id=?', (pid,)) if l['id'] not in ids]
        for lid in gone:
            run('UPDATE tasks SET list_id=? WHERE list_id=?', (ids[0], lid))
            run('DELETE FROM lists WHERE id=?', (lid,))
        _sync_done(run, pid)


def add_list(pid, name):
    with db.tx() as run:
        pos = run('SELECT COALESCE(MAX(position), 0) + 1 AS p FROM lists WHERE project_id=?', (pid,))[0]['p']
        return run('INSERT INTO lists(project_id, name, position) VALUES(?, ?, ?) RETURNING id', (pid, name.strip(), pos))[0]['id']


def update_list(lid, name=None, is_done=None):
    with db.tx() as run:
        r = run('UPDATE lists SET name=COALESCE(?, name), is_done=COALESCE(?, is_done) WHERE id=? RETURNING project_id',
                (name.strip() if name else None, None if is_done is None else int(bool(is_done)), lid))
        if r:
            _sync_done(run, r[0]['project_id'])


def delete_list(lid):
    """Cards move to the project's first other list. Refuses to delete the last list."""
    with db.tx() as run:
        l = run('SELECT project_id FROM lists WHERE id=?', (lid,))
        if not l:
            return
        rest = run('SELECT id FROM lists WHERE project_id=? AND id<>? ORDER BY position, id', (l[0]['project_id'], lid))
        if not rest:
            return 'A project needs at least one list.'
        run('UPDATE tasks SET list_id=? WHERE list_id=?', (rest[0]['id'], lid))
        run('DELETE FROM lists WHERE id=?', (lid,))
        _sync_done(run, l[0]['project_id'])


def snapshot():
    """Everything the web board needs, in one transaction (one DB round trip set)."""
    with db.tx() as run:
        return {'people': run('SELECT * FROM people ORDER BY name'),
                'projects': run('SELECT * FROM projects ORDER BY position, id'),
                'lists': run('SELECT * FROM lists ORDER BY position, id'),
                'tasks': run('SELECT * FROM tasks ORDER BY position, id')}


def reorder_lists(pid, ids):
    with db.tx() as run:
        for i, lid in enumerate(ids):
            run('UPDATE lists SET position=? WHERE id=? AND project_id=?', (i, int(lid), pid))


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


def add_task(pid, list_id, title, by=None, pic_id=None, due_ts=None, notes=None, now=None):
    with db.tx() as run:
        pos = run('SELECT COALESCE(MAX(position), 0) + 1 AS p FROM tasks WHERE list_id=?', (list_id,))[0]['p']
        tid = run('INSERT INTO tasks(project_id, list_id, title, notes, pic_id, due_ts, position, created_at, created_by)'
                  ' VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id',
                  (pid, list_id, title.strip(), notes, pic_id, due_ts, pos, int(now or time.time()), by))[0]['id']
        _sync_done(run, pid, now)
    return tid


def update_task(tid, now=None, **fields):
    """fields among title, notes, pic_id, due_ts, list_id, project_id. Changing list/project puts it at the end."""
    t = task(tid)
    cols = [c for c in fields if c in ('title', 'notes', 'pic_id', 'due_ts', 'list_id', 'project_id')]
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
    """Move to the project's first done list (adds a Done list if the project has none)."""
    t = task(tid)
    done = [l for l in lists(t['project_id']) if l['is_done']]
    lid = done[0]['id'] if done else None
    if lid is None:
        lid = add_list(t['project_id'], 'Done')
        db.q('UPDATE lists SET is_done=1 WHERE id=?', (lid,))
    update_task(tid, now=now, list_id=lid)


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
    return [r for r in rows if not pic_ids or r['pic_id'] in pic_ids]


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
