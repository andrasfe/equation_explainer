/* The phone link, on the Mac's side of the page.
 *
 * While a paired phone is watching (the native side says how many), the board is published to it: the whole state
 * when a phone connects or the Mac moves to another board, then patches (the board's outline, every thread without
 * its cards, the cards that changed, and what the Mac shows: its current pane and what is typed in each composer),
 * at most ~8 a second while an answer streams.
 *
 * The phone's commands run here, through the same functions a click on the Mac runs, so the model calls, the
 * confidential-board rules and saving all stay on the Mac.
 */
EE.remote = (() => {
  const B = EE.bridge;
  const app = () => EE.app;
  let watching = 0;
  let seq = 0;
  let timer = null;
  let lastAt = 0;
  let sent = { boardId: null, keys: new Map(), sig: '' };
  const GAP = 120; // ms between patches

  /** What decides whether a card has to be sent again. */
  function keyOf(c) {
    const S = app().S;
    return [S.ver.get(c.id) || 0, c.status || '', c.rating == null ? '' : c.rating, (c.text || c.code || '').length,
      c.runs ? JSON.stringify(c.runs).length : 0, c.diagrams ? JSON.stringify(c.diagrams).length : 0, c.edits ? JSON.stringify(c.edits).length : 0,
      S.running.size ? [...S.running.keys()].filter((k) => k.startsWith(c.id + ':')).join(',') : ''].join('|');
  }

  function cardOut(c) {
    const o = { ...c };
    // the model's scratch work stays on the Mac: the phone only needs to know there is some
    if (o.reasoning) o.reasoning = o.reasoning.length > 0 ? '…' : '';
    const S = app().S;
    if (S.running.size) o.running = [...S.running.keys()].filter((k) => k.startsWith(c.id + ':')).map((k) => Number(k.split(':')[1]));
    return o;
  }

  function threadOut(t) {
    const { cards, ...meta } = t;
    return { ...meta, cardIds: cards.map((c) => c.id) };
  }

  function boardOut(b) {
    return { id: b.id, title: b.title || '', openPath: b.openPath, rootThreadId: b.rootThreadId, pdf: b.pdf || null,
      reader: b.reader || null, confidential: !!b.confidential, createdAt: b.createdAt };
  }

  function view() {
    const S = app().S;
    const c = S.config || {};
    return { pane: app().currentPane(), drafts: Object.fromEntries(S.drafts), model: c.model ? `${c.provider} · ${c.model}` : '',
      busy: S.streams.size > 0, modes: Object.fromEntries(S.modes || []) };
  }

  /** The whole state of the board the Mac shows (JSON). */
  function snapshot() {
    const b = app().S.board;
    sent = { boardId: b ? b.id : null, keys: new Map(), sig: '' };
    if (!b) return JSON.stringify({ type: 'state', seq: ++seq, board: null, view: view() });
    const threads = {}, cards = {};
    for (const t of Object.values(b.threads)) {
      threads[t.id] = threadOut(t);
      for (const c of t.cards) { cards[c.id] = cardOut(c); sent.keys.set(c.id, keyOf(c)); }
    }
    const out = { type: 'state', seq: ++seq, board: boardOut(b), threads, cards, view: view() };
    sent.sig = JSON.stringify([out.board, threads, out.view]);
    return JSON.stringify(out);
  }

  function publish() {
    timer = null;
    lastAt = Date.now();
    if (!watching) return;
    const b = app().S.board;
    if (!b) return;
    if (b.id !== sent.boardId) { B.call('remoteSend', { json: snapshot() }).catch(() => {}); return; }
    const threads = {}, cards = {};
    let changedCards = 0;
    for (const t of Object.values(b.threads)) {
      threads[t.id] = threadOut(t);
      for (const c of t.cards) {
        const k = keyOf(c);
        if (sent.keys.get(c.id) !== k) { cards[c.id] = cardOut(c); sent.keys.set(c.id, k); changedCards++; }
      }
    }
    const meta = boardOut(b), v = view();
    const sig = JSON.stringify([meta, threads, v]);
    if (!changedCards && sig === sent.sig) return;
    sent.sig = sig;
    B.call('remoteSend', { json: JSON.stringify({ type: 'patch', seq: ++seq, boardId: b.id, board: meta, threads, cards, view: v }) }).catch(() => {});
  }

  /** Something on the board (or in a composer) changed: send it on soon. */
  function changed() {
    if (!watching || timer) return;
    timer = setTimeout(publish, Math.max(0, GAP - (Date.now() - lastAt)));
  }

  function clients(n) {
    const was = watching;
    watching = n || 0;
    if (watching && !was) sent = { boardId: null, keys: new Map(), sig: '' };
  }

  /** A command from a phone. */
  async function handle({ name, args = {} }) {
    const a = app(), S = a.S, b = S.board;
    const need = () => {
      if (!b) throw new Error('No board is open on the Mac.');
      if (args.boardId && args.boardId !== b.id) throw new Error('The Mac has moved to another board; the phone is following it.');
    };
    const thread = (tid) => {
      need();
      if (!b.threads[tid]) throw new Error('That side question is gone from the board.');
      return b.threads[tid];
    };
    let out = { ok: true };
    switch (name) {
      case 'snapshot': return { state: snapshot() };
      case 'send': {
        const t = thread(args.threadId || b.rootThreadId);
        const text = String(args.text || '');
        if (!text.trim()) throw new Error('Nothing to write.');
        a.setDraft(t.id, '');
        if (t.id === b.rootThreadId && b.pdf) a.askPaper(text, args.page);
        else a.send(t.id, text, ['explain', 'compute'].includes(args.mode) ? args.mode : 'explain', args.fast === true);
        break;
      }
      case 'ask': {
        need();
        if (!args.anchor || !args.anchor.cardId || !String(args.question || '').trim()) throw new Error('Highlight something and ask a question about it.');
        const anchor = { partial: [], context: '', ...args.anchor };
        if (!a.isPaperCard(anchor.cardId) && !EE.model.findCard(b, anchor.cardId)) throw new Error('That answer is gone from the board.');
        const th = a.askAbout(anchor, String(args.question), ['explain', 'compute'].includes(args.mode) ? args.mode : 'explain', args.fast === true);
        if (!th) throw new Error('Could not ask about that.');
        a.selectPane(th.id);
        out = { ok: true, threadId: th.id };
        break;
      }
      case 'readFrom': need(); await a.readFrom(args.anchor); break;
      case 'open': thread(args.threadId); a.openThread(args.threadId); a.selectPane(args.threadId); break;
      case 'close': thread(args.threadId); a.closeThread(args.threadId); break;
      case 'pane': {
        thread(args.threadId);
        if (!b.openPath.includes(args.threadId)) break;
        a.selectPane(args.threadId);
        a.revealColumn(args.threadId);
        break;
      }
      case 'draft': thread(args.threadId); a.setDraft(args.threadId, String(args.text || '')); break;
      case 'stop': need(); a.cancelCard(args.cardId); break;
      case 'rate': need(); if (!a.rateCard(args.cardId, args.n)) throw new Error('Only an answer can be rated.'); break;
      case 'readerStart': need(); await a.readerStart(); break;
      case 'readerStep': need(); await a.readerStep(args.dir < 0 ? -1 : 1); break;
      case 'readerSkip': need(); await a.readerSkip(); break;
      default: throw new Error('Unknown command ' + name);
    }
    changed();
    return out;
  }

  return { snapshot, changed, clients, handle, get watching() { return watching; } };
})();
