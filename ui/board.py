"""Drag-and-drop task board (Streamlit custom component v2, inline). Python sends the board as `data`;
the browser sends back one `event` trigger per action: move, reorder, add, addlist, open.
Light DOM (isolate_styles=False) because SortableJS touch dragging can't hit-test inside a shadow root;
every class is prefixed tb- so nothing leaks."""
import streamlit as st

CSS = """
.tb-wrap { --tb-accent: #b0384b; font-family: inherit; color: var(--st-text-color, #f5e9ec); }
.tb-cols { display: flex; gap: 12px; align-items: flex-start; overflow-x: auto; padding: 2px 2px 14px;
  scroll-snap-type: x proximity; -webkit-overflow-scrolling: touch; }
.tb-col { flex: 0 0 280px; max-height: 72vh; display: flex; flex-direction: column; scroll-snap-align: start;
  background: rgba(36, 18, 27, .78); border: 1px solid rgba(255,255,255,.08); border-radius: 12px; }
.tb-col.tb-done { background: rgba(28, 40, 32, .70); }
.tb-head { display: flex; align-items: center; gap: 8px; padding: 10px 12px 8px; cursor: grab; user-select: none;
  border-top: 3px solid var(--tb-accent); border-radius: 12px 12px 0 0; }
.tb-head:active { cursor: grabbing; }
.tb-name { font-weight: 600; flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.tb-count { font-size: .78rem; opacity: .65; background: rgba(255,255,255,.08); padding: 1px 8px; border-radius: 10px; }
.tb-donebadge { font-size: .72rem; color: #7fd49b; }
.tb-cards { flex: 1; overflow-y: auto; padding: 4px 8px; min-height: 44px; display: flex; flex-direction: column; gap: 8px; }
.tb-card { background: rgba(255,255,255,.06); border: 1px solid rgba(255,255,255,.08); border-left: 3px solid var(--tb-accent);
  border-radius: 9px; padding: 9px 10px; cursor: pointer; transition: background .12s, transform .12s; touch-action: manipulation; }
.tb-card:hover { background: rgba(255,255,255,.11); }
.tb-card:focus-visible { outline: 2px solid #f2a9b3; outline-offset: 1px; }
.tb-title { font-size: .92rem; line-height: 1.3; word-break: break-word; }
.tb-card.tb-isdone .tb-title { text-decoration: line-through; opacity: .6; }
.tb-meta { display: flex; align-items: center; gap: 6px; margin-top: 7px; flex-wrap: wrap; font-size: .74rem; }
.tb-meta:empty { display: none; }
.tb-due { padding: 1px 7px; border-radius: 9px; background: rgba(255,255,255,.08); }
.tb-due.overdue { background: #8e2a3d; color: #fff; }
.tb-due.soon { background: #a8741c; color: #fff; }
.tb-due.done { background: #2f6b47; color: #fff; }
.tb-note { opacity: .6; }
.tb-pic { margin-left: auto; width: 24px; height: 24px; border-radius: 50%; display: grid; place-items: center;
  font-size: .68rem; font-weight: 700; color: #fff; flex: 0 0 auto; }
.tb-foot { padding: 6px 8px 10px; }
.tb-addbtn { width: 100%; text-align: left; background: none; border: none; color: inherit; opacity: .7;
  padding: 7px 8px; border-radius: 8px; cursor: pointer; font: inherit; font-size: .88rem; }
.tb-addbtn:hover { background: rgba(255,255,255,.08); opacity: 1; }
.tb-composer textarea, .tb-newcol input { width: 100%; box-sizing: border-box; resize: none; font: inherit; font-size: .9rem;
  background: rgba(255,255,255,.95); color: #1b0f15; border: 2px solid var(--tb-accent); border-radius: 8px; padding: 8px; }
.tb-row { display: flex; gap: 6px; margin-top: 6px; align-items: center; }
.tb-ok { background: linear-gradient(135deg, #8e2a3d 0%, #c9524f 100%); color: #fff; border: none; border-radius: 8px;
  padding: 6px 12px; font: inherit; font-size: .85rem; cursor: pointer; }
.tb-x { background: none; border: none; color: inherit; opacity: .7; font-size: 1.2rem; cursor: pointer; padding: 2px 8px; }
.tb-hint { font-size: .72rem; opacity: .55; margin-left: auto; }
.tb-newcol { flex: 0 0 260px; background: rgba(255,255,255,.05); border: 1px dashed rgba(255,255,255,.2);
  border-radius: 12px; padding: 10px; }
.tb-ghost { opacity: .35; }
.tb-drag { transform: rotate(2deg); box-shadow: 0 10px 26px rgba(0,0,0,.5); opacity: .95 !important; }
.tb-empty { font-size: .8rem; opacity: .45; text-align: center; padding: 10px 0; }
@media (max-width: 640px) { .tb-col, .tb-newcol { flex-basis: 84vw; max-height: 65vh; } .tb-hint { display: none; } }
"""

HTML = """
<div class="tb-wrap"><div class="tb-cols"></div></div>
"""

JS = """
let sortableP = null;
const loadSortable = () => sortableP ??= import('https://cdn.jsdelivr.net/npm/sortablejs@1.15.6/+esm').then(m => m.default);
const STATE = new WeakMap();  // per mounted board: last rendered data, open composer, sortable instances

function h(tag, cls, text) {
  const el = document.createElement(tag);
  if (cls) el.className = cls;
  if (text != null) el.textContent = text;
  return el;
}

export default function (component) {
  const { data, parentElement, setTriggerValue } = component;
  const cols = parentElement.querySelector('.tb-cols');
  if (!cols || !data) return;
  let st = STATE.get(parentElement);
  if (!st) { st = { sig: '', open: null, sortables: [] }; STATE.set(parentElement, st); }
  const sig = JSON.stringify(data);
  if (sig === st.sig) return;
  st.sig = sig;
  const send = (ev) => setTriggerValue('event', { ...ev, nonce: Date.now() + Math.random() });

  // keep what's being typed across the re-render that follows each save
  const typing = cols.querySelector('.tb-composer textarea');
  const draft = typing ? typing.value : '';
  const scrollX = cols.scrollLeft;
  st.sortables.forEach(s => s.destroy());
  st.sortables = [];
  cols.replaceChildren();
  parentElement.querySelector('.tb-wrap').style.setProperty('--tb-accent', data.color || '#b0384b');

  for (const list of data.lists) {
    const col = h('div', 'tb-col' + (list.done ? ' tb-done' : ''));
    col.dataset.id = list.id;
    const head = h('div', 'tb-head');
    head.title = 'Drag to reorder lists';
    head.append(h('span', 'tb-name', list.name), h('span', 'tb-count', String(list.tasks.length)));
    if (list.done) head.append(h('span', 'tb-donebadge', '✓ done'));
    const cards = h('div', 'tb-cards');
    cards.dataset.list = list.id;
    for (const t of list.tasks) {
      const card = h('div', 'tb-card' + (t.done ? ' tb-isdone' : ''));
      card.dataset.id = t.id;
      card.tabIndex = 0;
      card.setAttribute('role', 'button');
      card.setAttribute('aria-label', 'Open task: ' + t.title);
      card.append(h('div', 'tb-title', t.title));
      const meta = h('div', 'tb-meta');
      if (t.due) meta.append(h('span', 'tb-due ' + (t.due_state || ''), '📅 ' + t.due));
      if (t.notes) meta.append(h('span', 'tb-note', '≡'));
      if (t.pic) {
        const pic = h('span', 'tb-pic', t.initials);
        pic.style.background = t.pic_color;
        pic.title = 'PIC: ' + t.pic;
        meta.append(pic);
      }
      card.append(meta);
      const open = () => send({ type: 'open', task: t.id });
      card.addEventListener('click', open);
      card.addEventListener('keydown', e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); open(); } });
      cards.append(card);
    }
    const foot = h('div', 'tb-foot');
    const showAdd = () => {
      const btn = h('button', 'tb-addbtn', '+ Add a card');
      btn.type = 'button';
      btn.onclick = () => { st.open = list.id; showComposer(''); };
      foot.replaceChildren(btn);
    };
    const showComposer = (text) => {
      const box = h('div', 'tb-composer');
      const ta = h('textarea');
      ta.rows = 2;
      ta.placeholder = 'Task title…';
      ta.value = text;
      const row = h('div', 'tb-row');
      const ok = h('button', 'tb-ok', 'Add');
      ok.type = 'button';
      const x = h('button', 'tb-x', '×');
      x.type = 'button';
      x.setAttribute('aria-label', 'Cancel');
      row.append(ok, x, h('span', 'tb-hint', 'Enter to add · Esc to close'));
      box.append(ta, row);
      foot.replaceChildren(box);
      const submit = () => {
        const title = ta.value.trim();
        if (!title) return;
        ta.value = '';
        send({ type: 'add', list: list.id, title });
      };
      ok.onclick = submit;
      x.onclick = () => { st.open = null; showAdd(); };
      ta.onkeydown = e => {
        if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); submit(); }
        if (e.key === 'Escape') { st.open = null; showAdd(); }
      };
      ta.focus();
    };
    if (st.open === list.id) showComposer(draft); else showAdd();
    col.append(head, cards, foot);
    cols.append(col);
  }

  const newCol = h('div', 'tb-newcol');
  const inp = h('input');
  inp.placeholder = '+ Add another list';
  inp.setAttribute('aria-label', 'New list name');
  inp.onkeydown = e => {
    if (e.key === 'Enter' && inp.value.trim()) { send({ type: 'addlist', name: inp.value.trim() }); inp.value = ''; }
  };
  newCol.append(inp);
  cols.append(newCol);
  cols.scrollLeft = scrollX;

  loadSortable().then(Sortable => {
    if (st.sig !== sig) return;  // a newer render already replaced this DOM
    // forceFallback: pointer-driven dragging, identical on mouse and touch (no native drag-image quirks);
    // tolerance 4px so a plain click still opens the card
    const common = { animation: 150, delay: 180, delayOnTouchOnly: true, forceFallback: true, fallbackTolerance: 4,
                     ghostClass: 'tb-ghost', chosenClass: 'tb-chosen', fallbackClass: 'tb-drag' };
    for (const el of cols.querySelectorAll('.tb-cards')) {
      st.sortables.push(Sortable.create(el, { ...common, group: 'tb-cards-' + data.project,
        onEnd: e => {
          if (e.from === e.to && e.oldIndex === e.newIndex) return;
          const prev = e.item.previousElementSibling, next = e.item.nextElementSibling;
          send({ type: 'move', task: +e.item.dataset.id, list: +e.to.dataset.list,
                 before: prev ? +prev.dataset.id : null, after: next ? +next.dataset.id : null });
        } }));
    }
    st.sortables.push(Sortable.create(cols, { ...common, handle: '.tb-head', draggable: '.tb-col',
      onEnd: e => {
        if (e.oldIndex === e.newIndex) return;
        send({ type: 'reorder', lists: [...cols.querySelectorAll('.tb-col')].map(c => +c.dataset.id) });
      } }));
  });
}
"""

_BOARD = st.components.v2.component('shapes_task_board', html=HTML, css=CSS, js=JS, isolate_styles=False)


def board(data, key, on_event):
    """Mount the board; on_event runs (before the script body) with st.session_state[key].event set."""
    return _BOARD(data=data, key=key, on_event_change=on_event)
