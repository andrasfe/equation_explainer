/* The phone: a window onto the board the Mac shows.
 *
 * The Mac is the source of truth. It publishes the board (the whole state on connect, then patches as it changes,
 * a few times a second while an answer streams) and runs every command the phone sends: writing on the board,
 * asking about a highlight, opening, closing or moving between panes, reading the next passage. The phone shows one
 * pane at a time (swipe left and right between them) and follows the Mac when it moves to another pane or board.
 *
 * In the iOS app the link is native (EE.phone.event / EE.phone.status come in, webkit.messageHandlers.ee goes out);
 * in Safari it is this page talking to the Mac's link server itself, after pairing with the code it shows.
 */
EE.phone = (() => {
  const { el, esc, clean, truncate, debounce } = EE.util;
  const R = EE.render, M = EE.model, A = EE.anchors, P = EE.pdf, DG = EE.diagram;
  const native = !!(window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.ee);
  const $ = (id) => document.getElementById(id);
  const BODY = '.card-body, .pdf-text';
  const CHIPS = [
    { q: 'How did you get to this?', mode: 'explain' },
    { q: 'Why is this true?', mode: 'explain' },
    { q: 'Explain this more simply.', mode: 'explain' },
    { q: 'Give a concrete numerical example.', mode: 'explain' },
    { q: 'Compute this explicitly.', mode: 'compute' },
  ];

  const st = {
    board: null,          // the board as the Mac has it: meta + threads with their cards
    cards: new Map(),     // card id -> card
    view: {},             // what the Mac shows: pane, drafts, model, busy
    macPane: null,        // the pane the Mac said last (to follow it only when it changes)
    pane: null,           // the pane shown here
    dirty: new Set(),     // cards to draw again
    link: 'connecting', name: '',
    mode: 'explain',
    anchor: null,         // the highlight to ask about
    swipedAt: 0,
  };
  const panes = new Map(); // thread id -> { root, head, body, list, cards: Map, pdf }

  // ------------------------------------------------------------ the link
  function call(name, args = {}) {
    if (native) return window.webkit.messageHandlers.ee.postMessage({ cmd: 'call', name, args });
    return fetch('/v1/cmd', { method: 'POST', credentials: 'same-origin', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ name, args }) })
      .then(async (r) => {
        const j = await r.json().catch(() => ({}));
        if (r.status === 401) { status({ state: 'unpaired' }); throw new Error('Not paired with the Mac.'); }
        if (!r.ok) throw new Error(j.error || `The Mac said ${r.status}.`);
        return j;
      });
  }
  const cmd = (name, args = {}) => call(name, { boardId: st.board && st.board.id, ...args }).catch((e) => { toast(e.message, 'error'); throw e; });

  /** The browser's own event stream (the iOS app runs its own and calls event()). */
  async function listen() {
    let wait = 500;
    for (;;) {
      try {
        status({ state: 'connecting' });
        const res = await fetch('/v1/events', { credentials: 'same-origin', cache: 'no-store' });
        if (res.status === 401) { status({ state: 'unpaired' }); return; }
        if (!res.ok || !res.body) throw new Error('HTTP ' + res.status);
        const reader = res.body.getReader();
        const dec = new TextDecoder();
        let buf = '';
        wait = 500;
        for (;;) {
          const { value, done } = await reader.read();
          if (done) break;
          buf += dec.decode(value, { stream: true });
          let i;
          while ((i = buf.indexOf('\n\n')) !== -1) {
            const block = buf.slice(0, i);
            buf = buf.slice(i + 2);
            const data = block.split('\n').filter((l) => l.startsWith('data: ')).map((l) => l.slice(6)).join('\n');
            if (data) event(data);
          }
        }
      } catch (e) { /* the Mac went away: try again */ }
      status({ state: 'offline' });
      await EE.util.sleep(wait);
      wait = Math.min(8000, wait * 2);
    }
  }

  function status({ state, name }) {
    st.link = state;
    if (name) st.name = name;
    const dot = $('link');
    dot.className = 'link-dot ' + state;
    dot.title = { connected: `Linked to ${st.name || 'the Mac'}`, connecting: 'Connecting to the Mac…', offline: 'The Mac is out of reach', unpaired: 'Not paired' }[state] || state;
    const banner = $('banner');
    if (state === 'offline') { banner.textContent = `Can't reach ${st.name || 'the Mac'}. Is it awake, on this Wi-Fi, with the phone link on? Trying again…`; banner.hidden = false; }
    else if (state === 'unpaired' && !native) { banner.hidden = true; showPairing(); }
    else banner.hidden = true;
    document.body.classList.toggle('offline', state !== 'connected');
  }

  /** An event from the Mac: hello, the whole state, or a patch. */
  function event(data) {
    let ev;
    try { ev = typeof data === 'string' ? JSON.parse(data) : data; } catch (e) { return; }
    if (ev.type === 'hello') { status({ state: 'connected', name: ev.name }); closeSheet('pair'); return; }
    if (ev.type === 'state') { applyState(ev); return; }
    if (ev.type === 'patch') {
      if (!st.board || st.board.id !== ev.boardId) return; // (the whole state of the new board is on its way)
      applyPatch(ev);
    }
  }

  function rebuild(meta, threads) {
    const b = { ...meta, threads: {} };
    for (const [tid, t] of Object.entries(threads)) {
      const { cardIds, ...rest } = t;
      b.threads[tid] = { ...rest, cards: cardIds.map((id) => st.cards.get(id)).filter(Boolean) };
    }
    return b;
  }

  function applyState(ev) {
    if (st.link !== 'connected') status({ state: 'connected' });
    const same = st.board && ev.board && st.board.id === ev.board.id;
    st.cards = new Map(Object.entries(ev.cards || {}));
    if (!same) { for (const p of panes.values()) destroyPane(p); panes.clear(); st.pane = null; st.macPane = null; }
    st.dirty = new Set(st.cards.keys());
    st.board = ev.board ? rebuild(ev.board, ev.threads || {}) : null;
    applyView(ev.view || {}, true);
    render();
  }

  function applyPatch(ev) {
    for (const [id, c] of Object.entries(ev.cards || {})) { st.cards.set(id, c); st.dirty.add(id); }
    st.board = rebuild(ev.board, ev.threads || {});
    applyView(ev.view || {}, false);
    render();
  }

  function applyView(v, fresh) {
    st.view = v;
    const path = st.board ? st.board.openPath : [];
    // follow the Mac when it moves to another pane (but not while the phone is being swiped)
    if (fresh || (v.pane !== st.macPane && Date.now() - st.swipedAt > 900)) {
      if (v.pane && path.includes(v.pane)) st.pane = v.pane;
    }
    st.macPane = v.pane;
    if (!path.includes(st.pane)) st.pane = path[path.length - 1] || null;
    // what is typed on the Mac shows here, unless it is being typed here
    const ta = $('cmp-input');
    if (document.activeElement !== ta && st.pane) {
      const d = (v.drafts || {})[st.pane] || '';
      if (ta.value !== d) { ta.value = d; autosize(); }
    }
  }

  // ------------------------------------------------------------ drawing
  function render() {
    const b = st.board;
    $('bar-title').textContent = b ? (EE.util.texToText(b.title) || (b.pdf ? b.pdf.name : 'A fresh board')) : st.link === 'connected' ? 'No board open on the Mac' : 'connecting…';
    document.body.classList.toggle('confidential', !!(b && b.confidential));
    const host = $('panes');
    if (!b) { host.replaceChildren(el('div', { class: 'empty' }, st.link === 'connected' ? 'Open a board on the Mac, or pick one with ☰.' : '')); renderDots(); return; }
    host.querySelector('.empty')?.remove();
    const path = b.openPath.filter((tid) => b.threads[tid]);
    for (const [tid, p] of panes) if (!path.includes(tid)) { destroyPane(p); panes.delete(tid); }
    path.forEach((tid, i) => {
      let p = panes.get(tid);
      if (!p) { p = buildPane(tid); panes.set(tid, p); }
      if (host.children[i] !== p.root) host.insertBefore(p.root, host.children[i] || null);
      updatePane(p, b.threads[tid], i);
    });
    st.dirty.clear();
    renderDots();
    renderComposer();
    showPane(st.pane, false);
    highlights();
  }

  function buildPane(tid) {
    const head = el('header', { class: 'pane-head' });
    const list = el('div', { class: 'cards' });
    const body = el('div', { class: 'pane-body' }, list);
    const root = el('section', { class: 'pane', 'data-thread': tid }, head, body);
    return { id: tid, root, head, body, list, cards: new Map(), sig: '', pdf: null };
  }

  function destroyPane(p) {
    if (p.pdf) p.pdf.destroy();
    p.root.remove();
  }

  /** replaceChildren, skipping the nulls (which it would write out as text). */
  const fill = (node, ...kids) => node.replaceChildren(...kids.filter((k) => k != null && k !== false));
  const isRead = (t) => !!(t && t.parentId === st.board.rootThreadId && t.anchor && t.anchor.para != null);

  function updatePane(p, t, i) {
    const b = st.board;
    const kids = M.descendants(b, t.id).length;
    const reader = b.reader || {};
    const sig = JSON.stringify([i, b.title, t.anchor && t.anchor.quote, t.title, kids, b.pdf && b.pdf.pages, isRead(t) && [reader.at, reader.n]]);
    if (sig !== p.sig) {
      p.sig = sig;
      if (i === 0) {
        const n = M.countBranches(b);
        fill(p.head, 
          el('span', { class: 'pane-kind' }, b.pdf ? '▤ the paper' : 'the original'),
          el('span', { class: 'spacer' }),
          el('span', { class: 'pane-meta' }, [b.pdf && b.pdf.pages ? `${b.pdf.pages} pages` : '', n ? `${n} side question${n > 1 ? 's' : ''}` : ''].filter(Boolean).join(' · ')),
          b.pdf ? el('button', { class: 'pane-btn', 'data-act': 'reader-start', title: 'Read the paper passage by passage' }, '¶ read') : null);
      } else {
        const read = isRead(t);
        fill(p.head, 
          read ? el('button', { class: 'pane-btn', 'data-act': 'reader-prev', 'aria-label': 'Previous passage' }, '‹') : null,
          el('div', { class: 'pane-quote' }, el('span', { class: 'tag-arrow' }, read ? `¶ ${t.anchor.para + 1}${reader.n ? ' of ' + reader.n : ''} ` : '↳ '),
            '“' + truncate(clean(t.anchor ? t.anchor.quote : t.title || ''), 70) + '”'),
          read ? el('button', { class: 'pane-btn', 'data-act': 'reader-next', 'aria-label': 'Next passage' }, '›') : null,
          kids ? el('span', { class: 'pane-meta' }, `${kids} deeper`) : null,
          el('button', { class: 'pane-btn close', 'data-act': 'close', 'data-thread': t.id, 'aria-label': 'Close this side question' }, '✕'));
      }
    }
    if (i === 0 && b.pdf) {
      mountPaper(p, b);
      paperChips(p, b);
      return;
    }
    const want = new Set(t.cards.map((c) => c.id));
    for (const [id, ce] of p.cards) if (!want.has(id)) { ce.remove(); p.cards.delete(id); }
    const stick = p.body.scrollHeight - p.body.scrollTop - p.body.clientHeight < 80;
    let prev = null;
    t.cards.forEach((c, k) => {
      let ce = p.cards.get(c.id);
      const fresh = !ce;
      if (fresh) { ce = el('article', { class: 'card', 'data-card': c.id }); p.cards.set(c.id, ce); }
      const at = prev ? prev.nextSibling : p.list.firstChild;
      if (ce !== at) p.list.insertBefore(ce, at);
      if (fresh || st.dirty.has(c.id) || ce._chips !== chipSig(c)) drawCard(ce, c, t, k);
      prev = ce;
    });
    if (!t.cards.length && i === 0) p.list.replaceChildren(el('div', { class: 'empty' }, 'A fresh board: write an equation or a question below.'));
    else p.list.querySelector(':scope > .empty')?.remove();
    if (stick) p.body.scrollTop = p.body.scrollHeight;
  }

  const chipSig = (c) => M.branchesOn(st.board, c.id).map((t) => t.id + (st.board.openPath.includes(t.id) ? '*' : '')).join(',');

  function drawCard(ce, c, t, k) {
    ce.className = `card card-${c.role}` + (c.status === 'streaming' ? ' is-streaming' : '') + (c.status === 'error' ? ' is-error' : '');
    const body = el('div', { class: 'card-body' });
    const extra = [];
    if (c.role === 'user') {
      let html = '';
      if (k === 0 && t.anchor && /^pdf(:|$)/.test(t.anchor.cardId)) {
        const pg = M.pageOf(t.anchor.cardId);
        html += `<blockquote class="anchor-quote paper-quote"><span class="paper-page">${pg ? 'p. ' + M.pagesLabel(t.anchor) : 'the paper'}</span> ${esc(pg ? t.anchor.quote : t.anchor.llmText || '')}</blockquote>`;
      } else if (k === 0 && t.anchor) html += `<blockquote class="anchor-quote">${R.markdown(t.anchor.llmText || t.anchor.quote || '')}</blockquote>`;
      html += `<div class="q-text">${R.markdown(c.text || '')}</div>`;
      body.innerHTML = html;
    } else if (c.role === 'assistant') {
      const { body: text, thinking } = R.splitThink(c.text || '');
      const dg = DG.extract(text, c.status === 'streaming');
      body.innerHTML = text ? DG.slots(R.markdown(dg.text)) : '';
      decorate(body, c);
      diagrams(body, c, dg.requests);
      const status = el('div', { class: 'card-status', 'data-noanchor': '' });
      if (c.status === 'streaming') {
        status.append(el('span', { class: 'chalk-dots' }, thinking || (!text && c.reasoning) ? 'thinking' : text ? 'writing' : 'picking up the chalk'),
          el('button', { class: 'link-btn', 'data-act': 'stop', 'data-card': c.id }, '■ stop'));
      } else if (c.status === 'error') status.append(el('span', { class: 'err' }, '⚠ ' + (c.error || 'Something went wrong')));
      else if (c.status === 'stopped') status.append(el('span', { class: 'muted' }, '(stopped)'));
      extra.push(status);
      if ((c.status === 'done' || c.status === 'stopped') && text.trim()) extra.push(poll(c));
    } else if (c.role === 'code') {
      const code = el('code', { class: 'language-python' });
      code.textContent = c.code || '';
      body.replaceChildren(el('pre', {}, code));
      decorate(body, c);
    }
    const chips = el('div', { class: 'card-branches', 'data-noanchor': '' }, M.branchesOn(st.board, c.id).map(chip));
    ce._chips = chipSig(c);
    ce.replaceChildren(body, ...extra, chips);
  }

  function chip(t) {
    const open = st.board.openPath.includes(t.id);
    const deeper = M.descendants(st.board, t.id).length;
    return el('button', { class: 'branch-chip' + (open ? ' open' : ''), 'data-act': open ? 'goto' : 'open', 'data-thread': t.id },
      el('span', { class: 'chip-arrow' }, open ? '→' : '↳'),
      el('span', { class: 'chip-quote' }, '“' + truncate(clean(t.anchor.quote), 28) + '”'),
      el('span', { class: 'chip-q' }, truncate(t.title || '', 40)),
      deeper ? el('span', { class: 'chip-deeper' }, `+${deeper}`) : null);
  }

  function poll(c) {
    const r = c.rating == null ? null : c.rating;
    return el('div', { class: 'card-poll', 'data-noanchor': '' },
      el('span', { class: 'poll-q' }, 'sank in?'),
      el('span', { class: 'poll-scale' }, Array.from({ length: 10 }, (_, i) => i + 1).map((n) =>
        el('button', { class: 'poll-n ' + (n <= 3 ? 'lo' : n <= 6 ? 'mid' : 'hi') + (r === n ? ' on' : ''), 'data-act': 'rate', 'data-card': c.id, 'data-n': n }, String(n)))));
  }

  /** Code blocks and their results, as the Mac shows them (read-only here). */
  function decorate(body, c) {
    let idx = 0;
    body.querySelectorAll('pre > code').forEach((code) => {
      const pre = code.parentElement;
      const lang = ((code.className.match(/language-([\w+-]+)/) || [])[1] || '').toLowerCase();
      const runnable = c.role === 'code' || /^(python|py|python3|sage|ipython)$/.test(lang) || (!lang && /(^|\n)\s*(import |from \w+ import|print\(|show\()/.test(code.textContent));
      const wrap = el('div', { class: 'code-block' + (runnable ? ' runnable' : '') });
      pre.replaceWith(wrap);
      if (runnable) {
        const i = idx++;
        if (c.edits && c.edits[i] != null) code.textContent = c.edits[i];
        wrap.append(el('div', { class: 'code-head', 'data-noanchor': '' }, el('span', { class: 'code-lang' }, 'python'),
          el('span', { class: 'spacer' }), (c.running || []).includes(i) ? el('span', { class: 'chalk-dots' }, 'running on the Mac') : null));
        try { window.hljs && hljs.highlightElement(code); } catch (e) { /* plain is fine */ }
        wrap.append(pre);
        const run = c.runs && c.runs[i];
        if (run) wrap.append(runOut(run));
      } else {
        try { window.hljs && hljs.highlightElement(code); } catch (e) { /* plain is fine */ }
        wrap.append(pre);
      }
    });
  }

  function runOut(run) {
    const failed = run.exitCode !== 0;
    const out = el('div', { class: 'code-out' + (failed ? ' failed' : '') },
      el('div', { class: 'out-head', 'data-noanchor': '' }, el('span', { class: 'out-label' }, '⇒ result'),
        el('span', { class: 'out-meta' }, `${((run.ms || 0) / 1000).toFixed(2)} s` + (failed ? ` · exit ${run.exitCode}` : ''))));
    if (run.stdout) out.append(el('div', { class: 'out-body', html: R.stdout(run.stdout) }));
    if (run.stderr) out.append(el('pre', { class: 'out-err', text: run.stderr }));
    (run.images || []).forEach((src) => out.append(el('img', { class: 'out-img', src, alt: 'figure' })));
    return out;
  }

  function diagrams(body, c, requests) {
    const all = c.diagrams || {};
    for (const key of Object.keys(all).filter((k) => k[0] === 'x').sort()) body.append(el('div', { class: 'diagram', 'data-dg': key, 'data-noanchor': '' }));
    for (const slot of body.querySelectorAll('.diagram[data-dg]')) {
      const key = slot.dataset.dg;
      const e = all[key];
      try {
        if (e && e.spec && !e.dismissed) slot.replaceChildren(el('figure', { class: 'dg-fig' }, DG.figure(e.spec)));
        else if (e && e.dismissed) slot.remove();
        else slot.replaceChildren(el('div', { class: 'dg-pending' }, el('span', { class: 'muted' }, '◇ ' + truncate(clean(requests[Number(key.slice(1))] || 'a diagram'), 120))));
      } catch (err) { slot.replaceChildren(el('div', { class: 'dg-pending err' }, '⚠ ' + err.message)); }
    }
  }

  // ------------------------------------------------------------ the paper
  function mountPaper(p, b) {
    if (p.pdf && p.pdf.file === b.pdf.file) return;
    if (p.pdf) p.pdf.destroy();
    p.root.classList.add('pane-paper');
    p.list.hidden = true;
    p.pdf = P.mount(p.body, b.pdf.file, { onPage: () => highlights(), onError: (e) => toast('The paper did not render fully: ' + e.message, 'error') });
  }

  function paperChips(p, b) {
    const ts = Object.values(b.threads).filter((t) => t.parentId === b.rootThreadId).sort((x, y) => x.createdAt - y.createdAt);
    const sig = ts.map((t) => t.id + (b.openPath.includes(t.id) ? '*' : '')).join(',');
    if (p._chips === sig) return;
    p._chips = sig;
    let box = p.root.querySelector('.paper-chips');
    if (!box) { box = el('div', { class: 'paper-chips card-branches', 'data-noanchor': '' }); p.head.after(box); }
    box.replaceChildren(...ts.slice(-30).reverse().map(chip));
    box.hidden = !ts.length;
  }

  /** Mark what the side questions are about, as the Mac does (colour behind the text). */
  function highlights() {
    if (!window.CSS || !CSS.highlights || !st.board) return;
    const on = new Highlight(), read = new Highlight();
    for (const p of panes.values()) {
      const bodies = p.pdf ? [...p.root.querySelectorAll('.pdf-page')].map((pg) => [pg.dataset.card, pg.querySelector('.pdf-text')]) :
        [...p.cards.entries()].map(([id, ce]) => [id, ce.querySelector('.card-body')]);
      for (const [cardId, body] of bodies) {
        if (!body) continue;
        for (const { t, a } of M.piecesOn(st.board, cardId)) {
          const r = A.rangeFor(body, a);
          if (r) (isRead(t) ? read : on).add(r);
        }
      }
    }
    CSS.highlights.set('ee-anchor', on);
    CSS.highlights.set('ee-read', read);
  }

  // ------------------------------------------------------------ panes: one at a time, swipe between them
  function renderDots() {
    const path = st.board ? st.board.openPath : [];
    $('dots').replaceChildren(...path.map((tid) => el('span', { class: 'dot' + (tid === st.pane ? ' on' : '') })));
    $('dots').hidden = path.length < 2;
  }

  function showPane(tid, smooth = true) {
    const p = tid && panes.get(tid);
    if (!p) return;
    const host = $('panes');
    const x = p.root.offsetLeft;
    if (Math.abs(host.scrollLeft - x) > 2) host.scrollTo({ left: x, behavior: smooth ? 'smooth' : 'auto' });
  }

  function onSwipe() {
    const host = $('panes');
    const i = Math.round(host.scrollLeft / Math.max(1, host.clientWidth));
    const tid = st.board && st.board.openPath[i];
    if (!tid || tid === st.pane) return;
    st.pane = tid;
    st.swipedAt = Date.now();
    st.macPane = tid; // the Mac will say so too: don't jump back meanwhile
    renderDots();
    renderComposer(true);
    cmd('pane', { threadId: tid }).catch(() => {});
  }

  // ------------------------------------------------------------ writing
  function renderComposer(loadDraft) {
    const b = st.board, t = b && st.pane && b.threads[st.pane];
    const ta = $('cmp-input');
    $('composer').hidden = !t;
    if (!t) return;
    const root = t.id === b.rootThreadId;
    ta.placeholder = root ? (b.pdf ? 'Ask about the whole paper…' : 'Write an equation or a question…') : isRead(t) ? 'Ask about this passage…' : 'Follow up on this side question…';
    $('composer').querySelector('.cmp-modes').hidden = root && !!b.pdf;
    if (loadDraft && document.activeElement !== ta) { ta.value = (st.view.drafts || {})[t.id] || ''; autosize(); }
  }

  function autosize() {
    const ta = $('cmp-input');
    ta.style.height = 'auto';
    ta.style.height = Math.min(ta.scrollHeight, 140) + 'px';
  }

  const sendDraft = debounce(() => {
    if (!st.pane || !st.board) return;
    call('draft', { boardId: st.board.id, threadId: st.pane, text: $('cmp-input').value }).catch(() => {});
  }, 120);

  /** `fast`: answer straight away, without the model thinking first. */
  async function submit(fast = false) {
    const ta = $('cmp-input');
    const text = ta.value.trim();
    if (!text || !st.pane || !st.board) return;
    const p = panes.get(st.pane);
    try {
      await cmd('send', { threadId: st.pane, text, mode: st.mode, fast, page: p && p.pdf ? p.pdf.currentPage() : undefined });
      ta.value = '';
      autosize();
      ta.blur();
    } catch (e) { /* toast shown */ }
  }

  // ------------------------------------------------------------ highlight to ask
  function captureSelection() {
    const sel = getSelection();
    if (!sel || !sel.rangeCount || sel.isCollapsed) return null;
    const range = sel.getRangeAt(0).cloneRange();
    const elOf = (n) => (n && n.nodeType === Node.TEXT_NODE ? n.parentElement : n);
    const sb = elOf(range.startContainer) && elOf(range.startContainer).closest(BODY);
    if (!sb || !sb.closest('#panes')) return null;
    const eb = elOf(range.endContainer) && elOf(range.endContainer).closest(BODY);
    if (eb !== sb) range.setEnd(sb, sb.childNodes.length);
    const cardEl = sb.closest('[data-card]');
    return cardEl ? A.capture(sb, range, cardEl.dataset.card) : null;
  }

  const onSelection = debounce(() => {
    const a = captureSelection();
    if (a) st.anchor = a;
    const bar = $('selbar');
    if (a) { $('sel-quote').textContent = '“' + truncate(a.quote, 60) + '”'; bar.hidden = false; }
    else if (!getSelection() || getSelection().isCollapsed) bar.hidden = true;
  }, 200);

  function openAsk() {
    const a = st.anchor;
    if (!a) return;
    const input = el('input', { class: 'chalk-input', placeholder: '…or ask your own question', autocomplete: 'off', enterkeyhint: 'send' });
    const ask = async (q, mode = 'explain', fast = false) => {
      if (!q.trim()) return;
      closeSheet();
      getSelection().removeAllRanges();
      $('selbar').hidden = true;
      try { await cmd('ask', { anchor: a, question: q, mode, fast }); } catch (e) { /* toast shown */ }
    };
    input.addEventListener('keydown', (e) => { if (e.key === 'Enter' && !e.isComposing) { e.preventDefault(); ask(input.value); } });
    const paper = /^pdf:/.test(a.cardId);
    sheet('ask', el('div', { class: 'ask' },
      el('div', { class: 'ask-quote' }, '“' + truncate(a.quote, 220) + '”'),
      el('div', { class: 'ask-chips' }, CHIPS.map((c) => el('button', { class: 'chip', onclick: () => ask(c.q, c.mode) }, c.q)),
        paper ? el('button', { class: 'chip read', onclick: () => { closeSheet(); $('selbar').hidden = true; cmd('readFrom', { anchor: a }).catch(() => {}); } }, '¶ Read on from here, passage by passage') : null),
      el('div', { class: 'ask-row' }, input, el('button', { class: 'chalk-btn', onclick: () => ask(input.value, 'explain', true) }, 'fast ⚡'),
        el('button', { class: 'chalk-btn primary', onclick: () => ask(input.value) }, 'ask ↳'))));
  }

  // ------------------------------------------------------------ sheets: boards, asking, pairing
  function sheet(kind, content) {
    const box = $('sheet');
    box.dataset.kind = kind;
    box.replaceChildren(el('div', { class: 'sheet-card' }, el('button', { class: 'sheet-close', onclick: () => closeSheet(), 'aria-label': 'Close' }, '✕'), content));
    box.hidden = false;
    box.onclick = (e) => { if (e.target === box && kind !== 'pair') closeSheet(); };
  }
  function closeSheet(kind) {
    const box = $('sheet');
    if (kind && box.dataset.kind !== kind) return;
    box.hidden = true;
    box.replaceChildren();
  }

  async function showBoards() {
    let data;
    try { data = await call('boards'); } catch (e) { toast(e.message, 'error'); return; }
    const rows = (data.boards || []).map((x) => el('button', { class: 'board-row' + (x.id === data.current ? ' on' : ''), onclick: async () => {
      closeSheet();
      try { await call('openBoard', { id: x.id }); } catch (e) { toast(e.message, 'error'); }
    } }, el('span', { class: 'board-title' }, (x.confidential ? '🔒 ' : '') + (EE.util.texToText(x.title) || 'Untitled')), el('span', { class: 'board-when' }, EE.util.relTime(x.updatedAt))));
    sheet('boards', el('div', { class: 'boards' },
      el('div', { class: 'sheet-title chalk-title' }, 'boards on ' + (st.name || 'the Mac')),
      el('button', { class: 'board-row new', onclick: async () => { closeSheet(); await call('newBoard').catch((e) => toast(e.message, 'error')); } }, '＋ new board'),
      rows.length ? rows : el('div', { class: 'muted' }, 'No boards yet.'),
      el('div', { class: 'muted small' }, st.view.model ? 'Answers come from ' + st.view.model + ' on the Mac.' : '')));
  }

  /** Safari only: pair this browser with the code the Mac shows. */
  function showPairing() {
    if ($('sheet').dataset.kind === 'pair' && !$('sheet').hidden) return;
    const input = el('input', { class: 'chalk-input code', inputmode: 'numeric', autocomplete: 'one-time-code', maxlength: 6, placeholder: '000000' });
    const msg = el('div', { class: 'muted small' });
    const go = async () => {
      msg.textContent = 'pairing…';
      try {
        const r = await fetch('/v1/pair', { method: 'POST', credentials: 'same-origin', headers: { 'content-type': 'application/json' },
          body: JSON.stringify({ code: input.value.trim(), device: (navigator.platform || 'Phone') + ' browser' }) });
        const j = await r.json().catch(() => ({}));
        if (!r.ok) { msg.textContent = j.error || 'That did not work.'; return; }
        closeSheet();
        listen();
      } catch (e) { msg.textContent = e.message; }
    };
    input.addEventListener('keydown', (e) => { if (e.key === 'Enter') go(); });
    sheet('pair', el('div', { class: 'pair' },
      el('div', { class: 'sheet-title chalk-title' }, 'pair with the Mac'),
      el('p', {}, 'On the Mac, open Board ▸ Phone Link… and type the 6-digit code shown there.'),
      el('div', { class: 'ask-row' }, input, el('button', { class: 'chalk-btn primary', onclick: go }, 'pair')), msg));
    setTimeout(() => input.focus(), 50);
  }

  let toastTimer = null;
  function toast(text, kind = '') {
    const t = $('toast');
    t.textContent = text;
    t.className = 'toast ' + kind;
    t.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { t.hidden = true; }, kind === 'error' ? 5000 : 3000);
  }

  // ------------------------------------------------------------ taps
  function onClick(e) {
    const btn = e.target.closest('[data-act]');
    if (!btn) return; // taps on text: see onTap
    const tid = btn.dataset.thread;
    switch (btn.dataset.act) {
      case 'open': cmd('open', { threadId: tid }).catch(() => {}); break;
      case 'goto': goPane(tid); break;
      case 'close': cmd('close', { threadId: tid }).catch(() => {}); break;
      case 'stop': cmd('stop', { cardId: btn.dataset.card }).catch(() => {}); break;
      case 'rate': cmd('rate', { cardId: btn.dataset.card, n: Number(btn.dataset.n) }).catch(() => {}); break;
      case 'reader-start': cmd('readerStart').catch(() => {}); break;
      case 'reader-next': cmd('readerStep', { dir: 1 }).catch(() => {}); break;
      case 'reader-prev': cmd('readerStep', { dir: -1 }).catch(() => {}); break;
      default: break;
    }
  }

  function goPane(tid) {
    st.pane = tid;
    st.swipedAt = Date.now();
    st.macPane = tid;
    showPane(tid);
    renderDots();
    renderComposer(true);
    cmd('pane', { threadId: tid }).catch(() => {});
  }

  // iOS sends no click for a tap on plain text (nothing there is "clickable"), so a tap is a short, still touch
  let down = null;
  function onDown(e) { down = e.isPrimary ? { x: e.clientX, y: e.clientY, t: Date.now() } : null; }
  function onUp(e) {
    const d = down;
    down = null;
    if (!d || !e.isPrimary || Date.now() - d.t > 450 || Math.hypot(e.clientX - d.x, e.clientY - d.y) > 10) return;
    if (e.target.closest('[data-act], button, a, input, textarea')) return;
    setTimeout(() => tapAnchor(e), 0); // after the tap has settled any selection
  }

  /** Tapping underlined text (a side question's quote) opens that side question, or moves to it if it is open — as a click does on the Mac. */
  function tapAnchor(e) {
    const sel = getSelection();
    if (!st.board || (sel && !sel.isCollapsed)) return;
    const tid = anchorAt(e.clientX, e.clientY);
    if (!tid) return;
    if (st.board.openPath.includes(tid)) goPane(tid);
    else cmd('open', { threadId: tid }).catch(() => {});
  }

  function anchorAt(x, y) {
    const pos = document.caretRangeFromPoint && document.caretRangeFromPoint(x, y);
    if (!pos) return null;
    const node = pos.startContainer.nodeType === 1 ? pos.startContainer : pos.startContainer.parentElement;
    const body = node && node.closest('.card-body, .pdf-text');
    const holder = body && body.closest('[data-card]');
    if (!holder) return null;
    // a passage highlighted inside the one being read wins over it
    const ps = M.piecesOn(st.board, holder.dataset.card).sort((p, q) => (p.t.anchor.para != null) - (q.t.anchor.para != null));
    for (const { t, a } of ps) {
      const r = A.rangeFor(body, a);
      if (r && r.isPointInRange(pos.startContainer, pos.startOffset)) return t.id;
    }
    return null;
  }

  function boot() {
    const host = $('panes');
    let t = null;
    host.addEventListener('scroll', () => { clearTimeout(t); t = setTimeout(onSwipe, 110); }, { passive: true });
    host.addEventListener('click', onClick);
    host.addEventListener('pointerdown', onDown, { passive: true });
    host.addEventListener('pointerup', onUp, { passive: true });
    host.addEventListener('pointercancel', () => { down = null; }, { passive: true });
    $('btn-boards').addEventListener('click', showBoards);
    $('sel-ask').addEventListener('click', openAsk);
    // keep the highlight's anchor when the tap on "ask" clears the selection
    $('sel-ask').addEventListener('pointerdown', (e) => e.preventDefault());
    document.addEventListener('selectionchange', onSelection);
    const ta = $('cmp-input');
    ta.addEventListener('input', () => { autosize(); sendDraft(); });
    ta.addEventListener('keydown', (e) => { if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); submit(); } });
    $('cmp-send').addEventListener('click', () => submit());
    $('cmp-fast').addEventListener('click', () => submit(true));
    for (const id of ['cmp-send', 'cmp-fast']) $(id).addEventListener('pointerdown', (e) => e.preventDefault()); // keep the keyboard up
    $('composer').querySelectorAll('.cmp-modes button').forEach((b) => b.addEventListener('click', () => {
      st.mode = b.dataset.mode;
      $('composer').querySelectorAll('.cmp-modes button').forEach((x) => x.classList.toggle('on', x === b));
    }));
    // the keyboard shrinks the visual viewport: keep the composer above it
    const vv = window.visualViewport;
    const fit = () => document.documentElement.style.setProperty('--vvh', (vv ? vv.height : window.innerHeight) + 'px');
    if (vv) vv.addEventListener('resize', fit);
    window.addEventListener('resize', () => { fit(); showPane(st.pane, false); });
    fit();
    document.body.classList.toggle('in-app', native);
    render();
    if (native) window.webkit.messageHandlers.ee.postMessage({ cmd: 'ready' }).catch(() => {});
    else listen();
  }

  /** A round trip through the link, for the iOS app's debug check: the board list, a swipe the Mac follows, a draft it shows. */
  async function check() {
    const out = {};
    const until = async (pred, ms = 5000) => { const end = Date.now() + ms; while (Date.now() < end) { if (pred()) return true; await EE.util.sleep(100); } return false; };
    out.connected = await until(() => st.link === 'connected' && !!st.board, 10000);
    if (!out.connected) return out;
    out.boards = ((await call('boards')).boards || []).length;
    if (st.board.pdf) out.paperDrawn = await until(() => !!document.querySelector('.pdf-page .pdf-canvas') && !!document.querySelector('.pdf-text span'), 15000);
    const path = st.board.openPath;
    out.panes = path.length;
    const first = path[0];
    $('panes').scrollTo({ left: 0 });
    out.swipeFollowed = await until(() => st.view.pane === first);
    const text = 'typed on the phone ' + Date.now().toString(36);
    await call('draft', { boardId: st.board.id, threadId: first, text });
    out.draftShown = await until(() => (st.view.drafts || {})[first] === text);
    await call('draft', { boardId: st.board.id, threadId: first, text: '' });
    out.title = $('bar-title').textContent;
    return out;
  }

  document.addEventListener('DOMContentLoaded', boot);
  return { event, status, st, call, render, captureSelection, check };
})();
