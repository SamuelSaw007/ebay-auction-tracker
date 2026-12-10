// Shapes Tasks: Trello-style boards. Every change is applied to the screen at once (optimistic) and saved in the
// background through a strict queue; each save returns the full fresh state, which replaces ours when the queue is idle.
const COLORS = { Maroon: '#b0384b', Coral: '#dc6a5c', Amber: '#d99a2b', Green: '#3f9e6e', Teal: '#2f8f9d',
                 Blue: '#4a74c9', Violet: '#8460c4', Grey: '#8a7f84' };
const AVATAR = ['#b0384b', '#4a74c9', '#3f9e6e', '#8460c4', '#d99a2b', '#2f8f9d', '#dc6a5c', '#6d8a3a'];
const URGENCY = ['', 'Low', 'Medium', 'High'];  // tasks.urgency 0..3
const MYT = 8 * 3600;  // Kuala Lumpur, no DST
const POLL_MS = 20000;

let S = { people: [], projects: [], lists: [], tasks: [] };
let token = store('get', 'tasks_token');
let pics = new Set(JSON.parse(store('get', 'tasks_pics') || '[]'));
let composer = null;          // {listId, text}: open quick-add box survives re-renders
let dragging = false, dirty = false;
let pending = 0, failed = false, tempSeq = -1;
const idMap = new Map();      // temp (negative) id -> real id once the server created it
let queue = Promise.resolve();
let SortableP = null;
let sortables = [];

const $ = (sel, el = document) => el.querySelector(sel);
const app = $('#app');

// ---------- utilities ----------
function store(op, k, v) {
  try { return op === 'get' ? localStorage.getItem(k) : op === 'del' ? localStorage.removeItem(k) : localStorage.setItem(k, v); }
  catch { return null; }
}
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const real = id => (id < 0 && idMap.has(id)) ? idMap.get(id) : id;
const byId = (arr, id) => arr.find(x => x.id === real(id));
const person = id => byId(S.people, id);
const project = id => byId(S.projects, id);
const listsOf = pid => S.lists.filter(l => l.project_id === real(pid)).sort((a, b) => a.position - b.position || a.id - b.id);
const tasksOf = lid => S.tasks.filter(t => t.list_id === real(lid)).sort((a, b) => a.position - b.position || a.id - b.id);
const isDoneList = lid => !!byId(S.lists, lid)?.is_done;
const now = () => Date.now() / 1000;
function initials(name) {
  const p = String(name).trim().split(/\s+/);
  return ((p[0]?.[0] || '?') + (p.length > 1 ? p[p.length - 1][0] : (p[0]?.[1] || ''))).toUpperCase();
}
function avatarColor(name) {
  let h = 0; for (const c of name) h = (h * 31 + c.charCodeAt(0)) >>> 0;
  return AVATAR[h % AVATAR.length];
}
const picIds = x => x?.pics ? String(x.pics).split(',').map(Number) : [];  // several PICs, stored as "3,5"
const avatars = x => { const ps = picIds(x).map(person).filter(Boolean); return ps.length ? `<span class="avs">${ps.map(avatar).join('')}</span>` : ''; };
const picNames = x => picIds(x).map(person).filter(Boolean).map(p => p.name).join(', ');
function peoplePicker(selected) {  // toggle chips; read back with pickedPeople()
  const ppl = S.people.filter(x => x.active || selected.includes(x.id));
  return ppl.length ? `<div class="picks">${ppl.map(x => { const on = selected.includes(x.id);
    return `<button type="button" class="chip small ${on ? 'on' : ''}" data-person="${x.id}" aria-pressed="${on}">${esc(x.name)}</button>`; }).join('')}</div>`
    : '<p class="small">No people yet: add them with the People button.</p>';
}
const pickedPeople = el => [...el.querySelectorAll('[data-person].on')].map(b => +b.dataset.person);
function wirePicker(el, onChange) {
  el.querySelectorAll('[data-person]').forEach(b => b.onclick = () => {
    b.classList.toggle('on'); b.setAttribute('aria-pressed', b.classList.contains('on'));
    onChange?.(pickedPeople(el));
  });
}
const avatar = p => p ? `<span class="av" style="background:${avatarColor(p.name)}" title="PIC: ${esc(p.name)}">${esc(initials(p.name))}</span>` : '';

// MYT date helpers (the board always shows Kuala Lumpur time, whatever the device's timezone)
function mytParts(ts) { const d = new Date((ts + MYT) * 1000); return { y: d.getUTCFullYear(), m: d.getUTCMonth(), d: d.getUTCDate(), H: d.getUTCHours(), M: d.getUTCMinutes(), wd: d.getUTCDay() }; }
const dayNo = ts => Math.floor((ts + MYT) / 86400);
const pad = n => String(n).padStart(2, '0');
function toInputs(ts) {
  if (!ts) return { date: '', time: '' };
  const p = mytParts(ts);
  return { date: `${p.y}-${pad(p.m + 1)}-${pad(p.d)}`, time: (p.H === 23 && p.M === 59) ? '' : `${pad(p.H)}:${pad(p.M)}` };
}
// A typed year is "complete" from its first digit (0002-…), so only accept 2000+ before saving.
const badYear = date => !!date && +date.slice(0, 4) < 2000;
function fromInputs(date, time) {
  if (!date) return null;
  const [y, m, d] = date.split('-').map(Number), [H, M] = (time || '23:59').split(':').map(Number);
  return Date.UTC(y, m - 1, d, H, M) / 1000 - MYT;
}
const MON = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'], WD = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
function dueLabel(ts) {
  const p = mytParts(ts), days = dayNo(ts) - dayNo(now());
  const day = days === 0 ? 'Today' : days === 1 ? 'Tomorrow' : days === -1 ? 'Yesterday'
    : `${WD[p.wd]} ${p.d} ${MON[p.m]}` + (p.y !== mytParts(now()).y ? ` ${p.y}` : '');
  return day + ((p.H === 23 && p.M === 59) ? '' : ` ${pad(p.H)}:${pad(p.M)}`);
}
const dueState = (ts, done) => done ? 'done' : ts < now() ? 'overdue' : ts - now() < 48 * 3600 ? 'soon' : '';
function deadlineText(ts) {
  const days = dayNo(ts) - dayNo(now());
  return days < 0 ? `<span class="red">overdue by ${-days} day${days === -1 ? '' : 's'}</span>` : days === 0 ? '<span class="amber">due today</span>'
    : days <= 3 ? `<span class="amber">${days} day${days === 1 ? '' : 's'} left</span>` : `${days} days left`;
}

function toast(msg, err = false, action = null) {
  const el = document.createElement('div');
  el.className = 'toast' + (err ? ' err' : '');
  el.innerHTML = `<span>${esc(msg)}</span>` + (action ? `<button type="button">${esc(action.label)}</button>` : '');
  if (action) el.querySelector('button').onclick = () => { action.fn(); el.remove(); };
  $('#toasts').append(el);
  setTimeout(() => el.remove(), action ? 6000 : 3500);
}
function setSaving() {
  const el = $('#saving');
  if (!el) return;
  el.className = 'saving' + (failed ? ' err' : '');
  el.textContent = failed ? 'Not saved' : pending ? 'Saving…' : 'All saved';
}

// ---------- server ----------
async function api(op, args = {}, extra = {}) {
  let r;
  try {
    r = await fetch('/api/app', { method: 'POST', headers: { 'Content-Type': 'application/json' },
                                    body: JSON.stringify({ op, args, token, ...extra }) });
  } catch { throw new Error('No connection'); }
  const j = await r.json().catch(() => ({ error: `Server error (${r.status})` }));
  if (r.status === 401 && op !== 'login') { logout(j.error); throw new Error(j.error); }
  if (!r.ok) throw new Error(j.error || `Error ${r.status}`);
  return j;
}

function remap(v) {
  if (Array.isArray(v)) return v.map(remap);
  if (v && typeof v === 'object') return Object.fromEntries(Object.entries(v).map(([k, x]) => [k, remap(x)]));
  return typeof v === 'number' && v < 0 ? real(v) : v;
}

// Apply locally now, save in order in the background. `tempId` = the negative id given to a new item.
function mutate(op, args, apply, tempId = null) {
  apply?.();
  render();
  pending++; setSaving();
  queue = queue.then(async () => {
    try {
      const j = await api(op, remap(args));
      if (tempId !== null && j.id != null) idMap.set(tempId, j.id);
      failed = false;
      if (--pending === 0) { S = j.state; render(); }
    } catch (e) {
      pending--; failed = true;
      toast(`Couldn't save: ${e.message}. Showing the latest saved board.`, true);
      await load().catch(() => {});
    }
    setSaving();
  });
}

async function load() {
  const sec = route().sec;
  if (sec !== 'tasks') return loadEbay(sec);
  const j = await api('load');
  if (pending === 0) { S = j.state; failed = false; render(); setSaving(); }
}

function logout(msg) {
  token = null; store('del', 'tasks_token');
  renderLogin(msg && msg !== 'Please log in again.' ? msg : '');
}

// ---------- routing ----------
const SECTIONS = [['watch', 'Watchlist', '#/'], ['calendar', 'Calendar', '#/calendar'], ['tasks', 'Tasks', '#/tasks'], ['notes', 'Notes', '#/notes'],
                  ['alerts', 'Alerts', '#/alerts'], ['settings', 'Settings', '#/settings']];
function route() {
  const m = location.hash.match(/^#\/p\/(-?\d+)/);
  if (m) return { sec: 'tasks', pid: +m[1] };
  const sec = location.hash.slice(2);
  return { sec: SECTIONS.some(x => x[0] === sec) ? sec : 'watch', pid: null };
}
window.addEventListener('hashchange', () => { render(); if (route().sec !== 'tasks') loadEbay(route().sec).catch(() => {}); });

// ---------- rendering ----------
function render() {
  if (!token) return;
  if (dragging) { dirty = true; return; }  // never rebuild the DOM under a drag
  const { sec, pid } = route();
  const p = pid && project(pid);
  if (pid && !p) { location.hash = '#/tasks'; return; }
  const active = S.projects.filter(x => !x.archived).sort((a, b) => a.position - b.position || a.id - b.id);
  const peopleActive = S.people.filter(x => x.active);
  app.innerHTML = `
  <header class="top">
    <div class="bar">
      <span class="brand">SHAPES.</span>
      <nav class="tabs" aria-label="Sections">${SECTIONS.map(([k, n, h]) => `<a class="tab ${k === sec ? 'on' : ''}" href="${h}">${n}</a>`).join('')}</nav>
      <span class="spacer"></span>
      <span id="saving" class="saving"></span>
      ${sec === 'tasks' ? '<button class="btn" data-act="people" type="button">People</button>' : ''}
      <button class="iconbtn" data-act="topmenu" type="button" aria-label="More">⋯</button>
    </div>
    ${sec !== 'tasks' ? '' : `<nav class="chips" aria-label="Projects">
      <button class="chip ${!p ? 'on' : ''}" data-go="" type="button">📋 All projects</button>
      <span class="pchips">${active.map(x => `<button class="chip ${p && p.id === x.id ? 'on' : ''}" data-go="${x.id}" data-pid="${x.id}" type="button" title="Drag to reorder"><span class="dot" style="background:${esc(x.color || COLORS.Maroon)}"></span>${esc(x.name)}</button>`).join('')}</span>
      <button class="chip" data-act="newproject" type="button">＋ New project</button>
    </nav>
    ${peopleActive.length ? `<div class="filters"><span>PIC</span>
      ${peopleActive.map(x => `<button class="chip small ${pics.has(x.id) ? 'on' : ''}" data-pic="${x.id}" type="button">${esc(x.name)}</button>`).join('')}
      ${pics.size ? '<button class="chip small" data-pic="clear" type="button">✕ Clear</button>' : ''}</div>` : ''}`}
  </header>
  <main>${sec !== 'tasks' ? ebayHtml(sec) : p ? boardHtml(p) : overviewHtml()}</main>`;
  setSaving();
  if (sec !== 'tasks') return mountEbay(sec);
  mountChips();
  if (p) mountBoard(p);
}

const visible = t => !pics.size || picIds(t).some(id => pics.has(id));

function overviewHtml() {
  const active = S.projects.filter(x => !x.archived).sort((a, b) => a.position - b.position || a.id - b.id), archived = S.projects.filter(x => x.archived);
  const cards = active.map(p => {
    const ts = S.tasks.filter(t => t.project_id === p.id), done = ts.filter(t => isDoneList(t.list_id)).length;
    const overdue = ts.filter(t => !isDoneList(t.list_id) && t.due_ts && t.due_ts < now()).length;
    const owner = picNames(p);
    return `<button class="pcard" style="--c:${esc(p.color || COLORS.Maroon)}" data-go="${p.id}" type="button">
      <h3>${esc(p.name)}</h3>
      <div class="meta">${owner ? `<span>👤 ${esc(owner)}</span>` : ''}
        ${p.deadline_ts ? `<span>🎯 ${esc(dueLabel(p.deadline_ts))} · ${deadlineText(p.deadline_ts)}</span>` : ''}
        ${!owner && !p.deadline_ts ? '<span>No owner or deadline yet</span>' : ''}</div>
      <div class="prog"><i style="width:${ts.length ? 100 * done / ts.length : 0}%"></i></div>
      <div class="pfoot"><span>${done}/${ts.length} done</span>${overdue ? `<span class="red">${overdue} overdue</span>` : ''}</div>
    </button>`;
  }).join('');
  const open = S.tasks.filter(t => !isDoneList(t.list_id) && !project(t.project_id)?.archived && visible(t));
  const bucket = t => {
    if (!t.due_ts) return 4;
    const d = dayNo(t.due_ts) - dayNo(now());
    return t.due_ts < now() ? 0 : d === 0 ? 1 : d <= 7 ? 2 : 3;
  };
  const names = ['Overdue', 'Today', 'Next 7 days', 'Later', 'No date'];
  const groups = names.map((n, i) => {
    const rows = open.filter(t => bucket(t) === i).sort((a, b) => (b.urgency || 0) - (a.urgency || 0) || (a.due_ts || 0) - (b.due_ts || 0));
    if (!rows.length) return '';
    return `<div class="group"><h4>${n} · ${rows.length}</h4>${rows.map(t => {
      const p = project(t.project_id);
      return `<button class="trow" style="--c:${esc(p?.color || COLORS.Maroon)}" data-open="${t.id}" type="button">
        <span class="t"><b>${esc(t.title)}</b><small>${esc(p?.name)}</small></span>${urgBadge(t)}
        ${t.due_ts ? `<span class="due ${dueState(t.due_ts, false)}">📅 ${esc(dueLabel(t.due_ts))}</span>` : ''}${avatars(t)}</button>`;
    }).join('')}</div>`;
  }).join('');
  return `
    ${active.length ? `<div class="grid">${cards}</div>` :
      `<div class="empty">No projects yet.<br><br><button class="btn primary" data-act="newproject" type="button">Create your first project</button></div>`}
    <h2>Open tasks${pics.size ? ' (filtered)' : ''}</h2>
    ${groups || '<div class="empty">Nothing open. 🎉</div>'}
    ${archived.length ? `<h2>Archived projects</h2>${archived.map(p => `<button class="trow" style="--c:${esc(p.color || COLORS.Maroon)}" data-editproject="${p.id}" type="button"><span class="t"><b>${esc(p.name)}</b><small>Archived · tap to restore or delete</small></span></button>`).join('')}` : ''}`;
}

function boardHtml(p) {
  const ls = listsOf(p.id), all = S.tasks.filter(t => t.project_id === p.id);
  const done = all.filter(t => isDoneList(t.list_id)).length;
  const overdue = all.filter(t => !isDoneList(t.list_id) && t.due_ts && t.due_ts < now()).length;
  const owner = picNames(p);
  const info = [`<b>${done}/${all.length} done</b>`, overdue ? `<span class="red">${overdue} overdue</span>` : '',
    owner ? `👤 ${esc(owner)}` : '', p.deadline_ts ? `🎯 ${esc(dueLabel(p.deadline_ts))} (${deadlineText(p.deadline_ts)})` : ''].filter(Boolean).join(' · ');
  const cols = ls.map(l => {
    const ts = tasksOf(l.id).filter(visible);
    return `<section class="col ${l.is_done ? 'done' : ''}" data-list="${l.id}">
      <div class="chead"><span class="name">${l.is_done ? '✓ Done' : 'To do'}</span><span class="count">${ts.length}</span></div>
      <div class="cards" data-list="${l.id}">${ts.map(t => cardHtml(t, l.is_done)).join('')}</div>
      <div class="cfoot" data-foot="${l.id}"></div>
    </section>`;
  }).join('');
  return `<div class="bhead" style="--c:${esc(p.color || COLORS.Maroon)}">
      <div style="flex:1;min-width:220px"><h1>${esc(p.name)}</h1><div class="info">${info}</div>
        ${p.notes ? `<div class="notes">${esc(p.notes)}</div>` : ''}</div>
      <button class="btn" data-editproject="${p.id}" type="button">✎ Edit project</button>
    </div>
    <div class="cols" style="--c:${esc(p.color || COLORS.Maroon)}">${cols}</div>`;
}

const urgBadge = t => t.urgency ? `<span class="urg u${t.urgency}" title="Urgency: ${URGENCY[t.urgency]}">${URGENCY[t.urgency]}</span>` : '';

function cardHtml(t, done) {
  return `<button class="card ${done ? 'isdone' : ''} ${t.id < 0 ? 'temp' : ''}" data-open="${t.id}" data-id="${t.id}" type="button">
    <div class="title">${esc(t.title)}</div>
    <div class="cmeta">${done ? '' : urgBadge(t)}${t.due_ts ? `<span class="due ${dueState(t.due_ts, done)}">📅 ${esc(dueLabel(t.due_ts))}</span>` : ''}${t.notes ? '<span class="muted" title="Has notes">≡</span>' : ''}${avatars(t)}</div>
  </button>`;
}

// quick-add box per list
function renderFoot(foot) {
  const lid = +foot.dataset.foot;
  if (composer?.listId !== lid) {
    foot.innerHTML = '<button class="addcard" type="button">+ Add a card</button>';
    foot.firstChild.onclick = () => { composer = { listId: lid, text: '' }; render(); };
    return;
  }
  foot.innerHTML = `<div class="composer"><textarea rows="2" placeholder="Task title…" maxlength="300" aria-label="New task title"></textarea>
    <div class="row"><button class="btn primary" type="button">Add</button><button class="iconbtn" type="button" aria-label="Cancel">✕</button>
    <span class="hint">Enter to add · Esc to close</span></div></div>`;
  const ta = $('textarea', foot), [ok, x] = foot.querySelectorAll('button');
  ta.value = composer.text;
  ta.oninput = () => { composer.text = ta.value; };
  const submit = () => {
    const title = ta.value.trim();
    if (!title) return;
    composer.text = '';
    const l = byId(S.lists, lid), id = tempSeq--;
    const pos = Math.max(0, ...tasksOf(lid).map(t => t.position)) + 1;
    mutate('add_task', { project_id: l.project_id, list_id: lid, title }, () => S.tasks.push({
      id, project_id: l.project_id, list_id: lid, title, notes: null, pics: null, urgency: 0, due_ts: null, position: pos,
      created_at: now(), done_at: l.is_done ? now() : null }), id);
  };
  ok.onclick = submit;
  x.onclick = () => { composer = null; render(); };
  ta.onkeydown = e => {
    if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); submit(); }
    if (e.key === 'Escape') { composer = null; render(); }
  };
  if (document.querySelector('.overlay')) return;
  ta.focus();
  ta.setSelectionRange(ta.value.length, ta.value.length);
}

async function mountBoard(p) {
  document.querySelectorAll('[data-foot]').forEach(renderFoot);
  const Sortable = await sortableLib();
  const cols = $('.cols');
  if (!cols) return;
  for (const el of cols.querySelectorAll('.cards')) {
    sortables.push(Sortable.create(el, { ...DRAG, group: 'cards',
      onEnd: e => {
        dragging = false;
        if (e.from === e.to && e.oldIndex === e.newIndex) return endDrag();
        const id = +e.item.dataset.id, lid = +e.to.dataset.list;
        const prev = e.item.previousElementSibling, next = e.item.nextElementSibling;
        const before = prev ? +prev.dataset.id : null, after = next ? +next.dataset.id : null;
        mutate('move_task', { id, list_id: lid, before, after }, () => {
          const t = byId(S.tasks, id), a = before && byId(S.tasks, before)?.position, b = after && byId(S.tasks, after)?.position;
          t.list_id = real(lid);
          t.position = a != null && b != null ? (a + b) / 2 : a != null ? a + 1 : b != null ? b - 1 : 0;
          t.done_at = isDoneList(lid) ? (t.done_at || now()) : null;
        });
        dirty = false;
      } }));
  }
}

// forceFallback: pointer-driven dragging, the same on mouse and touch; press-and-hold on touch so swiping still scrolls
const DRAG = { animation: 150, delay: 170, delayOnTouchOnly: true, forceFallback: true, fallbackTolerance: 4,
               ghostClass: 'ghost', fallbackClass: 'dragging',
               onStart: () => { dragging = true; }, onUnchoose: () => setTimeout(endDrag, 0) };
async function sortableLib() {  // called once per render: drop the instances whose elements were replaced
  const Sortable = await (SortableP ??= import('https://cdn.jsdelivr.net/npm/sortablejs@1.15.6/+esm').then(m => m.default));
  sortables = sortables.filter(s => s.el?.isConnected || (s.destroy(), false));
  return Sortable;
}

async function mountChips() {  // drag project chips to reorder projects
  const Sortable = await sortableLib(), el = $('.pchips');
  if (!el) return;
  sortables.push(Sortable.create(el, { ...DRAG, onEnd: e => {
    dragging = false;
    if (e.oldIndex === e.newIndex) return endDrag();
    const ids = [...el.children].map(c => +c.dataset.pid);
    mutate('reorder_projects', { ids }, () => ids.forEach((id, i) => { project(id).position = i; }));
    dirty = false;
  } }));
}
function endDrag() {
  if (dragging) return;
  if (dirty) { dirty = false; render(); }
}

// ---------- clicks (one delegated handler) ----------
app.addEventListener('click', e => {
  const el = e.target.closest('[data-go],[data-open],[data-act],[data-pic],[data-editproject]');
  if (!el) return;
  if (el.dataset.go !== undefined) { location.hash = el.dataset.go ? `#/p/${el.dataset.go}` : '#/tasks'; composer = null; return; }
  if (el.dataset.open) return openTask(+el.dataset.open);
  if (el.dataset.editproject) return projectModal(+el.dataset.editproject);
  if (el.dataset.pic) {
    if (el.dataset.pic === 'clear') pics.clear(); else { const id = +el.dataset.pic; pics.has(id) ? pics.delete(id) : pics.add(id); }
    store('set', 'tasks_pics', JSON.stringify([...pics]));
    return render();
  }
  const act = el.dataset.act;
  if (act === 'newproject') projectModal(null);
  if (act === 'people') peopleModal();
  if (act === 'topmenu') menu(el, [['Refresh', () => load().then(() => toast('Up to date'))], ['Log out', () => logout()]]);
});

// ---------- popup menu ----------
function menu(anchor, items) {
  document.querySelector('.menu')?.remove();
  const m = document.createElement('div');
  m.className = 'menu';
  m.setAttribute('role', 'menu');
  for (const [label, fn, danger] of items) {
    const b = document.createElement('button');
    b.type = 'button'; b.textContent = label; b.setAttribute('role', 'menuitem');
    if (danger) b.className = 'danger';
    b.onclick = () => { m.remove(); fn(); };
    m.append(b);
  }
  document.body.append(m);
  const r = anchor.getBoundingClientRect();
  m.style.top = Math.min(r.bottom + 4, innerHeight - m.offsetHeight - 8) + 'px';
  m.style.left = Math.max(8, Math.min(r.right - m.offsetWidth, innerWidth - m.offsetWidth - 8)) + 'px';
  m.querySelector('button')?.focus();
  setTimeout(() => document.addEventListener('pointerdown', function close(ev) {
    if (!m.contains(ev.target)) { m.remove(); document.removeEventListener('pointerdown', close); }
  }), 0);
  m.addEventListener('keydown', ev => { if (ev.key === 'Escape') { m.remove(); anchor.focus(); } });
}

// ---------- modals ----------
function modal(html, color) {
  document.querySelector('.overlay')?.remove();
  const o = document.createElement('div');
  o.className = 'overlay';
  o.innerHTML = `<div class="modal" role="dialog" aria-modal="true" style="--c:${esc(color || COLORS.Maroon)}">${html}</div>`;
  const prevFocus = document.activeElement;
  const close = () => { o.remove(); document.removeEventListener('keydown', onKey); prevFocus?.focus?.(); };
  const onKey = e => { if (e.key === 'Escape' && !e.target.closest('.menu')) close(); };
  document.addEventListener('keydown', onKey);
  o.addEventListener('pointerdown', e => { if (e.target === o) o.dataset.down = '1'; });
  o.addEventListener('click', e => { if (e.target === o && o.dataset.down) close(); delete o.dataset.down; });
  document.body.append(o);
  o.querySelectorAll('[data-close]').forEach(b => b.onclick = close);
  return { el: $('.modal', o), close };
}

function armedConfirm(btn, label, fn) {  // first click arms ("Click again to …"), second click runs
  btn.onclick = () => {
    if (!btn.classList.contains('armed')) {
      btn.classList.add('armed'); const old = btn.textContent; btn.textContent = label;
      setTimeout(() => { btn.classList.remove('armed'); btn.textContent = old; }, 4000);
      return;
    }
    fn();
  };
}

function pickerOptions(items, current, none) {
  return (none ? `<option value="">${esc(none)}</option>` : '') +
    items.map(x => `<option value="${x.id}" ${x.id === current ? 'selected' : ''}>${esc(x.name)}</option>`).join('');
}

function openTask(id) {
  const t = byId(S.tasks, id);
  if (!t) return;
  const p = project(t.project_id), done = isDoneList(t.list_id);
  const { date, time } = toInputs(t.due_ts);
  const { el, close } = modal(`
    <div class="mhead"><h3>Task</h3><button class="iconbtn" data-close type="button" aria-label="Close">✕</button></div>
    <label class="field"><span>Title</span><input class="input" name="title" maxlength="300" value="${esc(t.title)}"></label>
    <label class="field"><span>Notes</span><textarea class="input" name="notes" maxlength="5000" placeholder="Details, links, checklist…">${esc(t.notes || '')}</textarea></label>
    <div class="field"><span>PIC (people in charge, tap to add or remove)</span>${peoplePicker(picIds(t))}</div>
    <div class="row stack">
      <label class="field"><span>Due date</span><input class="input" type="date" name="date" value="${date}"></label>
      <label class="field"><span>Time (optional)</span><input class="input" type="time" name="time" value="${time}" step="900"></label>
    </div>
    <div class="row stack">
      <label class="field"><span>Project</span><select class="input" name="project">${pickerOptions(S.projects.filter(x => !x.archived || x.id === t.project_id), t.project_id)}</select></label>
      <label class="field"><span>Urgency</span><select class="input" name="urgency">${URGENCY.map((u, i) => `<option value="${i}" ${(t.urgency || 0) === i ? 'selected' : ''}>${u || '— none —'}</option>`).join('')}</select></label>
    </div>
    <p class="small">Changes save as you make them. ${t.created_by ? `Added by ${esc(t.created_by)}.` : ''}</p>
    <div class="mfoot">
      <button class="btn primary" name="done" type="button">${done ? '↺ Reopen' : '✓ Mark done'}</button>
      <span class="spacer"></span>
      <button class="btn danger" name="delete" type="button">Delete</button>
      <button class="btn" data-close type="button">Close</button>
    </div>`, p?.color);
  const f = n => el.querySelector(`[name=${n}]`);
  const tid = () => real(id);
  const save = (fields, apply) => mutate('update_task', { id: tid(), ...fields }, () => { const x = byId(S.tasks, id); if (x) apply(x); });
  f('title').onchange = () => {
    const v = f('title').value.trim();
    if (!v) { f('title').value = byId(S.tasks, id)?.title || ''; return toast('A task needs a title.', true); }
    save({ title: v }, x => { x.title = v; });
  };
  f('title').onkeydown = e => { if (e.key === 'Enter') f('title').blur(); };
  f('notes').onchange = () => { const v = f('notes').value.trim() || null; save({ notes: v }, x => { x.notes = v; }); };
  wirePicker(el, ids => save({ pics: ids }, x => { x.pics = ids.join(',') || null; }));
  const saveDue = () => {
    if (badYear(f('date').value)) return;  // still typing the year
    if (!f('date').value && f('time').value) f('time').value = '';
    const v = fromInputs(f('date').value, f('time').value);
    save({ due_ts: v }, x => { x.due_ts = v; });
  };
  f('date').onchange = saveDue;
  f('time').onchange = saveDue;
  f('project').onchange = () => {
    const np = +f('project').value, first = listsOf(np)[0];
    mutate('update_task', { id: tid(), project_id: np }, () => {
      const x = byId(S.tasks, id); x.project_id = real(np); x.list_id = first?.id ?? x.list_id;
      x.position = Math.max(0, ...tasksOf(x.list_id).map(y => y.position)) + 1;
    });
    toast(`Moved to ${project(np)?.name}`);
  };
  f('urgency').onchange = () => { const v = +f('urgency').value; save({ urgency: v }, x => { x.urgency = v; }); };
  f('done').onclick = () => {
    const x = byId(S.tasks, id), wasDone = isDoneList(x.list_id), ls = listsOf(x.project_id);
    if (wasDone) {
      const to = ls.find(l => !l.is_done);
      if (!to) return toast('This project has no "not done" list to reopen into.', true);
      mutate('update_task', { id: tid(), list_id: to.id }, () => { x.list_id = to.id; x.done_at = null; });
    } else {
      const to = ls.find(l => l.is_done);
      mutate('complete_task', { id: tid() }, () => { if (to) { x.list_id = to.id; x.done_at = now(); } });
      toast(`Done: ${x.title}`);
    }
    close();
  };
  armedConfirm(f('delete'), 'Click again to delete', () => {
    const x = byId(S.tasks, id), backup = { ...x };
    mutate('delete_task', { id: tid() }, () => { S.tasks = S.tasks.filter(y => y !== x); });
    close();
    toast('Task deleted', false, { label: 'Undo', fn: () => {
      const nid = tempSeq--;
      mutate('add_task', { project_id: backup.project_id, list_id: backup.list_id, title: backup.title, pics: picIds(backup), due_ts: backup.due_ts },
        () => S.tasks.push({ ...backup, id: nid }), nid);
      if (backup.notes || backup.urgency) queue.then(() => mutate('update_task', { id: nid, notes: backup.notes, urgency: backup.urgency || 0 }, () => {}));
    } });
  });
  if (!t.title) f('title').focus();
}

function projectModal(pid) {
  const p = pid ? project(pid) : null;
  let color = p?.color || COLORS.Maroon;
  const { date } = toInputs(p?.deadline_ts);
  const { el, close } = modal(`
    <div class="mhead"><h3>${p ? 'Edit project' : 'New project'}</h3><button class="iconbtn" data-close type="button" aria-label="Close">✕</button></div>
    <label class="field"><span>Project / goal name</span><input class="input" name="name" maxlength="120" placeholder="e.g. Launch online shop" value="${esc(p?.name || '')}"></label>
    <div class="field"><span>Colour</span><div class="swatches">${Object.entries(COLORS).map(([n, c]) =>
      `<button class="swatch ${c === color ? 'on' : ''}" style="background:${c}" data-color="${c}" type="button" aria-label="${n}" title="${n}"></button>`).join('')}</div></div>
    <div class="row stack">
      <label class="field"><span>Deadline (optional)</span><input class="input" type="date" name="deadline" value="${date}"></label>
    </div>
    <div class="field"><span>PIC (owners, tap to add or remove)</span>${peoplePicker(picIds(p))}</div>
    <label class="field"><span>Goal / notes</span><textarea class="input" name="notes" maxlength="2000">${esc(p?.notes || '')}</textarea></label>
    <div class="mfoot">
      <button class="btn primary" name="save" type="button">${p ? 'Save' : 'Create project'}</button>
      <span class="spacer"></span>
      ${p ? (p.archived ? '<button class="btn" name="restore" type="button">Restore</button><button class="btn danger" name="delete" type="button">Delete…</button>'
                        : '<button class="btn" name="archive" type="button">Archive</button>') : ''}
      <button class="btn" data-close type="button">Cancel</button>
    </div>`, color);
  const f = n => el.querySelector(`[name=${n}]`);
  wirePicker(el);
  el.querySelectorAll('[data-color]').forEach(b => b.onclick = () => {
    color = b.dataset.color;
    el.querySelectorAll('.swatch').forEach(s => s.classList.toggle('on', s === b));
    el.style.setProperty('--c', color);
  });
  f('name').onkeydown = e => { if (e.key === 'Enter') f('save').click(); };
  f('save').onclick = () => {
    const name = f('name').value.trim();
    if (!name) { f('name').focus(); return toast('Give the project a name.', true); }
    if (badYear(f('deadline').value)) { f('deadline').focus(); return toast('Check the deadline year.', true); }
    const fields = { name, color, pics: pickedPeople(el),
                     deadline_ts: fromInputs(f('deadline').value, ''), notes: f('notes').value.trim() || null };
    if (p) {
      mutate('update_project', { id: real(p.id), ...fields }, () => Object.assign(project(p.id), fields, { pics: fields.pics.join(',') || null }));
    } else {
      const id = tempSeq--, lid = [tempSeq--, tempSeq--];
      mutate('create_project', fields, () => {
        S.projects.push({ id, archived: 0, position: 1e9, created_at: now(), ...fields, pics: fields.pics.join(',') || null });
        ['To do', 'Done'].forEach((n, i) => S.lists.push({ id: lid[i], project_id: id, name: n, position: i, is_done: i }));
      }, id);
      // the temp list ids resolve when the server state arrives; until then the board is read-only for them
      location.hash = `#/p/${id}`;
    }
    close();
  };
  if (p) {
    const setArch = v => () => { mutate('update_project', { id: real(p.id), archived: v }, () => { project(p.id).archived = v; }); close();
                                 if (v) { location.hash = '#/tasks'; toast(`Archived ${p.name}`, false, { label: 'Undo', fn: () => mutate('update_project', { id: real(p.id), archived: 0 }, () => { project(p.id).archived = 0; }) }); } };
    if (f('archive')) f('archive').onclick = setArch(1);
    if (f('restore')) f('restore').onclick = setArch(0);
    if (f('delete')) armedConfirm(f('delete'), 'Click again: delete forever', () => {
      mutate('delete_project', { id: real(p.id) }, () => {
        S.tasks = S.tasks.filter(t => t.project_id !== p.id); S.lists = S.lists.filter(l => l.project_id !== p.id);
        S.projects = S.projects.filter(x => x.id !== p.id);
      });
      close();
    });
  }
  if (!p) f('name').focus();
}

function peopleModal() {
  const rows = S.people.filter(x => x.active).map(x => ({ id: x.id, name: x.name, tg_user: x.tg_user || '' }));
  const openCount = id => S.tasks.filter(t => picIds(t).includes(id) && !isDoneList(t.list_id)).length;
  const { el, close } = modal(`
    <div class="mhead"><h3>People</h3><button class="iconbtn" data-close type="button" aria-label="Close">✕</button></div>
    <p class="small">Who can be PIC of tasks and projects. The Telegram username is optional; it's for @mentions in future reminders.</p>
    <div id="prows"></div>
    <button class="btn" name="add" type="button">＋ Add person</button>
    <div class="mfoot" style="margin-top:16px"><button class="btn primary" name="save" type="button">Save people</button>
      <span class="spacer"></span><button class="btn" data-close type="button">Cancel</button></div>`);
  const box = $('#prows', el);
  const draw = () => {
    box.innerHTML = rows.map((r, i) => `<div class="prow">
      <input class="input" data-i="${i}" data-k="name" placeholder="Name" maxlength="60" value="${esc(r.name)}" aria-label="Name">
      <input class="input" data-i="${i}" data-k="tg_user" placeholder="@telegram (optional)" maxlength="40" value="${esc(r.tg_user)}" aria-label="Telegram username">
      <span class="small" style="flex:0 0 54px;text-align:right">${r.id ? `${openCount(r.id)} open` : 'new'}</span>
      <button class="iconbtn" data-rm="${i}" type="button" aria-label="Remove ${esc(r.name)}">✕</button></div>`).join('') || '<p class="small">No people yet.</p>';
    box.querySelectorAll('input').forEach(inp => inp.oninput = () => { rows[+inp.dataset.i][inp.dataset.k] = inp.value; });
    box.querySelectorAll('[data-rm]').forEach(b => b.onclick = () => { rows.splice(+b.dataset.rm, 1); draw(); });
  };
  draw();
  $('[name=add]', el).onclick = () => { rows.push({ id: null, name: '', tg_user: '' }); draw(); box.querySelector('.prow:last-child input')?.focus(); };
  $('[name=save]', el).onclick = () => {
    const clean = rows.filter(r => r.name.trim());
    const lower = clean.map(r => r.name.trim().toLowerCase());
    if (new Set(lower).size !== lower.length) return toast('Two people have the same name; make them distinct.', true);
    mutate('save_people', { people: clean }, () => {
      const keep = new Set(clean.map(r => r.id).filter(Boolean));
      S.people.forEach(x => { if (!keep.has(x.id)) x.active = 0; });
      clean.forEach(r => {
        const x = r.id && byId(S.people, r.id);
        if (x) Object.assign(x, { name: r.name.trim(), tg_user: r.tg_user.trim().replace(/^@/, '') || null, active: 1 });
        else S.people.push({ id: tempSeq--, name: r.name.trim(), tg_user: r.tg_user.trim().replace(/^@/, '') || null, active: 1 });
      });
    });
    toast('People saved');
    close();
  };
}

// ---------- eBay: watchlist, calendar, alerts, settings ----------
let W = { watches: [], ended: [], settings: {}, outbox: null, last_tick: null, now: 0 };
let preview = null, previewing = false, weekOff = 0, cal = null, alertRows = null;
const fmtKL = ts => { const p = mytParts(ts); return `${WD[p.wd]} ${p.d} ${MON[p.m]} ${p.y}, ${pad(p.H)}:${pad(p.M)}`; };
function left(ts) {
  const s = Math.max(0, Math.floor(ts - now())), d = Math.floor(s / 86400);
  return s ? (d ? d + 'd ' : '') + `${pad(Math.floor(s % 86400 / 3600))}:${pad(Math.floor(s % 3600 / 60))}:${pad(s % 60)}` : 'ended';
}
const thumb = (url, size) => url ? esc(url.replace(/s-l\d+/, size)) : '';
const priceVal = p => parseFloat(String(p).split(' ')[0].replace(/,/g, ''));
const curOf = p => (String(p).split(' ')[1] || '').toUpperCase();
const CURS = ['MYR', 'USD', 'GBP', 'EUR', 'SGD', 'AUD'];
const curOptions = lcur => [...new Set([lcur, ...CURS].filter(Boolean))].map(c => `<option>${c}</option>`).join('');

function mondayOf(off) {  // epoch of Monday 00:00 MYT, `off` weeks from this week
  const today = dayNo(now()), wd = (new Date((today) * 86400000).getUTCDay() + 6) % 7;
  return (today - wd + 7 * off) * 86400 - MYT;
}

async function loadEbay(sec) {
  if (sec === 'calendar') {
    const start = mondayOf(weekOff), j = await api('calendar', { start, end: start + 7 * 86400 });
    cal = { start, rows: j.rows };
  } else if (sec === 'notes') {
    NOTES = (await api('notes_load')).notes;
    if ($('#nlist')) return paintNotes();  // already on screen: refresh the messages only
  } else if (sec === 'alerts') {
    alertRows = (await api('alerts')).rows;
  } else {
    W = (await api('watch_load')).watch;
  }
  // never rebuild under someone typing, an open preview or a dialog
  if (route().sec === sec && !document.querySelector('.overlay,.menu') && !previewing && !preview && sec !== 'settings'
      && !document.activeElement?.matches('input,textarea,select')) render();
}

async function wcall(op, args, apply) {  // eBay ops: apply now, then take the server's fresh watchlist
  if (apply) { apply(); render(); }
  pending++; setSaving();
  let ok = false;
  try { W = (await api(op, args)).watch; failed = false; return ok = true; }
  catch (e) { toast(e.message, true); await loadEbay('watch').catch(() => {}); return false; }
  // a rejected Settings save keeps the form as typed so it can be corrected
  finally { pending--; setSaving(); if (route().sec === 'watch' || (route().sec === 'settings' && ok)) render(); }
}

function ebayHtml(sec) {
  if (sec === 'calendar') return calendarHtml();
  if (sec === 'alerts') return alertsHtml();
  if (sec === 'settings') return settingsHtml();
  if (sec === 'notes') return notesHtml();
  return watchHtml();
}

function maxBadge(w) {
  if (!w.max_bid) return '';
  const over = priceVal(w.price) > w.max_bid;
  return `<span class="badge ${over ? 'bad' : 'good'}">Max ${w.max_bid.toLocaleString('en', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}${w.max_input ? ' = ' + esc(w.max_input) : ''}</span>`;
}

function watchHtml() {
  const ws = W.watches, next = ws.find(w => w.auction && w.end_ts > now());
  const pv = preview && `<div class="pv">
      ${preview.image_url ? `<img src="${thumb(preview.image_url, 's-l400')}" alt="">` : ''}
      <div style="flex:1;min-width:0">
        <h3><a href="${esc(preview.url)}" target="_blank" rel="noopener">${esc(preview.title)}</a></h3>
        ${preview.auction
          ? `<p><b>Auction</b> · current bid <b>${esc(preview.price)}</b> · ${preview.bids} bids<br>Ends ${fmtKL(preview.end_ts)} MYT · <span data-end="${preview.end_ts}">${left(preview.end_ts)}</span> left</p>
             <div class="row" style="max-width:360px"><label class="field"><span>Max bid (optional)</span><input class="input" id="pvmax" type="number" min="0" step="any" inputmode="decimal"></label>
             <label class="field" style="flex:0 0 100px"><span>Currency</span><select class="input" id="pvcur">${curOptions(curOf(preview.price))}</select></label></div>
             <p class="small">You get a Telegram message when the bid passes your max; the watch is removed once it's 20% over.</p>`
          : `<p><b>Buy It Now</b> · <b>${esc(preview.price)}</b><br><span class="small">Checked every 15 min; you get a Telegram message if the price drops or it sells.</span></p>`}
        <div class="mfoot"><button class="btn primary" id="pvadd" type="button">Confirm &amp; add</button><button class="btn" id="pvcancel" type="button">Cancel</button></div>
      </div></div>`;
  const rows = ws.map(w => `<div class="wrow">
      ${w.image_url ? `<img src="${thumb(w.image_url, 's-l225')}" alt="" loading="lazy">` : '<span class="noimg"></span>'}
      <div class="wt"><a href="${esc(w.url)}" target="_blank" rel="noopener">${esc(w.title)}</a>
        <div class="badges"><span class="badge">${w.auction ? 'Auction' : 'Buy It Now'}</span>${maxBadge(w)}</div></div>
      <div class="wp"><b>${esc(w.price)}</b>${w.auction ? `<small>${w.bids} bids</small>` : ''}</div>
      <div class="we">${w.auction ? `<span data-end="${w.end_ts}" class="cd">${left(w.end_ts)}</span><small>${fmtKL(w.end_ts)}</small>`
        : `<small>${w.end_ts ? 'Ends ' + fmtKL(w.end_ts) : 'No end time'}</small><small>checked ${w.checked_ts ? fmtKL(w.checked_ts) : '—'}</small>`}</div>
      <div class="wa">${w.auction ? `<button class="iconbtn" data-setmax="${w.id}" type="button" title="Set max bid" aria-label="Set max bid">✎</button>` : ''}
        <button class="iconbtn" data-rmwatch="${w.id}" type="button" title="Remove from watchlist" aria-label="Remove ${esc(w.title)}">🗑</button></div>
    </div>`).join('');
  const ended = W.ended.map(w => `<div class="wrow ended">
      ${w.image_url ? `<img src="${thumb(w.image_url, 's-l140')}" alt="" loading="lazy">` : '<span class="noimg"></span>'}
      <div class="wt"><a href="${esc(w.url)}" target="_blank" rel="noopener">${esc(w.title)}</a><div class="badges"><span class="badge">${w.auction ? 'Auction' : 'Buy It Now'}</span></div></div>
      <div class="wp"><b>${esc(w.price)}</b></div>
      <div class="we"><small>${(w.auction ? w.end_ts : w.checked_ts) ? fmtKL(w.auction ? w.end_ts : w.checked_ts) : ''}</small></div><div class="wa"></div></div>`).join('');
  return `<div class="clock"><div><span class="dot"></span><b>KUALA LUMPUR</b> · MYT<div id="kl" class="kl"></div></div>
      <div>${next ? 'NEXT AUCTION ENDS' : 'NO AUCTIONS'} · ${ws.length} WATCHED<div class="kl2">${next ? `<span data-end="${next.end_ts}">${left(next.end_ts)}</span>` : '—'}</div></div></div>
    <form class="addw" id="addw"><input class="input" name="link" placeholder="eBay link, share link (ebay.io/…) or item number" aria-label="eBay link" autocomplete="off">
      <button class="btn primary" type="submit">${previewing ? 'Looking up…' : 'Preview'}</button></form>
    ${pv || ''}
    <h2>Active watches (${ws.length})</h2>
    ${rows || '<div class="empty">No active watches yet. Paste a link above, or send one to the Telegram bot.</div>'}
    <details class="endedbox"><summary>Ended / removed (${W.ended.length})</summary>${ended || '<p class="small">Nothing yet.</p>'}</details>`;
}

function calendarHtml() {
  if (!cal) return '<div class="boot">Loading…</div>';
  const today = dayNo(now()), by = {};
  for (const w of cal.rows) (by[dayNo(w.end_ts)] ||= []).push(w);
  const d0 = dayNo(cal.start + 1);
  const cells = [...Array(7)].map((_, i) => {
    const d = d0 + i, ts = d * 86400 - MYT, p = mytParts(ts), evs = by[d] || [];
    const cls = 'day' + (evs.length ? ' has' : '') + (d === today ? ' today' : '') + (d < today ? ' past' : '');
    return `<div class="${cls}"><div class="hd"><span>${WD[p.wd]}</span><b>${p.d}</b><span>${MON[p.m]}</span>${evs.length ? `<i>${evs.length}</i>` : ''}</div>
      ${evs.map(w => { const done = w.end_ts <= now(), q = mytParts(w.end_ts);
        return `<a class="ev ${done ? 'done' : ''}" href="${esc(w.url)}" target="_blank" rel="noopener"><img src="${thumb(w.image_url, 's-l140')}" alt="">
          <span><b>${pad(q.H)}:${pad(q.M)}</b> · ${esc(w.title)}<em>${esc(w.price)} · ${w.bids} bids${done ? ' · ended' : ''}</em></span></a>`; }).join('') || '<div class="none">—</div>'}</div>`;
  }).join('');
  const a = mytParts(cal.start + 1), b = mytParts(cal.start + 6 * 86400 + 1);
  return `<div class="calnav"><button class="btn" data-week="-1" type="button">‹ Prev</button>
      <div><b>${a.d} ${MON[a.m]} – ${b.d} ${MON[b.m]} ${b.y}</b> · MYT · ${cal.rows.length} auction${cal.rows.length === 1 ? '' : 's'} ending
        ${weekOff ? '<button class="btn" data-week="0" type="button">This week</button>' : ''}</div>
      <button class="btn" data-week="1" type="button">Next ›</button></div>
    <div class="cal">${cells}</div>`;
}

function alertsHtml() {
  if (!alertRows) return '<div class="boot">Loading…</div>';
  if (!alertRows.length) return '<h2>Reminder status</h2><div class="empty">No reminders yet; add a watch first.</div>';
  const f = ts => ts ? esc(fmtKL(ts)) : '';
  return `<h2>Reminder status</h2><div class="tablewrap"><table class="tbl"><thead><tr><th>Watch</th><th>Reminder</th><th>Fires at</th><th>Status</th><th>Sends</th><th>Last sent</th><th>Acked by</th></tr></thead><tbody>
    ${alertRows.map(r => `<tr class="${r.active ? '' : 'off'}"><td><a href="${esc(r.url)}" target="_blank" rel="noopener">${esc(r.title)}</a></td><td>${r.offset_min}m</td><td>${f(r.fire_ts)}</td>
      <td><span class="st st-${esc(r.status)}">${esc(r.status)}</span></td><td>${r.send_count}</td><td>${f(r.last_sent_ts)}</td><td>${esc(r.acked_by || '')}${r.acked_at ? `<br><small>${f(r.acked_at)}</small>` : ''}</td></tr>`).join('')}
    </tbody></table></div>`;
}

function settingsHtml() {
  const s = W.settings, ago = W.last_tick ? W.now - W.last_tick : null, o = W.outbox;
  const health = ago == null ? '<p class="red">The cron job has never called the bot: reminders and test messages will not go out.</p>'
    : ago > 180 ? `<p class="red">Last cron tick was ${Math.floor(ago / 60)} min ago (${fmtKL(W.last_tick)}): check the cron-job.org job.</p>`
    : `<p class="small">Cron healthy: last tick ${ago} s ago.</p>`;
  const last = o ? (o.sent_at ? `sent ${fmtKL(o.sent_at)}` : o.error ? `failed: ${esc(o.error)}` : 'waiting for the bot…') : '';
  return `<h2>Settings</h2><form class="settings" id="settings">
    <label class="field"><span>Reminder offsets (minutes before end, comma-separated)</span><input class="input" name="offsets" value="${esc(s.offsets)}"></label>
    <label class="field"><span>Reminders that need ✅ (repeat until someone taps it; leave empty for none)</span><input class="input" name="ack_offsets" value="${esc(s.ack_offsets)}"></label>
    <div class="row stack"><label class="field"><span>Repeat unacknowledged reminders every (minutes)</span><input class="input" name="repeat_min" type="number" min="1" max="120" value="${esc(s.repeat_min)}"></label>
    <label class="field"><span>Telegram chat ID (send /start to the bot to see it)</span><input class="input" name="chat_id" value="${esc(s.chat_id)}"></label></div>
    <div class="mfoot"><button class="btn primary" type="submit">Save</button><button class="btn" id="testmsg" type="button">Send test message</button></div></form>
    ${health}${last ? `<p class="small">Last test message: ${last}</p>` : ''}
    <h2>Trello reminders</h2>
    ${W.trello_ready ? `<p class="small ${/^error/.test(s.trello_status) ? 'red' : ''}">Status: ${esc(s.trello_status || 'waiting for the first check (within a minute)')}</p>`
      : '<p class="red">Not connected: add TRELLO_KEY and TRELLO_TOKEN in Vercel → Settings → Environment Variables, then redeploy.</p>'}
    <form class="settings" id="trello">
      <label class="field"><span>Boards to watch (names, comma-separated; empty = all your open boards)</span><input class="input" name="trello_boards" value="${esc(s.trello_boards)}" placeholder="e.g. Shop launch, Sourcing"></label>
      <label class="field"><span>Remind this many minutes before the due time (1440 = 1 day, 60 = 1 hour). A "due now" message is also sent.</span><input class="input" name="trello_offsets" value="${esc(s.trello_offsets)}"></label>
      <label class="field"><span>@mention card members: Trello username = Telegram username, one per line</span><textarea class="input" name="trello_mentions" rows="3" placeholder="samsaw = sam_tg">${esc(s.trello_mentions)}</textarea></label>
      <p class="small">Skipped: cards without a due date, cards ticked complete, and cards in a list whose name contains "done".</p>
      <div class="mfoot"><button class="btn primary" type="submit">Save Trello settings</button></div></form>`;
}

function mountEbay(sec) {
  if (sec === 'notes') return mountNotes();
  if (sec === 'watch') {
    const form = $('#addw');
    form.onsubmit = async e => {
      e.preventDefault();
      const text = form.link.value.trim();
      if (!text || previewing) return;
      previewing = true; preview = null; render();
      try { preview = (await api('preview', { text })).item; }
      catch (ex) { toast(ex.message, true); }
      previewing = false; render();
      if (!preview) { $('#addw').link.value = text; $('#addw').link.focus(); }
    };
    if (preview) {
      $('#pvcancel').onclick = () => { preview = null; render(); };
      $('#pvadd').onclick = async () => {
        const it = preview, args = { item_id: it.item_id, marketplace: it.marketplace, max_amount: $('#pvmax')?.value || null, currency: $('#pvcur')?.value };
        $('#pvadd').disabled = true;
        if (await wcall('add_watch', args)) { preview = null; toast(`Added: ${it.title}`); render(); }
        else if ($('#pvadd')) $('#pvadd').disabled = false;
      };
      $('#pvmax')?.focus();
    }
    app.querySelectorAll('[data-rmwatch]').forEach(b => armedConfirm(b, '✓?', () => {
      const id = +b.dataset.rmwatch, w = W.watches.find(x => x.id === id);
      wcall('remove_watch', { id }, () => { W.watches = W.watches.filter(x => x !== w); });
      toast(`Removed: ${w.title}`);
    }));
    app.querySelectorAll('[data-setmax]').forEach(b => b.onclick = () => maxModal(W.watches.find(x => x.id === +b.dataset.setmax)));
  }
  if (sec === 'calendar') app.querySelectorAll('[data-week]').forEach(b => b.onclick = () => {
    weekOff = +b.dataset.week ? weekOff + +b.dataset.week : 0; cal = null; render(); loadEbay('calendar').catch(e => toast(e.message, true));
  });
  if (sec === 'settings') {
    const f = $('#settings');
    f.onsubmit = async e => {
      e.preventDefault();
      const args = Object.fromEntries(new FormData(f));
      if (await wcall('save_settings', args)) toast('Saved. Reminders whose time already passed are marked expired.');
    };
    const tf = $('#trello');
    tf.onsubmit = async e => {
      e.preventDefault();
      if (await wcall('save_trello', Object.fromEntries(new FormData(tf)))) toast('Trello settings saved.');
    };
    $('#testmsg').onclick = async () => { if (await wcall('test_message', {})) toast('Queued: it goes out on the next cron tick (within about a minute).'); };
  }
  tickClock();
}

function maxModal(w) {
  const cur = curOf(w.price);
  const { el, close } = modal(`<div class="mhead"><h3>Max bid</h3><button class="iconbtn" data-close type="button" aria-label="Close">✕</button></div>
    <p class="small">${esc(w.title)}<br>Current bid <b>${esc(w.price)}</b>. Leave empty to clear the max.</p>
    <div class="row"><label class="field"><span>Max bid</span><input class="input" name="amt" type="number" min="0" step="any" inputmode="decimal"></label>
      <label class="field" style="flex:0 0 110px"><span>Currency</span><select class="input" name="cur">${curOptions(cur)}</select></label></div>
    <div class="mfoot"><button class="btn primary" name="save" type="button">Save</button><span class="spacer"></span><button class="btn" data-close type="button">Cancel</button></div>`);
  const amt = $('[name=amt]', el);
  if (w.max_bid) {
    const m = /^([\d,.]+)\s+([A-Z]{3})$/.exec(w.max_input || '');
    amt.value = m ? m[1].replace(/,/g, '') : w.max_bid;
    if (m) $('[name=cur]', el).value = m[2];
  }
  const save = async () => {
    close();
    if (await wcall('set_max', { id: w.id, max_amount: amt.value || null, currency: $('[name=cur]', el).value })) toast(amt.value ? 'Max bid saved' : 'Max bid cleared');
  };
  $('[name=save]', el).onclick = save;
  amt.onkeydown = e => { if (e.key === 'Enter') save(); };
  amt.focus();
}

function tickClock() {
  const kl = $('#kl');
  if (kl) kl.textContent = new Date().toLocaleTimeString('en-MY', { timeZone: 'Asia/Kuala_Lumpur', hour12: true, hour: '2-digit', minute: '2-digit', second: '2-digit' });
  document.querySelectorAll('[data-end]').forEach(e => { e.textContent = left(+e.dataset.end); });
}
setInterval(tickClock, 1000);

// ---------- notes: group-chat style notes and announcements ----------
let NOTES = null, noteDraft = '', notePin = false;
let noteAs = store('get', 'notes_as') || '';
const linkify = t => esc(t).replace(/https?:\/\/[^\s<]+/g, u => `<a href="${u}" target="_blank" rel="noopener">${u}</a>`);
function noteTime(ts) {
  const p = mytParts(ts), d = dayNo(ts) - dayNo(now());
  return `${d === 0 ? 'Today' : d === -1 ? 'Yesterday' : `${WD[p.wd]} ${p.d} ${MON[p.m]}`} ${pad(p.H)}:${pad(p.M)}`;
}
function noteHtml(n) {
  const who = n.author || 'Someone';
  return `<div class="note ${n.pinned ? 'pinned' : ''}" data-note="${n.id}">
    <span class="av" style="background:${avatarColor(who)}">${esc(initials(who))}</span>
    <div class="bubble"><div class="nhead"><b>${esc(who)}</b><small>${noteTime(n.created_at)}${n.edited_at ? ` · <span title="Edited ${noteTime(n.edited_at)}">edited</span>` : ''}</small>${n.pinned ? '<span class="pintag">📌 Pinned</span>' : ''}
      <span class="spacer"></span>
      <button class="iconbtn" data-pin="${n.id}" type="button" title="${n.pinned ? 'Unpin' : 'Pin to top'}" aria-label="${n.pinned ? 'Unpin' : 'Pin'}">📌</button>
      <button class="iconbtn" data-editnote="${n.id}" type="button" title="Edit" aria-label="Edit note">✎</button>
      <button class="iconbtn" data-delnote="${n.id}" type="button" title="Delete" aria-label="Delete note">🗑</button></div>
      <div class="ntext">${linkify(n.text)}</div></div></div>`;
}
function noteListHtml() {
  const pinned = NOTES.filter(n => n.pinned).reverse();  // newest pinned first
  return `${pinned.length ? `<details class="pinbox" open><summary>📌 Pinned announcements (${pinned.length})</summary>${pinned.map(noteHtml).join('')}</details>` : ''}
    <div class="feed" id="feed">${NOTES.map(noteHtml).join('') || '<div class="empty">No notes yet. Post the first one below.</div>'}</div>`;
}
function notesHtml() {
  if (!NOTES) return '<div class="boot">Loading…</div>';
  const ppl = S.people.filter(x => x.active);
  return `<div class="notes"><div id="nlist">${noteListHtml()}</div>
    <form class="ncompose" id="ncompose">
      <div class="nrow"><label class="small">Posting as
        <select class="input" name="as">${ppl.length ? '' : '<option value="">Someone</option>'}${ppl.map(x => `<option ${x.name === noteAs ? 'selected' : ''}>${esc(x.name)}</option>`).join('')}</select></label>
        <label class="small pincheck"><input type="checkbox" name="pin" ${notePin ? 'checked' : ''}> 📌 Pin as announcement</label></div>
      <div class="nrow"><textarea class="input" name="text" rows="2" maxlength="4000" placeholder="Write a note or announcement…" aria-label="Message"></textarea>
        <button class="btn primary" type="submit">Send</button></div>
      <p class="small hint">Enter to send · Shift+Enter for a new line</p>
    </form></div>`;
}
async function ncall(op, args, apply) {
  apply?.(); paintNotes();
  pending++; setSaving();
  try { NOTES = (await api(op, args)).notes; return true; }
  catch (e) { toast(e.message, true); await loadEbay('notes').catch(() => {}); return false; }
  finally { pending--; setSaving(); paintNotes(); }
}
// Refresh only the messages, never the typing box (a re-render would close the phone keyboard mid-sentence).
function paintNotes() {
  const box = $('#nlist');
  if (!box || !NOTES) return;
  const old = $('#feed'), atBottom = !old || old.scrollHeight - old.scrollTop - old.clientHeight < 80;
  const keep = old?.scrollTop;
  box.innerHTML = noteListHtml();
  const feed = $('#feed');
  feed.scrollTop = atBottom ? feed.scrollHeight : keep;
  box.querySelectorAll('[data-pin]').forEach(b => b.onclick = () => {
    const n = NOTES.find(x => x.id === +b.dataset.pin), v = n.pinned ? 0 : 1;
    ncall('pin_note', { id: n.id, pinned: v }, () => { n.pinned = v; });
  });
  box.querySelectorAll('[data-editnote]').forEach(b => b.onclick = () => editNote(NOTES.find(x => x.id === +b.dataset.editnote)));
  box.querySelectorAll('[data-delnote]').forEach(b => armedConfirm(b, '✓?', () =>
    ncall('delete_note', { id: +b.dataset.delnote }, () => { NOTES = NOTES.filter(x => x.id !== +b.dataset.delnote); })));
}
function editNote(n) {
  const { el, close } = modal(`<div class="mhead"><h3>Edit note</h3><button class="iconbtn" data-close type="button" aria-label="Close">✕</button></div>
    <textarea class="input" name="text" rows="6" maxlength="4000" aria-label="Note text">${esc(n.text)}</textarea>
    <p class="small">Ctrl+Enter to save. Others see it marked "edited".</p>
    <div class="mfoot"><button class="btn primary" name="save" type="button">Save</button><span class="spacer"></span>
      <button class="btn" data-close type="button">Cancel</button></div>`);
  const ta = $('[name=text]', el);
  const save = () => {
    const text = ta.value.trim();
    if (!text) return toast('A note cannot be empty; delete it instead.', true);
    close();
    if (text !== n.text) ncall('edit_note', { id: n.id, text }, () => { n.text = text; n.edited_at = now(); });
  };
  $('[name=save]', el).onclick = save;
  ta.onkeydown = e => { if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) save(); };
  ta.focus();
  ta.setSelectionRange(ta.value.length, ta.value.length);
}

function mountNotes() {
  const f = $('#ncompose');
  if (!f) return;
  paintNotes();
  $('#feed').scrollTop = $('#feed').scrollHeight;
  f.text.value = noteDraft;
  f.text.oninput = () => { noteDraft = f.text.value; };
  f.as.onchange = () => { noteAs = f.as.value; store('set', 'notes_as', noteAs); };
  if (!noteAs && f.as.value) noteAs = f.as.value;
  f.pin.onchange = () => { notePin = f.pin.checked; };
  f.text.onkeydown = e => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); f.requestSubmit(); } };
  f.onsubmit = e => {
    e.preventDefault();
    const text = f.text.value.trim();
    if (!text) return;
    const n = { id: tempSeq--, author: f.as.value || null, text, pinned: notePin ? 1 : 0, created_at: now() };
    noteDraft = ''; notePin = false;
    f.text.value = ''; f.pin.checked = false;
    ncall('add_note', { author: n.author, text, pinned: n.pinned }, () => NOTES.push(n));
  };
  if (!document.querySelector('.overlay') && matchMedia('(pointer: fine)').matches) f.text.focus();
}

// ---------- login ----------
function renderLogin(err = '') {
  app.innerHTML = `<form class="login" autocomplete="on">
    <img src="/logo.jpeg" alt="Shapes">
    <input class="input" type="password" name="pw" placeholder="Password" autocomplete="current-password" aria-label="Password" required>
    <button class="btn primary" type="submit" style="width:100%;margin-top:10px">Enter</button>
    <div class="err" role="alert">${esc(err)}</div></form>`;
  const form = $('form', app);
  form.querySelector('input').focus();
  form.onsubmit = async e => {
    e.preventDefault();
    const btn = form.querySelector('button');
    btn.disabled = true; btn.textContent = 'Checking…';
    try {
      const j = await api('login', {}, { password: form.pw.value });
      token = j.token; store('set', 'tasks_token', token);
      await start();
    } catch (ex) {
      $('.err', form).textContent = ex.message;
      btn.disabled = false; btn.textContent = 'Enter';
    }
  };
}

async function start() {
  app.innerHTML = '<div class="boot">Loading…</div>';
  try { S = (await api('load')).state; await loadEbay('watch'); render(); if (['calendar', 'alerts', 'notes'].includes(route().sec)) await loadEbay(route().sec); } catch (e) { if (token) app.innerHTML = `<div class="boot">Couldn't load: ${esc(e.message)}. <a href="" style="color:var(--link)">Retry</a></div>`; }
}

// keep in sync with other people's edits: poll while visible, and on returning to the tab
setInterval(() => { if (token && !document.hidden && !pending && !dragging && !document.querySelector('.overlay,.menu') && !composer?.text) load().catch(() => {}); }, POLL_MS);
document.addEventListener('visibilitychange', () => { if (token && !document.hidden && !pending) load().catch(() => {}); });

token ? start() : renderLogin();
