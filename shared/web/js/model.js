/* Board data model + LLM context construction.
 *
 * A board is a tree of threads. The root thread is the original conversation;
 * every other thread is a side question anchored on a highlighted span of a
 * card in its parent thread. Columns on screen = board.openPath.
 */
EE.model = (() => {
  const { uid } = EE.util;

  const SYSTEM = String.raw`You are "the Blackboard", a patient and rigorous tutor in mathematics, physics and quantum computing. You write on a chalkboard for a student who wants to understand every step.

How to write:
- Break explanations into short numbered steps. In each step show the equation (display math) and one or two sentences saying why it holds. Never skip algebra silently.
- Use Markdown. Write ALL mathematics in LaTeX: inline $...$ and display $$...$$ (never \( \) or \[ \]).
- Matrices: \begin{pmatrix} a & b \\ c & d \end{pmatrix}. Dirac notation: \ket{\psi}, \bra{\phi}, \braket{\phi|\psi}, outer products \ket{a}\bra{b}; tensor products \otimes; adjoints ^\dagger. Use only standard LaTeX commands.
- Define every symbol the first time it appears. Prefer clarity over length.
- Write the explanation directly. No stage directions or narration about chalk, the board or yourself.
- Do not include code (Python or any other language) unless the student explicitly asks for code, a script or a program. Explain with mathematics, and if numbers help, work a small example by hand.
- Finish with a single line starting with "**Key idea:**".`;

  const CODE = String.raw`

The student asked for code, so code is welcome in this answer. Use fenced \`\`\`python blocks. The student presses ▶ Execute to run them in a separate Python process with numpy, sympy, scipy, matplotlib and the helper module boardkit:
    from boardkit import *   # also gives sp, np, sqrt, pi, I, exp, Matrix, symbols, simplify, Rational
    ket('01'), ket('+'), bra('1'), I2, X, Y, Z, H, S, T, CNOT, CZ, SWAP, Rx(t), Ry(t), Rz(t), P(phi), U(theta, phi, lam)
    kron(A, B, ...), dag(A), braket(a, b), ketbra(a, b), qft(n), grover_diffusion(n), oracle(marked, n), probs(state),
    is_unitary(A), expval(op, state), density(state), ptrace(rho, keep), commutator(A, B)
    show(obj, label=r"...")   # prints LaTeX that renders on the board -- use it for every result
    show_state(state, label=r"\ket{\psi}")   # Dirac-notation form of a state vector
- Gates and states are sympy matrices: multiply with * (or @), never call them as functions unless you mean H(n) = H^{\otimes n}.
  Example:
    from boardkit import *
    psi = H * ket('0')
    show(psi, label=r"H\ket{0}")
    bell = CNOT * kron(H, I2) * ket('00')
    show_state(bell, label=r"\ket{\Phi^+}")
    show(probs(bell), label="P")
- Every code block must be self-contained (start with the import). Prefer exact sympy arithmetic.
- Never invent the output of code. Say "Press ▶ Execute to run it."`;

  const BRANCH = String.raw`

The student highlighted part of an earlier explanation and is asking a side question about exactly that part. Zoom in: answer only the side question, deriving the highlighted piece step by step from what came before. Do not repeat the whole earlier explanation.`;

  const PAPER_BRANCH = String.raw`

The student highlighted a passage of the paper and is asking about exactly that passage. Zoom in: explain it step by step (what it says, what its notation means, and why it holds or how it follows from what the paper establishes before it). Do not summarize the whole paper.`;

  const PAPER_WHOLE = String.raw`

The student is asking about the paper as a whole. Answer from the paper's text below, and point to the pages or sections you draw on.`;

  const PAPER_READ = String.raw`

The student is reading the paper with you one passage at a time (a few paragraphs that belong together); this is the passage you are on. Explain it in more detail and in easier terms than the paper does:
1. Start with its point, in one or two plain sentences: what this stretch of the paper is doing.
2. Then go through it idea by idea, in the paper's order: unpack the jargon, define every symbol, fill in the steps the authors skip, write any formula properly in LaTeX and say what it means, and add a small example or an intuition where it helps. Where the passage moves to a new step or a new paragraph, say how it connects to the one before.
3. Say briefly how it follows from what came before and why it is there.
The passage's text comes from the PDF, so symbols may be missing or garbled; restore them from the context and the page without remarking on it.
Stay with this passage. The next one comes when the student moves on, so do not explain what follows it. If it is only a heading, a caption, a list of references or a stray formula, say so in a line or two. Afterwards the student may ask about it; answer those questions, still about this passage.`;

  /** Page number of a paper anchor ("pdf:3" -> 3); null for the whole paper or an answer. */
  const pageOf = (cardId) => { const m = /^pdf:(\d+)$/.exec(cardId || ''); return m ? Number(m[1]) : null; };
  const isPaperAnchor = (a) => !!a && /^pdf(:|$)/.test(a.cardId || '');
  /** The pieces of an anchor, each on one card or page: a paragraph read over a page break has one per page
   *  (anchor.parts, each {cardId, start, end, quote}); anything else is its own single piece. */
  const pieces = (a) => (!a ? [] : a.parts && a.parts.length ? a.parts : [a]);
  /** The pages an anchor covers, for people: "3" or "3–4". */
  /** What the reader calls the unit an anchor reads: "passage", or "paragraph" on boards read before passages. */
  const unitOf = (a) => (a && a.unit === 'passage' ? 'passage' : 'paragraph');
  const pagesLabel = (a) => {
    const ns = [...new Set(pieces(a).map((x) => pageOf(x.cardId)).filter(Boolean))];
    return ns.length > 1 ? `${ns[0]}–${ns[ns.length - 1]}` : String(ns[0] || '');
  };

  /** The system-prompt section with the paper's text: around the highlighted page, or from the start for the whole paper. */
  function paperSection(paper, anchor) {
    const pages = (paper && paper.pages) || [];
    const L = ['', '', `THE PAPER. The student is reading the paper "${paper.title}"${paper.name && paper.name !== paper.title ? ` (${paper.name})` : ''}, shown on the left of the board, and asks about passages they highlight in it.`,
      'Its text, extracted from the PDF, follows. Mathematics extracted from a PDF is often garbled (lost sub- and superscripts, symbols out of order); reconstruct the intended formulas from the context and write them properly in LaTeX. Use the paper\'s own notation, and say which page or section something comes from when that helps. Where the paper does not say something, say so, then explain from general knowledge.'];
    if (!pages.length) return L.concat('(The text of the paper could not be extracted; work from the highlighted passage alone.)').join('\n');
    const clip = (t, n, tail) => (t.length <= n ? t : tail ? '…' + t.slice(t.length - n) : t.slice(0, n) + '…');
    const n = pageOf(anchor && anchor.cardId);
    const parts = [];
    if (n) {
      if (n > 1) parts.push([1, clip(pages[0], 2500)]);
      if (n > 2) parts.push([n - 1, clip(pages[n - 2], 1500, true)]);
      parts.push([n, clip(pages[n - 1] || '', 6000)]);
      if (n < pages.length) parts.push([n + 1, clip(pages[n], 1500)]);
    } else {
      let budget = 14000;
      const last = pages.length;
      for (let i = 1; i <= last && budget > 600; i++) {
        const t = clip(pages[i - 1], budget);
        parts.push([i, t]);
        budget -= t.length;
      }
      if (parts[parts.length - 1][0] < last) parts.push([last, clip(pages[last - 1], 2500)]);
    }
    for (const [i, t] of parts) L.push('', `--- page ${i} of ${pages.length}${i === n ? ' (the highlighted passage is on this page)' : ''} ---`, t);
    L.push('--- end of the excerpts ---');
    return L.join('\n');
  }

  const COMPUTE = String.raw`

COMPUTE MODE. The student wants the calculation done for them. Reply with:
1. One sentence saying what will be computed.
2. Exactly one \`\`\`python block (boardkit + sympy, exact arithmetic where possible) that performs the computation and prints every intermediate and final result with show(..., label=...).
3. A brief by-hand outline of the calculation in LaTeX (a few lines at most), then "Press ▶ Execute to run it."`;

  /** Did the student explicitly ask for code? (compute mode always counts) */
  const CODE_WORDS = /\b(code|coding|python|script|program|programme|snippet|implement(ation)?|simulat(e|ion)|numpy|sympy|scipy|qiskit|cirq|jupyter|notebook|matplotlib|plot)\b/i;
  const wantsCode = (text) => CODE_WORDS.test(String(text || ''));

  // ------------------------------------------------------------------ learner model
  /** How much to recap a topic, from its 1-10 sink-in score (higher score, less recap). */
  function recapRule(score) {
    const m = Number(score) || 1;
    if (m <= 3) return 'recap the essentials before relying on it: a condensed, higher-level refresher (key definitions and the one or two equations that matter, from a fresh angle), not a re-derivation';
    if (m <= 6) return 'a brief reminder (a sentence or two) when it comes up';
    if (m <= 8) return 'mention it by name, no recap';
    return 'treat as known';
  }

  /** The student's notes as prompt lines, oldest first (so the newest has the last word), newest kept if over budget. */
  function notesLines(notes, budget = 4000) {
    const out = [];
    for (const n of (notes || []).slice().sort((a, b) => b.createdAt - a.createdAt)) {
      const text = String(n.text || '').trim().replace(/\s*\n\s*/g, ' ');
      if (!text) continue;
      budget -= text.length;
      if (budget < 0 && out.length) break;
      out.unshift(`- (${new Date(n.createdAt).toISOString().slice(0, 10)}) ${text}`);
    }
    return out;
  }

  /** The system-prompt section that adapts explanations to where the student stands. */
  function learnerSection(learner) {
    if (!learner) return '';
    const { profile, items, notes } = learner;
    const L = ['', '', 'THE STUDENT. Adapt the level of this explanation to where the student stands.',
      'After every explanation the student rates "did this sink in?" from 1 (not at all) to 10 (fully). Unrated explanations count as 1.'];
    if (profile) {
      const o = profile.overall || {};
      L.push(`Overall level: ${o.level}/10. ${o.summary || ''}`.trim());
      if (o.pitch) L.push(`How to pitch: ${o.pitch}`);
      const topics = (profile.topics || []).slice().sort((a, b) => a.mastery - b.mastery).slice(0, 30);
      if (topics.length) {
        L.push('Topic mastery from the last holistic assessment:');
        for (const t of topics) L.push(`- ${t.name}: ${t.mastery}/10, ${recapRule(t.mastery)}`);
      }
      for (const g of (profile.guidance || []).slice(0, 6)) L.push(`- ${g}`);
    } else {
      L.push('No holistic assessment yet. Pitch at a solid undergraduate level and define terms.');
    }
    if (items && items.length) {
      L.push(profile ? 'Asked since that assessment, with sink-in scores:' : 'Asked so far, with sink-in scores:');
      for (const it of items) {
        const where = it.quote ? ` (side question about "${EE.util.truncate(EE.util.clean(it.quote), 60)}")` : '';
        L.push(`- "${EE.util.truncate(EE.util.texToText(it.q), 140)}"${where}: ${it.rating}/10${it.rated ? '' : ' (unrated)'}, ${recapRule(it.rating)}`);
      }
    }
    L.push('Rule: when this explanation depends on a topic listed above, scale the recap to its score. The lower the score, the more you recap, always as a condensed higher-level refresher rather than a repeat. The higher the score, the less recap; at 9-10 assume it is known.');
    const own = notesLines(notes);
    if (own.length) {
      L.push('', "THE STUDENT'S OWN DIRECTIONS. The student wrote these notes about their background and how they want things presented. Follow them in every explanation. They take priority over the profile, the scores and the recap rule above; where two notes disagree, the newer one wins.");
      L.push(...own);
    }
    L.push('Never mention these scores, this profile or these notes to the student; just teach accordingly.');
    return L.join('\n');
  }

  /** Every answered question across boards, with its sink-in rating (unrated = 1). */
  function evidence(boards) {
    const out = [];
    for (const b of boards) {
      const threads = Object.values(b.threads || {}).sort((x, y) => x.createdAt - y.createdAt);
      for (const t of threads) {
        t.cards.forEach((c, k) => {
          if (c.role !== 'user') return;
          const ans = t.cards.slice(k + 1).find((x) => x.role === 'assistant');
          if (!ans || ans.status === 'streaming' || ans.status === 'error' || !EE.render.splitThink(ans.text).body.trim()) return;
          out.push({
            boardId: b.id, board: b.title || 'Untitled board', cardId: c.id, answerId: ans.id,
            q: c.text, quote: k === 0 && t.anchor ? t.anchor.quote : null, side: !!t.parentId,
            rating: ans.rating != null ? ans.rating : 1, rated: ans.rating != null,
            at: Math.max(c.createdAt || 0, ans.ratedAt || 0),
            gist: EE.diagram.plain(EE.render.splitThink(ans.text).body).replace(/```[\s\S]*?```/g, ' ').replace(/\s+/g, ' ').slice(0, 260),
          });
        });
      }
    }
    return out;
  }

  /** Fingerprint of everything a level-set reads; a new rating or note makes the profile stale. */
  const evidenceHash = (items, notes) => EE.util.hash(items.map((i) => `${i.cardId}:${i.rated ? i.rating : 'u'}`).join('|') +
    ((notes || []).length ? '#' + notes.map((n) => `${n.id}:${n.text}`).join('|') : '')).toString(36);

  const LEVELSET_SYSTEM = String.raw`You assess a student's understanding for an adaptive tutoring app (a "blackboard") covering mathematics, physics and quantum computing. You receive every question the student asked, grouped by board (one study session each), including side questions they asked about highlighted parts of explanations, and the student's own rating of each explanation: "did this sink in?" from 1 (not at all) to 10 (fully). Unrated explanations count as 1, because the student has not confirmed understanding.

Build a learner profile:
- topics: the concepts the student has worked on, granular enough to be useful (for example "partial trace", "Pauli decomposition of a density matrix", "Heisenberg XXX Hamiltonian", not "quantum computing"). Merge duplicates. At most 30.
- mastery (1-10) per topic comes from the sink-in ratings of the explanations involving it, weighted toward the most recent. Never put a topic above the ratings that support it: a topic whose explanations are all unrated stays at 1. Repeated side questions such as "how did you get this?" about the same idea indicate a gap.
- overall.level (1-10): where the student stands overall. overall.summary: two or three sentences. overall.pitch: concrete advice on vocabulary, rigor, pace and which prerequisites to recap.
- reinforce: topics worth weaving back in when they are relevant.
- guidance: up to 6 short imperative instructions for the tutor that writes the explanations.
If a previous profile is given, update it with the new evidence instead of starting over.

The student may also have written notes about their own background and how they want things presented. They are authoritative: overall.pitch and guidance must carry them out and never contradict them (where two notes disagree, the newer one wins), and a self-declared weak area must not be rated high without strong sink-in ratings to back it.

Respond with ONLY a JSON object, no prose and no code fences, of this shape:
{"overall":{"level":3,"summary":"...","pitch":"..."},"topics":[{"name":"...","mastery":2,"evidence":"..."}],"reinforce":["..."],"guidance":["..."]}`;

  /** Chat messages for a holistic level-set across all boards. */
  function levelSetMessages(boards, previous, notes) {
    const items = evidence(boards);
    const byBoard = new Map();
    for (const it of items) {
      if (!byBoard.has(it.boardId)) byBoard.set(it.boardId, { title: it.board, items: [] });
      byBoard.get(it.boardId).items.push(it);
    }
    const lines = [];
    const ordered = [...byBoard.values()].sort((a, b) => a.items[0].at - b.items[0].at);
    let budget = 120000;
    for (const g of ordered) {
      lines.push(`\nBOARD "${EE.util.texToText(g.title)}" (${new Date(g.items[0].at).toISOString().slice(0, 10)})`);
      for (const it of g.items) {
        const where = it.side ? `side question${it.quote ? ` about "${EE.util.truncate(EE.util.clean(it.quote), 80)}"` : ''}` : 'question';
        const line = `- ${where}: "${EE.util.truncate(it.q, 400)}" -> sink-in ${it.rating}/10${it.rated ? '' : ' (unrated)'}\n  answer gist: ${it.gist}`;
        budget -= line.length;
        if (budget < 0) break;
        lines.push(line);
      }
    }
    const prev = previous ? JSON.stringify({ overall: previous.overall, topics: previous.topics, reinforce: previous.reinforce, guidance: previous.guidance }) : '(none)';
    const own = notesLines(notes, 8000);
    const said = own.length ? `\n\nThe student's own notes (oldest first):\n${own.join('\n')}` : '';
    const user = `Previous profile: ${prev}${said}\n\nEvidence (${items.length} answered questions, ${items.filter((i) => i.rated).length} rated):${lines.join('\n')}\n\nReturn the JSON profile now.`;
    return { messages: [{ role: 'system', content: LEVELSET_SYSTEM }, { role: 'user', content: user }], items };
  }

  /** Make near-JSON parseable: raw newlines, trailing commas, and LaTeX backslashes that are not valid escapes. */
  function repairJson(text) {
    return text
      .replace(/[\n\r\t]/g, ' ')
      .replace(/,\s*([}\]])/g, '$1')
      .replace(/\\(\\|u[0-9a-fA-F]{4}|["\/]|[bfnrt](?![a-zA-Z]))|\\/g, (m, ok) => (ok !== undefined ? m : '\\\\'));
  }

  /** Parse and sanity-check the level-set model's JSON. Throws on garbage. */
  function parseProfile(text) {
    const body = EE.render.splitThink(text).body;
    const a = body.indexOf('{'), b = body.lastIndexOf('}');
    if (a === -1 || b <= a) throw new Error('The level-set model did not return JSON.');
    const json = body.slice(a, b + 1);
    let raw;
    try {
      raw = JSON.parse(json);
    } catch (e) {
      raw = JSON.parse(repairJson(json)); // models love writing \rho inside JSON strings
    }
    const clamp = (n) => Math.min(10, Math.max(1, Math.round(Number(n) || 1)));
    const str = (x) => (typeof x === 'string' ? x.trim() : '');
    const topics = (Array.isArray(raw.topics) ? raw.topics : [])
      .filter((t) => t && str(t.name))
      .map((t) => ({ name: str(t.name), mastery: clamp(t.mastery), evidence: str(t.evidence) }))
      .slice(0, 30);
    const o = raw.overall || {};
    return {
      overall: { level: clamp(o.level), summary: str(o.summary), pitch: str(o.pitch) },
      topics,
      reinforce: (Array.isArray(raw.reinforce) ? raw.reinforce : []).map(str).filter(Boolean).slice(0, 12),
      guidance: (Array.isArray(raw.guidance) ? raw.guidance : []).map(str).filter(Boolean).slice(0, 6),
    };
  }

  // ------------------------------------------------------------------ board summary
  const SUMMARY_SYSTEM = String.raw`You write a short study summary of one session on a blackboard tutoring app for mathematics, physics and quantum computing. A session is a tree: the main question and its follow-ups, plus side questions the student asked about highlighted parts of an explanation, sometimes several levels deep. Every question carries a tag such as [Q3].

The summary helps the student reinforce what they learned, so keep it high level: the essence of each idea and how the ideas connect, not the derivations. Write Markdown with all mathematics in LaTeX ($...$ inline, $$...$$ display). Use at most one short display equation per idea, and only where the equation is the idea.

Use exactly these sections:
### The big picture
Two or three sentences: what the main question asked, and the answer in essence.
### Key ideas
Three to eight bullets in a logical order, which need not be the order asked. Each bullet starts with the idea's name in bold, then one or two sentences on its essence. Fold every follow-up and side question into the idea it served.
### Check yourself
Two or three short questions the student should now be able to answer. Do not answer them.

Links: point back to the questions with Markdown links whose target is the tag, for example [why the phase lands on the control](#Q4). Link the words that name the idea, or add a short link at the end of the bullet. Use only tags from the session and link every side question at least once. Always write a link as [a few words](#Q4); never write a bare tag such as [Q4] or (Q1, Q5).

After each explanation the student rated "did this sink in?" from 1 to 10; unrated counts as 1. Give ideas from low-rated explanations a little more room and a plain-language restatement; for ideas rated 8 or more, one line is enough. Never mention ratings, tags or the app.

No code. No preamble and no closing remarks. Stay under about 350 words.`;

  /** An answer squeezed for the summary prompt: code out, and its "Key idea" line kept even when the rest is cut. */
  function condense(body, cap) {
    body = EE.diagram.plain(body);
    const text = body.replace(/```[\s\S]*?```/g, ' [code] ').replace(/\s+/g, ' ').trim();
    if (text.length <= cap) return text;
    const key = ((body.match(/\*\*Key idea[^\n]*/i) || [''])[0]).replace(/\s+/g, ' ').trim();
    return EE.util.truncate(text, Math.max(240, cap - key.length - 3)) + (key ? ' … ' + key : '');
  }

  /** Every question on a board, depth first in board order: [{tag, threadId, cardId, side}]. */
  function boardQuestions(board) {
    const out = [];
    const seen = new Set();
    const walk = (t, depth, emit) => {
      if (!t || seen.has(t.id)) return;
      seen.add(t.id);
      t.cards.forEach((card, k) => {
        emit(t, card, k, depth);
        for (const b of branchesOn(board, card.id)) walk(b, depth + 1, emit);
      });
    };
    const visit = (emit) => {
      seen.clear();
      walk(board.threads[board.rootThreadId || 'root'], 0, emit);
      // side questions whose highlighted card is gone still belong to the board
      for (const t of Object.values(board.threads).sort((a, b) => a.createdAt - b.createdAt)) if (t.parentId) walk(t, 1, emit);
    };
    visit((t, card, k) => {
      if (card.role === 'user') out.push({ tag: 'Q' + (out.length + 1), threadId: t.id, cardId: card.id, side: k === 0 && !!t.parentId });
    });
    return { list: out, visit };
  }

  const answerBody = (card) => (card.role === 'assistant' && card.status !== 'error' && card.status !== 'streaming'
    ? EE.render.splitThink(card.text).body.trim() : '');

  /**
   * One board as a tagged transcript for the summary and the recap: every question ([Q1], [Q2], ...) in tree order,
   * each answer squeezed to fit `budget` characters in all, with its sink-in rating; plus the tag -> question map.
   */
  function boardTranscript(board, paper, { budget = 36000, min = 500, max = 4000 } = {}) {
    const { list, visit } = boardQuestions(board);
    const byCard = new Map(list.map((q) => [q.cardId, q]));
    let answers = 0;
    visit((t, card) => { if (answerBody(card)) answers++; });
    const cap = Math.min(max, Math.max(min, Math.floor(budget / Math.max(1, answers))));
    const { truncate, clean, texToText } = EE.util;
    const lines = [paper ? `PAPER "${paper.title}" (the session was spent reading it; the side questions are about passages highlighted in it)`
      : `BOARD "${texToText(board.title) || 'Untitled'}"`, ''];
    visit((t, card, k, depth) => {
      const pad = '  '.repeat(depth);
      if (card.role === 'user') {
        const q = byCard.get(card.id);
        const pg = t.anchor && pageOf(t.anchor.cardId);
        const what = q.side && isPaperAnchor(t.anchor) && t.anchor.para != null ? `${unitOf(t.anchor)} ${t.anchor.para + 1} of the paper, read together (p. ${pagesLabel(t.anchor) || pg}): "${truncate(clean(t.anchor.quote || ''), 160)}"`
          : q.side && isPaperAnchor(t.anchor) ? (pg ? `question about a passage of the paper (p. ${pg}): "${truncate(clean(t.anchor.quote || ''), 160)}"` : 'question about the whole paper')
          : q.side ? `side question about "${truncate(clean((t.anchor && (t.anchor.llmText || t.anchor.quote)) || ''), 160)}"`
          : !t.parentId && k === 0 ? 'main question' : 'follow-up';
        lines.push(`${pad}[${q.tag}] ${what}: ${truncate(card.text, 600)}`);
      } else if (card.role === 'assistant') {
        const body = answerBody(card);
        if (!body) return;
        const run = card.runs && card.runs[0];
        lines.push(`${pad}answer (${card.rating != null ? `sink-in ${card.rating}/10` : 'unrated'}): ${condense(body, cap)}` +
          (run && run.stdout ? ` [its code ran and printed: ${truncate(run.stdout, 240)}]` : ''));
      } else if (card.role === 'code') {
        const run = card.runs && card.runs[0];
        lines.push(`${pad}(the student ran their own Python: ${truncate(card.code, 200)}${run && run.stdout ? ` -> ${truncate(run.stdout, 200)}` : ''})`);
      }
    });
    const refs = {};
    for (const q of list) refs[q.tag] = { threadId: q.threadId, cardId: q.cardId, side: q.side };
    return { lines, list, refs };
  }

  /** Chat messages for a study summary of one board, plus the tag -> question map its links point to. */
  function summaryMessages(board, notes, paper) {
    const { lines, list, refs } = boardTranscript(board, paper);
    const own = notesLines(notes);
    const system = SUMMARY_SYSTEM + (paper
      ? '\n\nThis session was spent reading a paper; most questions are about passages the student highlighted in it. In "The big picture", say in a sentence what the paper is about, then what the student explored in it.'
      : '') + (own.length
      ? "\n\nTHE STUDENT'S OWN DIRECTIONS on how they want things presented (oldest first; the newer note wins). Follow them where they apply to a summary, while keeping it short:\n" + own.join('\n')
      : '');
    const user = `${lines.join('\n')}\n\nWrite the summary now. The tags are ${list.map((q) => q.tag).join(', ')}.`;
    return { messages: [{ role: 'system', content: system }, { role: 'user', content: user }], refs, questions: list.length, sides: list.filter((q) => q.side).length };
  }

  // ------------------------------------------------------------------ recap (a detailed write-up of one board)
  const RECAP_SYSTEM = String.raw`You write a detailed recap of one study session on a blackboard tutoring app for mathematics, physics and quantum computing. A session is a tree: the main question and its follow-ups, plus side questions the student asked about highlighted parts of an explanation, sometimes several levels deep. Every question carries a tag such as [Q3].

The recap is a thorough, self-contained explanation of the topic that covers everything the student learned in the session, written so they can study from it later without the board. Organise it by the logic of the topic, not by the order of the questions, and fold every follow-up and side question into the place where it belongs.

Put the weight where the student struggled. These signals say what was unclear:
- After each explanation the student rated "did this sink in?" from 1 to 10; unrated counts as 1. A low rating means the explanation did not land.
- A side question about a highlighted passage means that passage was unclear; a chain of side questions on the same spot, or questions like "how did you get this?" or "why?", means a real gap.
- Topics the student is weak at overall, when listed.
For every unclear point: explain it again from the ground up, more slowly and differently from the original answer. Fill in every skipped step of the derivation, give the intuition, a small concrete example, and name the misconception that probably caused the confusion. Mark these places with a blockquote that starts with **Where it got tricky:**. Ideas rated 8 or more need only a short, precise statement.

Write Markdown with all mathematics in LaTeX ($...$ inline, $$...$$ display). Use exactly this outline:
## Overview
A paragraph: what the session set out to understand and the answer in essence.
## (one section per main idea, with a descriptive heading)
Explanations, derivations, worked examples and the tricky points, in a logical order.
## Key formulas
A compact list of the formulas that matter, each with one line on what it means.
## Still worth practising
Two to five bullets on what is still the weakest, each with a concrete exercise to try. Do not solve them.

Links: point back to the questions with Markdown links whose target is the tag, for example [the controlled phase](#Q4), where a passage answers or revisits that question. Use only tags from the session; never write a bare tag such as [Q4].

Be complete and precise rather than short: as long as the material needs. No code unless it is the clearest way to state a fact. Never mention ratings, tags or the app. No preamble and no closing remarks.`;

  /** Chat messages for a detailed recap of one board, plus the tag -> question map its links point to. */
  function recapMessages(board, notes, paper, profile) {
    const { lines, list, refs } = boardTranscript(board, paper, { budget: 70000, min: 800, max: 8000 });
    const own = notesLines(notes);
    const weak = ((profile && profile.topics) || []).filter((t) => t.mastery <= 5).sort((a, b) => a.mastery - b.mastery).slice(0, 12);
    const system = RECAP_SYSTEM + (paper
      ? `\n\nThis session was spent reading the paper "${paper.title}"; most questions are about passages the student highlighted in it. In the overview, say what the paper is about; the recap explains the paper's ideas as far as the session explored them.`
      : '') + (own.length
      ? "\n\nTHE STUDENT'S OWN DIRECTIONS on how they want things presented (oldest first; the newer note wins). Follow them:\n" + own.join('\n')
      : '');
    const user = `${lines.join('\n')}\n\n` +
      (weak.length ? `Topics the student is weak at overall (mastery out of 10): ${weak.map((t) => `${t.name} ${t.mastery}/10`).join('; ')}.\n\n` : '') +
      `Write the recap now. The tags are ${list.map((q) => q.tag).join(', ')}.`;
    return { messages: [{ role: 'system', content: system }, { role: 'user', content: user }], refs, questions: list.length, sides: list.filter((q) => q.side).length };
  }

  // ------------------------------------------------------------------ lessons learned (one board's session)
  const LESSONS_SYSTEM = String.raw`You write the "lessons learned" of one study session on a blackboard tutoring app for mathematics, physics and quantum computing. A session is one board: the main question and its follow-ups, plus side questions the student asked about highlighted parts of an explanation, sometimes several levels deep. You receive the questions with the answers they got.

The lessons distil the THEORY those answers taught: concepts, definitions, principles, theorems and identities, why they hold, and how the ideas connect. Leave out derivation steps, worked numbers, code and program output, anything about a specific exercise that does not generalise, and anything about the app or the student.

Write Markdown with all mathematics in LaTeX ($...$ inline, $$...$$ display). Organise them by topic, never by question, and put related topics next to each other:
### A topic name
- **The idea's name** — one to three sentences on its essence: what it says and why it is true or why it matters. Add a key formula only where the formula is the idea.

When you are given the lessons so far, return ALL the lessons updated with the new answers: keep every lesson already there (reword only to merge a new insight into it or to correct it), fold each new lesson into the topic it belongs to, add a topic when none fits, and never repeat a lesson. Questions that teach nothing new change nothing.

Be concise: a high-level reference the student can review in a few minutes. No preamble, no closing remarks, no "check yourself" questions; reply with the lessons only.`;

  /** Every answered question on a board, oldest first: [{key, q, quote, page, side, answer, at}] (key = the question's card id). */
  function lessonItems(board) {
    const out = [];
    for (const t of Object.values(board.threads || {})) {
      t.cards.forEach((c, k) => {
        if (c.role !== 'user') return;
        const ans = t.cards.slice(k + 1).find((x) => x.role === 'assistant');
        const body = ans ? answerBody(ans) : '';
        if (!body) return;
        const side = k === 0 && !!t.parentId;
        out.push({
          key: c.id, q: c.text, side, answer: body, at: c.createdAt || 0,
          quote: side && t.anchor ? (isPaperAnchor(t.anchor) && !pageOf(t.anchor.cardId) ? 'the whole paper' : t.anchor.quote || '') : '',
          page: side && t.anchor ? (t.anchor.parts ? pagesLabel(t.anchor) : pageOf(t.anchor.cardId)) : null,
          para: side && t.anchor && t.anchor.para != null ? t.anchor.para : null,
          unit: side && t.anchor && t.anchor.para != null ? unitOf(t.anchor) : null,
        });
      });
    }
    return out.sort((x, y) => x.at - y.at);
  }

  /** The answered questions on a board its lessons have not read yet. */
  function newLessonItems(board, lessons) {
    const seen = new Set((lessons && lessons.seen) || []);
    return lessonItems(board).filter((it) => !seen.has(it.key));
  }

  /** The next batch of unread questions that fits one request (at least one), oldest first. */
  function lessonBatch(items, budget = 40000, cap = 3500) {
    const out = [];
    let used = 0;
    for (const it of items) {
      const size = Math.min(cap, it.answer.length) + Math.min(600, it.q.length) + 200;
      if (out.length && used + size > budget) break;
      out.push(it);
      used += size;
    }
    return out;
  }

  /** Chat messages that fold a batch of new questions and answers into a board's lessons so far. */
  function lessonsMessages(previous, batch, notes, paper, cap = 3500) {
    const { truncate, clean } = EE.util;
    const lines = [];
    for (const it of batch) {
      const what = !it.side ? 'question'
        : it.para != null ? `${it.unit || 'paragraph'} ${it.para + 1} of the paper, read together (p. ${it.page}): "${truncate(clean(it.quote), 160)}"`
        : it.page ? `question about a passage of the paper (p. ${it.page}): "${truncate(clean(it.quote), 160)}"`
        : `side question about "${truncate(clean(it.quote), 160)}"`;
      lines.push(`- ${what}: ${truncate(it.q, 600)}`, `  answer: ${condense(it.answer, cap)}`);
    }
    const own = notesLines(notes);
    const system = LESSONS_SYSTEM + (paper
      ? `\n\nThis session was spent reading the paper "${paper.title}"; most questions are about passages the student highlighted in it. The lessons are the theory the answers explained, not a summary of the paper.`
      : '') + (own.length
      ? "\n\nTHE STUDENT'S OWN DIRECTIONS on how they want things presented (oldest first; the newer note wins). Follow them where they apply to the lessons:\n" + own.join('\n')
      : '');
    const prev = previous && String(previous).trim();
    const user = (prev ? `THE LESSONS SO FAR:\n\n${prev}\n\n` : 'There are no lessons yet; write them.\n\n') +
      `NEW QUESTIONS AND ANSWERS (${batch.length}):\n${lines.join('\n')}\n\n` +
      (prev ? 'Return all the lessons, updated, now.' : 'Write the lessons now.');
    return [{ role: 'system', content: system }, { role: 'user', content: user }];
  }

  // ------------------------------------------------------------------ out of room while thinking
  const FINISH_UP = 'You ran out of room while working this out, before you wrote anything. Your working notes so far are below. ' +
    'Write the reply now, following every instruction above, as if you had just finished thinking it through. ' +
    'Do not think any further, and do not mention the notes.';

  /** The same request again, with the reasoning a reply spent its whole budget on, asking for the reply itself.
   *  Long notes keep their start (the plan) and their end (where the reasoning had got to). */
  function finishMessages(messages, scratch, cap = 60000) {
    let notes = String(scratch || '').trim();
    if (notes.length > cap) notes = notes.slice(0, Math.floor(cap / 3)) + '\n…\n' + notes.slice(notes.length - Math.floor((cap * 2) / 3));
    const note = `${FINISH_UP}\n\n<notes>\n${notes}\n</notes>`;
    const out = messages.map((m) => ({ ...m }));
    const last = out[out.length - 1];
    if (last && last.role === 'user') last.content += '\n\n' + note;
    else out.push({ role: 'user', content: note });
    return out;
  }

  const CONTEXT_BUDGET = 48000; // characters of conversation history sent to the model

  function newBoard() {
    const now = Date.now();
    return {
      version: 1,
      id: uid('b'),
      title: '',
      createdAt: now,
      updatedAt: now,
      rootThreadId: 'root',
      openPath: ['root'],
      threads: { root: { id: 'root', parentId: null, anchor: null, title: null, cards: [], createdAt: now } },
    };
  }

  function newThread(board, parentId, anchor, title) {
    const t = { id: uid('t'), parentId, anchor, title, cards: [], createdAt: Date.now() };
    board.threads[t.id] = t;
    return t;
  }

  function pathTo(board, threadId) {
    const path = [];
    let t = board.threads[threadId];
    while (t) { path.unshift(t.id); t = t.parentId ? board.threads[t.parentId] : null; }
    return path;
  }

  function children(board, threadId) {
    return Object.values(board.threads)
      .filter((t) => t.parentId === threadId)
      .sort((a, b) => a.createdAt - b.createdAt);
  }

  function descendants(board, threadId) {
    const out = [];
    const walk = (id) => children(board, id).forEach((c) => { out.push(c.id); walk(c.id); });
    walk(threadId);
    return out;
  }

  function branchesOn(board, cardId) {
    return Object.values(board.threads)
      .filter((t) => t.anchor && t.anchor.cardId === cardId)
      .sort((a, b) => a.createdAt - b.createdAt);
  }

  /** Every piece of an anchor that lies on this card or page, with its thread: [{t, a}] (a paragraph read over a page
   *  break shows on both pages). */
  function piecesOn(board, cardId) {
    return Object.values(board.threads)
      .filter((t) => t.anchor)
      .sort((a, b) => a.createdAt - b.createdAt)
      .flatMap((t) => pieces(t.anchor).filter((a) => a.cardId === cardId).map((a) => ({ t, a })));
  }

  function findCard(board, cardId) {
    for (const t of Object.values(board.threads)) {
      const i = t.cards.findIndex((c) => c.id === cardId);
      if (i !== -1) return { thread: t, card: t.cards[i], index: i };
    }
    return null;
  }

  function countBranches(board) { return Object.keys(board.threads).length - 1; }

  function runsSummary(card) {
    const runs = card.runs || {};
    const keys = Object.keys(runs).sort((a, b) => a - b);
    if (!keys.length) return '';
    return keys.map((k) => {
      const r = runs[k];
      let s = `\n\n[Code block ${Number(k) + 1} was executed. Output:\n\`\`\`\n${(r.stdout || '').slice(0, 4000)}\n\`\`\``;
      if (r.stderr) s += `\nErrors:\n\`\`\`\n${r.stderr.slice(0, 2000)}\n\`\`\``;
      return s + ']';
    }).join('');
  }

  function anchorPreamble(anchor) {
    if (isPaperAnchor(anchor)) {
      const n = pageOf(anchor.cardId);
      if (!n) return 'Question about the whole paper:\n\n';
      if (anchor.para != null) {
        const pp = pagesLabel(anchor);
        const u = unitOf(anchor);
        let r = `${u[0].toUpperCase() + u.slice(1)} ${anchor.para + 1}${anchor.of ? ` of ${anchor.of}` : ''} of the paper (${pp.includes('–') ? `pages ${pp}` : `page ${n}`}${anchor.head ? `, under "${anchor.head}"` : ''}):\n> ${anchor.llmText.replace(/\n/g, '\n> ')}\n`;
        if (anchor.before) r += `\n(The ${u} before it, which we have read: "${anchor.before}")\n`;
        return r + '\n';
      }
      let p = `Question about this passage of the paper (page ${n}):\n> ${anchor.llmText.replace(/\n/g, '\n> ')}\n`;
      if (anchor.context) p += `\n(Surrounding text on the page: "${anchor.context}")\n`;
      return p + '\n';
    }
    let s = `Side question about this part of your explanation:\n> ${anchor.llmText.replace(/\n/g, '\n> ')}\n`;
    if (anchor.partial && anchor.partial.length) {
      for (const p of anchor.partial) {
        s += `\n(The highlight is only part of the equation $$${p.tex}$$ -- visually the selected piece reads "${p.visible}".)\n`;
      }
    }
    if (anchor.context) s += `\n(Surrounding text: "${anchor.context}")\n`;
    return s + '\n';
  }

  function cardMessage(thread, card, isFirst) {
    if (card.role === 'user') {
      const pre = isFirst && thread.anchor ? anchorPreamble(thread.anchor) : '';
      return { role: 'user', content: pre + card.text };
    }
    if (card.role === 'assistant') {
      if (card.status === 'error') return null;
      const body = EE.render.splitThink(card.text).body.trim();
      if (!body) return null;
      return { role: 'assistant', content: body + runsSummary(card) };
    }
    if (card.role === 'code') {
      const r = card.runs && card.runs[0];
      const code = (card.edits && card.edits[0]) || card.code;
      let s = `I wrote and ran this Python code:\n\`\`\`python\n${code}\n\`\`\``;
      if (r) s += `\nOutput:\n\`\`\`\n${(r.stdout || '').slice(0, 4000)}\n\`\`\`${r.stderr ? `\nErrors:\n\`\`\`\n${r.stderr.slice(0, 2000)}\n\`\`\`` : ''}`;
      return { role: 'user', content: s };
    }
    return null;
  }

  /** Messages for answering in `threadId`, stopping before `beforeCardId`.
   *  `learner` = {profile, items, notes} adapts the level; see learnerSection().
   *  `opts.diagrams`: the diagram model is available, so the answer may ask for diagrams.
   *  `opts.paper`: {title, name, pages: [text]} when the board is a paper; its text goes into the system prompt. */
  function buildMessages(board, threadId, beforeCardId, mode, learner, opts = {}) {
    const path = pathTo(board, threadId);
    const msgs = [];
    let lastQuestion = '';
    path.forEach((tid, i) => {
      const th = board.threads[tid];
      const nextAnchor = i < path.length - 1 ? board.threads[path[i + 1]].anchor : null;
      for (let k = 0; k < th.cards.length; k++) {
        const card = th.cards[k];
        if (tid === threadId && card.id === beforeCardId) break;
        if (tid === threadId && card.role === 'user') lastQuestion = card.text;
        const m = cardMessage(th, card, k === 0);
        if (m) msgs.push(m);
        if (nextAnchor && card.id === nextAnchor.cardId) break;
      }
    });
    // merge consecutive same-role messages (some chat templates require alternation)
    const merged = [];
    for (const m of msgs) {
      const last = merged[merged.length - 1];
      if (last && last.role === m.role) last.content += '\n\n' + m.content;
      else merged.push({ ...m });
    }
    // trim from the front (keeping the first message) if over budget
    let total = merged.reduce((s, m) => s + m.content.length, 0);
    while (total > CONTEXT_BUDGET && merged.length > 2) {
      total -= merged[1].content.length;
      merged.splice(1, 1);
      if (merged[1] && merged[1].role === merged[0].role) {
        merged[0].content += '\n\n' + merged[1].content;
        merged.splice(1, 1);
      }
    }
    if (merged.length && merged[0].role !== 'user') merged.unshift({ role: 'user', content: '(continuing)' });
    const code = mode === 'compute' || wantsCode(lastQuestion);
    // on a paper, the side question at the first level is about a passage (or the whole paper); deeper ones about an answer
    const paperAnchor = opts.paper && path.length > 1 ? board.threads[path[1]].anchor : null;
    const own = board.threads[threadId].anchor;
    const branch = path.length < 2 ? '' : !isPaperAnchor(own) ? BRANCH : own.para != null ? PAPER_READ : pageOf(own.cardId) ? PAPER_BRANCH : PAPER_WHOLE;
    const system = SYSTEM + (opts.diagrams && mode !== 'compute' ? EE.diagram.RULE : '') + learnerSection(learner) +
      (opts.paper ? paperSection(opts.paper, paperAnchor) : '') +
      branch + (code ? CODE : '') + (mode === 'compute' ? COMPUTE : '');
    return [{ role: 'system', content: system }, ...merged];
  }

  return {
    newBoard, newThread, pathTo, children, descendants, branchesOn, piecesOn, pieces, pagesLabel, findCard, countBranches, pageOf, isPaperAnchor, paperSection,
    buildMessages, finishMessages, SYSTEM, PAPER_READ, wantsCode, repairJson, recapRule, learnerSection, notesLines, evidence, evidenceHash, levelSetMessages, parseProfile,
    SUMMARY_SYSTEM, boardQuestions, boardTranscript, summaryMessages, RECAP_SYSTEM, recapMessages, LESSONS_SYSTEM, lessonItems, newLessonItems, lessonBatch, lessonsMessages,
  };
})();
