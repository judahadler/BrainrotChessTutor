/* app.js — drill runner. Plain ES5-ish browser JS, no build step, no modules.
 *
 * Two environments, one file:
 *   served  (python -m chesscoach serve) — GET /api/drills, POST /api/progress
 *   file:// (degraded)                   — window.DRILLS from drills.js,
 *                                          progress in localStorage (+ export)
 *
 * There is no engine in the browser. Every verdict comes from the drill's
 * precomputed `graded_moves`; a move that isn't in there is reported as
 * "not analyzed" and the drill keeps running — it is never called wrong.
 *
 * PACING (docs/SCHEMAS.md, "Addendum: pacing + opening context 2026-07-28b").
 * The runner never does anything to you that you did not ask for:
 *   - untimed by default; "bullet mode" is an opt-in checkbox
 *   - every drill stops at a READY GATE after the run-in and holds there
 *   - a bullet timeout scores a miss but NEVER reveals the answer
 *   - the answer appears only when you play a move or explicitly ask for it
 * Phases: idle -> runin -> gated -> active -> done. Nothing is recorded before
 * `active`, so a drill you looked at and skipped past leaves no trace.
 */
(function () {
  'use strict';

  var PASS_VERDICTS = { best: 1, good: 1 };
  var RUN_IN_MS = 600;
  //: seconds granted to click the hanging square after answering "yes"
  var BLUNDER_CHECK_FOLLOWUP_SECONDS = 3;

  var $ = function (id) { return document.getElementById(id); };

  var ui = {
    pos: $('stat-pos'), streak: $('stat-streak'), acc: $('stat-acc'),
    filter: $('filter'), prev: $('btn-prev'), next: $('btn-next'), exportBtn: $('btn-export'),
    category: $('chip-category'), type: $('chip-type'), turn: $('chip-turn'), count: $('chip-count'),
    opening: $('opening'),
    bullet: $('bullet'), gate: $('gate'), startBtn: $('btn-start'),
    gateReplay: $('gate-replay'), showBtn: $('btn-show'),
    timer: $('timerbar'), prompt: $('prompt'), bc: $('bc-buttons'),
    verdict: $('verdict'), reveal: $('reveal'), lines: $('lines'), played: $('played'),
    explainH: $('explain-h'), explain: $('explain'), sources: $('sources'),
    notice: $('notice'), genline: $('genline'),
  };

  var state = {
    payload: { drills: [] },
    order: [],          // indices into payload.drills, filtered + ordered
    at: 0,              // position within order
    phase: 'idle',      // idle | runin | gated | active | done
    started: 0,
    deadline: 0,
    ticker: null,
    runToken: 0,
    streak: 0,
    session: { pass: 0, total: 0 },
    bcChoice: null,
    skipRunIn: null,    // set during `runin`; any input calls it to jump ahead
    scored: false,      // this rep has already produced exactly one attempt
    timedOut: false,    // bullet clock expired; rep is a miss but still playable
  };

  var board = null;

  // ------------------------------------------------------------------ utils

  function escapeHtml(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  /* Deliberately minimal markdown: paragraphs, **bold**, *italic*, `code`.
     Everything is escaped first, so explanations.json can never inject HTML. */
  function miniMarkdown(text) {
    if (!text) return '';
    return escapeHtml(text).trim().split(/\n\s*\n/).map(function (para) {
      var html = para.replace(/\n/g, '<br>')
        .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
        .replace(/(^|[^*])\*([^*\n]+)\*/g, '$1<em>$2</em>')
        .replace(/`([^`]+)`/g, '<code>$1</code>');
      return '<p>' + html + '</p>';
    }).join('');
  }

  /* Evals in the drill record are WHITE-POV (docs/SCHEMAS.md). Printing them
     raw meant that on a black drill the engine's best line showed as a negative
     number in the "good" column — the user is told "-1.20" is the move to play.
     `side` is the side the DRILL is about: for blunder_check that is drill.side
     (the user), even though the board's side to move is the opponent. */
  function formatEval(ev, side) {
    if (!ev) return '?';
    var flip = side === 'b' ? -1 : 1;
    if (ev.mate != null) {
      var m = flip * ev.mate;
      return '#' + (m > 0 ? '+' : '') + m;
    }
    if (ev.cp == null) return '?';
    var cp = flip * ev.cp;
    return (cp >= 0 ? '+' : '') + (cp / 100).toFixed(2);
  }

  /* `drill.side` is the side to move in `drill.fen`, i.e. whoever plays the
     moves listed in `multipv` — the user on find_move/quiet, the punishing
     opponent on blunder_check. Evals are rendered from exactly that side, so a
     listed line's number always describes the line's own player. */
  function drilledSide(drill) {
    return drill && drill.side === 'b' ? 'b' : 'w';
  }

  function notice(text, kind) {
    ui.notice.className = 'notice' + (kind ? ' ' + kind : '');
    ui.notice.textContent = text || '';
  }

  function isServed() {
    return location.protocol === 'http:' || location.protocol === 'https:';
  }

  // --------------------------------------------------------------- progress

  var Progress = {
    key: 'brainrotchess.progress',
    served: false,
    data: { attempts: [] },
    localOk: true,

    load: function () {
      var self = this;
      if (isServed()) {
        return fetch('/api/progress', { cache: 'no-store' })
          .then(function (r) { return r.ok ? r.json() : null; })
          .then(function (j) {
            if (j && j.attempts) { self.served = true; self.data = j; }
            return self.data;
          })
          .catch(function () { return self.loadLocal(); });
      }
      return Promise.resolve(this.loadLocal());
    },

    loadLocal: function () {
      try {
        var raw = window.localStorage.getItem(this.key);
        if (raw) this.data = JSON.parse(raw);
      } catch (e) {
        this.localOk = false;   // Safari file:// / private mode — stay in memory
      }
      if (!this.data || !this.data.attempts) this.data = { attempts: [] };
      return this.data;
    },

    record: function (attempt) {
      this.data.attempts.push(attempt);
      if (this.served) {
        return fetch('/api/progress', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(attempt),
        }).then(function (r) {
          if (!r.ok) notice('progress POST failed (' + r.status + ')', 'warn');
        }).catch(function () { notice('progress POST failed — kept in memory', 'warn'); });
      }
      if (this.localOk) {
        try { window.localStorage.setItem(this.key, JSON.stringify(this.data)); }
        catch (e) { this.localOk = false; notice('localStorage unavailable — use export', 'warn'); }
      }
      return Promise.resolve();
    },

    lastResultFor: function (id) {
      for (var i = this.data.attempts.length - 1; i >= 0; i--) {
        if (this.data.attempts[i].drill_id === id) return this.data.attempts[i].result;
      }
      return null;
    },
  };

  function exportProgress() {
    var text = JSON.stringify(Progress.data, null, 2);
    var done = function () { notice('progress JSON copied to the clipboard', ''); };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(done, fallback);
    } else { fallback(); }
    function fallback() {
      var ta = document.createElement('textarea');
      ta.value = text;
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      try { document.execCommand('copy'); done(); }
      catch (e) { notice('copy failed — open the console and use JSON.stringify', 'err'); }
      document.body.removeChild(ta);
    }
  }

  // ------------------------------------------------------------------ order

  function current() {
    var i = state.order[state.at];
    return i == null ? null : state.payload.drills[i];
  }

  /* Failed drills first, then never-attempted, then passed — stable otherwise. */
  function rank(drill) {
    var last = Progress.lastResultFor(drill.id);
    if (last === 'fail' || last === 'timeout') return 0;
    if (last == null) return 1;
    return 2;
  }

  /* `opening_context` is additive (schema addendum 2026-07-28b). Older
     drills.json files predate it entirely, so every read is feature-detected
     and everything about it degrades to "not shown". */
  function openingOf(drill) {
    var oc = drill && drill.opening_context;
    return oc && typeof oc === 'object' ? oc : null;
  }

  var OPENING_FILTER = '__opening';

  function rebuildOrder() {
    var want = ui.filter.value;
    var idx = [];
    state.payload.drills.forEach(function (d, i) {
      if (want === OPENING_FILTER) { if (openingOf(d)) idx.push(i); return; }
      if (want === 'all' || d.category === want || d.type === want) idx.push(i);
    });
    idx.sort(function (a, b) {
      var ra = rank(state.payload.drills[a]), rb = rank(state.payload.drills[b]);
      return ra !== rb ? ra - rb : a - b;
    });
    state.order = idx;
    if (state.at >= state.order.length) state.at = 0;
  }

  function buildFilter() {
    var seen = {};
    state.payload.drills.forEach(function (d) { seen[d.category] = (seen[d.category] || 0) + 1; });
    var types = {};
    state.payload.drills.forEach(function (d) { types[d.type] = (types[d.type] || 0) + 1; });
    var nOpening = state.payload.drills.filter(openingOf).length;
    var html = '<option value="all">all categories (' + state.payload.drills.length + ')</option>';
    if (nOpening) {
      html += '<option value="' + OPENING_FILTER + '">has opening context (' + nOpening + ')</option>';
    }
    Object.keys(types).sort().forEach(function (t) {
      html += '<option value="' + escapeHtml(t) + '">type: ' + escapeHtml(t) +
              ' (' + types[t] + ')</option>';
    });
    Object.keys(seen).sort().forEach(function (c) {
      html += '<option value="' + escapeHtml(c) + '">' + escapeHtml(c) +
              ' (' + seen[c] + ')</option>';
    });
    ui.filter.innerHTML = html;
  }

  // ------------------------------------------------------------------ timer

  function stopTimer() {
    if (state.ticker) { clearInterval(state.ticker); state.ticker = null; }
  }

  /* Bullet mode is OPT-IN and remembered. Missing checkbox (or a stripped-down
     host page) means untimed — the safe direction: nothing auto-happens. */
  var BULLET_KEY = 'brainrotchess.bullet';

  function bulletMode() {
    return !!(ui.bullet && ui.bullet.checked);
  }

  function loadBulletPref() {
    var on = false;
    try { on = window.localStorage.getItem(BULLET_KEY) === '1'; } catch (e) { /* best effort */ }
    if (ui.bullet) ui.bullet.checked = on;
    return on;
  }

  function saveBulletPref() {
    try { window.localStorage.setItem(BULLET_KEY, bulletMode() ? '1' : '0'); }
    catch (e) { /* Safari private mode / file:// — the session still works */ }
  }

  function resetTimerBar(idle) {
    ui.timer.className = 'timerbar' + (idle ? ' idle' : '');
    ui.timer.style.width = '100%';
  }

  // keepStart: reuse the original state.started so the recorded ms still covers
  // the whole drill, even though the countdown itself is a fresh budget
  //
  // The ticker is bound to the run token that was current when it started. A
  // countdown that outlives its drill — because the user hit next, changed the
  // filter, or retried — expires into nothing instead of logging a `timeout`
  // against a drill that is no longer on screen. A `timeout` attempt is only
  // ever written when the clock really ran out on the drill being shown.
  function startTimer(seconds, keepStart) {
    stopTimer();
    var token = state.runToken;
    if (!keepStart || !state.started) state.started = Date.now();
    if (!bulletMode()) {
      // untimed practice: no countdown, no timeout, ever. Time is still
      // recorded in ms so the stats stay comparable across modes.
      resetTimerBar(true);
      return;
    }
    var total = Math.max(1, seconds || 5) * 1000;
    // the countdown always measures from NOW, never from a start stamp that may
    // predate the position appearing on screen
    var deadline = Date.now() + total;
    state.deadline = deadline;
    resetTimerBar();
    state.ticker = setInterval(function () {
      if (token !== state.runToken || state.phase !== 'active') { stopTimer(); return; }
      var left = deadline - Date.now();
      var frac = Math.max(0, left / total);
      ui.timer.style.width = (frac * 100).toFixed(1) + '%';
      ui.timer.className = 'timerbar' + (frac < 0.34 ? (frac < 0.15 ? ' out' : ' low') : '');
      if (left <= 0) { stopTimer(); onTimeExpired(); }
    }, 50);
  }

  function elapsedMs() { return Math.max(0, Date.now() - state.started); }

  // ------------------------------------------------------------- rendering

  function sideWord(side) { return side === 'w' ? 'White' : 'Black'; }

  function orientationFor(drill) {
    // blunder_check positions are shown *after* the user's move, so the side to
    // move is the opponent — flip so the user always looks from their own side.
    return drill.type === 'blunder_check'
      ? (drill.side === 'w' ? 'b' : 'w')
      : drill.side;
  }

  function renderHead(drill) {
    ui.pos.textContent = (state.order.length ? state.at + 1 : 0) + ' / ' + state.order.length;
    ui.category.textContent = drill.category;
    ui.type.textContent = drill.type.replace('_', ' ');
    ui.type.classList.toggle('hidden', drill.type === drill.category);
    ui.count.classList.toggle('hidden', !(drill.count > 1));
    ui.count.textContent = 'seen ' + drill.count + '×';
    if (drill.type === 'blunder_check') {
      ui.turn.textContent = 'you are ' + sideWord(orientationFor(drill));
    } else {
      ui.turn.textContent = sideWord(drill.side) + ' to move';
    }
    ui.prev.disabled = state.at <= 0;
    ui.next.disabled = state.at >= state.order.length - 1;
  }

  /* "Scandinavian Defense — you've reached this 14× and gone wrong 5× after Nc3."
     Every clause is optional: a record with only a name still gets a line, and a
     record with no opening_context at all gets nothing. */
  function renderOpeningContext(drill) {
    var oc = openingOf(drill);
    if (!oc) { ui.opening.classList.add('hidden'); ui.opening.innerHTML = ''; return; }
    var title = oc.name || oc.eco || 'Opening';
    if (oc.name && oc.eco) title = oc.name + ' (' + oc.eco + ')';
    var parts = [];
    if (oc.n_reached != null) parts.push("you've reached this " + oc.n_reached + '×');
    if (oc.n_errors != null) {
      parts.push((parts.length ? 'and ' : "you've ") + 'gone wrong ' + oc.n_errors + '×');
    }
    var sentence = parts.join(' ');
    if (sentence && oc.trigger_san) sentence += ' after ' + oc.trigger_san;
    var html = '<b>' + escapeHtml(title) + '</b>';
    if (sentence) html += ' — ' + escapeHtml(sentence) + '.';
    if (oc.line_san) html += ' <span class="hint">' + escapeHtml(oc.line_san) + '</span>';
    ui.opening.innerHTML = html;
    ui.opening.classList.remove('hidden');
  }

  function hideReveal() {
    ui.verdict.className = 'verdict hidden';
    ui.reveal.classList.add('hidden');
    ui.played.classList.add('hidden');
    ui.explainH.classList.add('hidden');
    ui.explainH.textContent = 'Coach';
    ui.explain.innerHTML = '';
    ui.sources.innerHTML = '';
    notice('');
  }

  function showReveal(drill) {
    var pov = drilledSide(drill);
    ui.lines.innerHTML = (drill.multipv || []).map(function (l, i) {
      return '<li class="' + (i === 0 ? 'top' : '') + '"><span class="san">' +
             escapeHtml(l.san) + '</span><span class="ev">' +
             escapeHtml(formatEval(l.eval, pov)) + '</span></li>';
    }).join('') || '<li class="hint">no lines stored</li>';

    if (drill.played_san) {
      ui.played.classList.remove('hidden');
      ui.played.textContent = 'You played ' + drill.played_san + ' here — cost ' +
        Math.round((drill.wp_loss || 0) * 100) + '% win probability' +
        (drill.count > 1 ? ' (' + drill.count + ' times)' : '') + '.';
    }
    if (drill.explanation) {
      ui.explainH.classList.remove('hidden');
      // honest provenance: "generated" is the deterministic template drills.py
      // builds from the record itself, not something a coach wrote
      var auto = drill.explanation_source === 'generated';
      ui.explainH.innerHTML = 'Coach' +
        (auto ? '<span class="auto-tag" title="auto-generated from the drill record — ' +
                'run /chess-coach for a written explanation">(auto)</span>' : '');
      ui.explain.innerHTML = miniMarkdown(drill.explanation);
    }
    // only https:// becomes a link — chess.com game URLs are https, and anything
    // else (javascript:, data:, http:) is shown as inert text instead
    ui.sources.innerHTML = (drill.source_urls || []).map(function (u, i) {
      var url = String(u == null ? '' : u);
      if (url.slice(0, 8) !== 'https://') {
        return '<span class="src-plain">game ' + (i + 1) + ': ' + escapeHtml(url) + '</span>';
      }
      return '<a href="' + escapeHtml(url) + '" target="_blank" rel="noopener noreferrer">game ' +
             (i + 1) + ' ↗</a>';
    }).join('');
    ui.reveal.classList.remove('hidden');
  }

  function setVerdict(kind, title, sub) {
    ui.verdict.className = 'verdict ' + kind;
    ui.verdict.innerHTML = escapeHtml(title) + (sub ? '<span class="sub">' + escapeHtml(sub) + '</span>' : '');
  }

  // ---------------------------------------------------------- drill running

  /* Abandon whatever is running: kill the countdown, invalidate every pending
     callback (run-in steps and tickers both check the token), and leave the
     runner in a phase where finish() refuses to record. Navigating away from an
     unanswered drill records NOTHING — it is not a failure, it is a decision
     not to answer. */
  function cancelPending() {
    stopTimer();
    state.runToken += 1;
    state.phase = 'idle';
    state.skipRunIn = null;
    ui.showBtn.classList.add('hidden');
    ui.gate.classList.add('hidden');
  }

  function show(at) {
    cancelPending();
    state.at = Math.max(0, Math.min(at, state.order.length - 1));
    var drill = current();
    if (!drill) {
      ui.prompt.textContent = 'no drills match this filter.';
      ui.opening.classList.add('hidden');
      return;
    }
    state.phase = 'runin';
    state.bcChoice = null;
    state.scored = false;
    state.timedOut = false;
    state.started = 0;
    hideReveal();
    ui.bc.classList.add('hidden');
    renderHead(drill);
    renderOpeningContext(drill);
    resetTimerBar(!bulletMode());
    board.setMode('idle');
    board.clearMarks();
    runIn(drill, state.runToken);
  }

  /* Play the lead-up plies and stop. The run-in ENDS on the position the drill
     is about and holds there — it never flows straight into a live clock. */
  function runIn(drill, token) {
    if (token !== state.runToken) return;
    state.phase = 'runin';
    ui.gate.classList.add('hidden');
    ui.prompt.className = 'prompt';

    var moves = (drill.prev_plies || []).slice();
    var startFen = moves.length ? drill.prev_fen : drill.fen;
    board.setPosition(startFen, { orientation: orientationFor(drill) });
    if (!moves.length) { gate(drill, token); return; }

    ui.prompt.textContent = 'watch… (click or press any key to skip)';
    // skipping jumps to the gate, not into a live drill: cutting the animation
    // short must never cost you the moment to actually look at the position
    state.skipRunIn = function () { gate(drill, token); };
    var step = function (i) {
      if (token !== state.runToken || state.phase !== 'runin') return;  // navigated away / skipped
      if (i >= moves.length) { gate(drill, token); return; }
      board.playMove(moves[i], { animate: true }).then(function () {
        setTimeout(function () { step(i + 1); }, RUN_IN_MS - 180);
      });
    };
    setTimeout(function () { step(0); }, 350);
  }

  /* True when a run-in was pending and has just been skipped. */
  function skipRunIn() {
    if (state.phase !== 'runin' || !state.skipRunIn) return false;
    var fn = state.skipRunIn;
    state.skipRunIn = null;
    fn();
    return true;
  }

  /* THE READY GATE. Landing here costs nothing and starts nothing: no clock, no
     recorded attempt, no interactive board. The drill exists only once the user
     says go. */
  function gate(drill, token) {
    if (token !== state.runToken || state.phase !== 'runin') return;
    state.skipRunIn = null;
    // authoritative: the drill FEN, not whatever the run-in ended on
    board.setPosition(drill.fen, { orientation: orientationFor(drill), keepMarks: true });
    board.setMode('idle');
    state.phase = 'gated';
    ui.bc.classList.add('hidden');
    ui.showBtn.classList.add('hidden');
    resetTimerBar(!bulletMode());
    var replayable = (drill.prev_plies || []).length > 0;
    ui.gateReplay.classList.toggle('hidden', !replayable);
    ui.gate.classList.remove('hidden');
    ui.prompt.className = 'prompt gate';
    ui.prompt.textContent = 'ready — click or press space' +
      (bulletMode() ? ' (the ' + Math.max(1, drill.timer_seconds || 5) + 's clock starts then)' : '') +
      (replayable ? ' · p replays' : '');
  }

  /* Re-watch the lead-up without leaving the gate. */
  function replayRunIn() {
    if (state.phase !== 'gated') return false;
    var drill = current();
    if (!drill || !(drill.prev_plies || []).length) return false;
    runIn(drill, state.runToken);
    return true;
  }

  /* The one and only way a drill goes live. */
  function startGated() {
    if (state.phase !== 'gated') return false;
    var drill = current();
    if (!drill) return false;
    state.phase = 'active';
    ui.gate.classList.add('hidden');
    ui.prompt.className = 'prompt alive';
    if (drill.type === 'blunder_check') {
      ui.prompt.textContent = 'That move has been played. Is anything of yours hanging?';
      ui.bc.classList.remove('hidden');
      board.setMode('idle');
    } else if (drill.type === 'quiet') {
      ui.prompt.textContent = 'Nothing is hanging. Play a sane move.';
      board.setMode('move');
    } else {
      ui.prompt.textContent = 'Find the move.';
      board.setMode('move');
    }
    ui.showBtn.classList.remove('hidden');
    startTimer(drill.timer_seconds);
    return true;
  }

  /* Bullet clock expired. The rep is a miss — and that is ALL that happens. The
     position stays live, the answer stays hidden, and the user decides when (or
     whether) to look at it. */
  function onTimeExpired() {
    if (state.phase !== 'active' || state.timedOut) return;
    stopTimer();
    state.timedOut = true;
    ui.timer.className = 'timerbar out';
    ui.timer.style.width = '0%';
    scoreRep('timeout', null);
    ui.prompt.className = 'prompt expired';
    ui.prompt.textContent = "time's up — marked as a miss. keep trying, or press space for the answer.";
    notice("time's up — marked as a miss. keep trying, or press space for the answer.", 'warn');
  }

  /* Explicit "show me". Reveal is never automatic; this is the only path to the
     answer that does not involve playing a move. */
  function revealAnswer() {
    if (state.phase !== 'active') return false;
    var drill = current();
    if (!drill) return false;
    stopTimer();
    // a rep you gave up on is a miss — unless the clock already scored it
    scoreRep(state.timedOut ? 'timeout' : 'fail', null);
    conclude(drill, state.timedOut ? 'timeout' : 'fail', 'timeout', null,
             state.timedOut ? 'Out of time' : 'Answer shown',
             state.timedOut ? null : 'You asked for the answer — counted as a miss.');
    return true;
  }

  function onMove(move) {
    if (state.phase !== 'active') return;
    var drill = current();
    var verdict = (drill.graded_moves || {})[move.uci];
    if (!verdict) {
      // honest: no engine here, and this move was never evaluated
      board.setPosition(drill.fen, { orientation: orientationFor(drill), keepMarks: true });
      board.setMode('move');
      notice(move.san + ' was not analyzed — it is not necessarily wrong. Try another move.', 'warn');
      return;
    }
    var pass = !!PASS_VERDICTS[verdict];
    finish(pass ? 'pass' : 'fail', move.uci, verdict, move.san);
  }

  function onBlunderAnswer(answer) {
    if (state.phase !== 'active') return;
    var drill = current();
    var truth = drill.blunder_check || { answer: false, squares: [] };
    state.bcChoice = answer;
    if (answer === 'no') {
      finish(truth.answer === false ? 'pass' : 'fail', null,
             truth.answer === false ? 'best' : 'mistake');
      return;
    }
    if (truth.answer === false) { finish('fail', null, 'mistake'); return; }
    ui.prompt.textContent = 'Which piece? Click the hanging square.';
    ui.bc.classList.add('hidden');
    board.setMode('square');
    // a fresh budget for the follow-up: answering "yes" on the last tick of the
    // 2s yes/no timer used to leave no time at all to point at the piece.
    // Once the clock has already expired the rep is banked — re-arming it would
    // only re-punish a miss that was already counted.
    if (!state.timedOut) startTimer(BLUNDER_CHECK_FOLLOWUP_SECONDS, true);
  }

  function onSquare(square) {
    if (state.phase !== 'active') return;
    var drill = current();
    var truth = drill.blunder_check || { answer: false, squares: [] };
    var hit = (truth.squares || []).indexOf(square) >= 0;
    finish(hit ? 'pass' : 'fail', null, hit ? 'best' : 'mistake', square);
  }

  /* Exactly one attempt per rep, ever. A bullet timeout scores the rep the
     moment the clock dies; whatever the user does afterwards — keep trying,
     play a move, ask for the answer — must not write a second attempt or move
     the counters again. */
  function scoreRep(result, moveUci) {
    if (state.scored) return;
    var drill = current();
    if (!drill) return;
    state.scored = true;

    if (result === 'pass') { state.streak += 1; } else { state.streak = 0; }
    state.session.total += 1;
    if (result === 'pass') state.session.pass += 1;
    ui.streak.textContent = state.streak;
    ui.acc.textContent = state.session.pass + '/' + state.session.total;

    Progress.record({
      drill_id: drill.id,
      ts: new Date().toISOString(),
      result: result,
      move_uci: moveUci || null,
      ms: elapsedMs(),
    });
  }

  function finish(result, moveUci, verdict, label) {
    // Only a LIVE drill can produce an attempt. Anything that arrives while the
    // run-in is still playing, while the drill is still gated, after it was
    // already answered, or from a stale callback belonging to a drill the user
    // navigated away from, is dropped — it must not reach Progress and must not
    // move the counters.
    if (state.phase !== 'active') return;
    var drillNow = current();
    if (!drillNow) return;
    stopTimer();
    scoreRep(result, moveUci);
    conclude(drillNow, result, verdict, label, null, null);
  }

  /* Show the answer. Only ever reached from a deliberate user action. */
  function conclude(drill, result, verdict, label, titleOverride, subOverride) {
    state.phase = 'done';
    board.setMode('idle');
    ui.bc.classList.add('hidden');
    ui.showBtn.classList.add('hidden');
    ui.prompt.className = 'prompt';
    // the prompt was still asking a question that had already been answered
    ui.prompt.textContent = 'answered — n for next';
    notice('');

    var titles = {
      best: 'Best move', good: 'Good move', inaccuracy: 'Inaccuracy',
      mistake: 'Mistake', same_mistake: 'That is the move you played in the game',
      timeout: 'Out of time',
    };
    var kind = result === 'timeout' ? 'timeout' : verdict;
    // a move played after the clock died still gets its honest verdict, but the
    // rep was already banked as a miss and the sub-line has to say so
    var annotate = function (s) {
      if (!state.timedOut) return s;
      var note = 'The clock had already expired — this rep was counted as a miss.';
      return s ? s + ' ' + note : note;
    };

    var sub;
    if (drill.type === 'blunder_check') {
      var truth = drill.blunder_check || {};
      sub = truth.answer
        ? 'Yes — hanging on ' + (truth.squares || []).join(', ')
        : 'No — nothing was hanging.';
      setVerdict(result === 'pass' ? 'pass' : (result === 'timeout' ? 'timeout' : 'fail'),
                 titleOverride ||
                   (result === 'pass' ? 'Correct' : (result === 'timeout' ? 'Out of time' : 'Wrong')),
                 annotate(subOverride || sub));
      board.mark((truth.squares || []).map(function (sq) {
        return { square: sq, kind: 'danger' };
      }));
    } else {
      var title = titles[kind] || (result === 'pass' ? 'Good move' : 'Not analyzed');
      if (label && result !== 'timeout') title = label + ' — ' + title;
      sub = drill.type === 'quiet'
        ? (result === 'pass' ? 'Quiet position, quiet move. Correct.'
                             : 'This was a negative control: a normal developing move was enough.')
        : null;
      setVerdict(kind || 'unknown', titleOverride || title, annotate(subOverride || sub));
      var best = (drill.multipv || [])[0];
      if (best) {
        board.mark([
          { square: best.uci.slice(0, 2), kind: 'good' },
          { square: best.uci.slice(2, 4), kind: 'good' },
        ]);
      }
    }
    ui.verdict.classList.remove('hidden');
    showReveal(drill);
  }

  // ------------------------------------------------------------ navigation

  function go(delta) {
    if (!state.order.length) return;
    var next = state.at + delta;
    if (next < 0 || next >= state.order.length) return;
    show(next);
  }

  function retry() { if (current()) show(state.at); }

  // ----------------------------------------------------------------- boot

  function loadPayload() {
    if (isServed()) {
      return fetch('/api/drills', { cache: 'no-store' })
        .then(function (r) {
          if (!r.ok) throw new Error('HTTP ' + r.status);
          return r.json();
        })
        .catch(function (err) {
          notice('GET /api/drills failed (' + err.message + ') — using drills.js', 'warn');
          return window.DRILLS || null;
        });
    }
    return Promise.resolve(window.DRILLS || null);
  }

  function boot() {
    if (!window.Chess) {
      ui.prompt.textContent = 'vendor/chess.js did not load — the board cannot work.';
      return;
    }
    board = createBoard($('board'), { onMove: onMove, onSquare: onSquare });

    ui.next.addEventListener('click', function () { go(1); });
    ui.prev.addEventListener('click', function () { go(-1); });
    ui.exportBtn.addEventListener('click', exportProgress);
    ui.filter.addEventListener('change', function () {
      rebuildOrder();
      state.at = 0;
      show(0);
    });
    Array.prototype.forEach.call(ui.bc.querySelectorAll('.bc'), function (btn) {
      btn.addEventListener('click', function () { onBlunderAnswer(btn.dataset.answer); });
    });
    if (ui.bullet) {
      loadBulletPref();
      ui.bullet.addEventListener('change', function () {
        saveBulletPref();
        // switching modes mid-drill would be a surprise; re-gate instead
        if (state.phase !== 'done') retry(); else resetTimerBar(!bulletMode());
      });
    }
    // The gate overlay swallows board clicks while it is up, so this starts the
    // drill rather than leaking a click through to the pieces.
    ui.gate.addEventListener('click', function () { startGated(); });
    ui.startBtn.addEventListener('click', function (ev) {
      if (ev && ev.stopPropagation) ev.stopPropagation();
      startGated();
    });
    ui.showBtn.addEventListener('click', function () { revealAnswer(); });
    ui.prompt.addEventListener('click', function () {
      if (skipRunIn()) return;
      if (state.phase === 'gated') { if (!replayRunIn()) startGated(); }
    });
    // a click anywhere on the board area skips the run-in
    $('board').addEventListener('mousedown', function () { skipRunIn(); }, true);

    document.addEventListener('keydown', function (ev) {
      if (ev.metaKey || ev.ctrlKey || ev.altKey) return;
      var tag = (ev.target && ev.target.tagName) || '';
      if (tag === 'INPUT' || tag === 'SELECT' || tag === 'TEXTAREA') return;
      var key = ev.key;

      // ordering matters: during a LIVE blunder_check, `n` is the answer "no",
      // not "next drill". Once the drill is answered (or it is any other type)
      // `n` goes back to meaning next, which is what the footer says. Note the
      // `active` guard — while a blunder check is still GATED, y/n cannot
      // answer it, because it has not been asked yet.
      var drill = current();
      var liveBlunderCheck = state.phase === 'active' && drill &&
                             drill.type === 'blunder_check' && state.bcChoice == null;
      if (liveBlunderCheck && (key === 'y' || key === 'Y')) {
        ev.preventDefault(); onBlunderAnswer('yes'); return;
      }
      if (liveBlunderCheck && (key === 'n' || key === 'N')) {
        ev.preventDefault(); onBlunderAnswer('no'); return;
      }

      // space is the spine of the flow: start a gated drill, then (and only
      // then) ask for the answer on one that is live.
      if (key === ' ' || key === 'Spacebar' || key === 'Space') {
        ev.preventDefault();
        if (skipRunIn()) return;
        if (startGated()) return;
        revealAnswer();
        return;
      }
      if (key === 'p' || key === 'P') {
        ev.preventDefault();
        if (skipRunIn()) return;
        replayRunIn();
        return;
      }

      // any other key during the run-in just skips the animation
      if (skipRunIn()) { ev.preventDefault(); return; }

      if (key === 'n' || key === 'ArrowRight') { ev.preventDefault(); go(1); }
      else if (key === 'ArrowLeft') { ev.preventDefault(); go(-1); }
      else if (key === 'r') { ev.preventDefault(); retry(); }
    });

    Progress.load().then(loadPayload).then(function (payload) {
      if (!payload || !payload.drills || !payload.drills.length) {
        ui.prompt.textContent = 'No drills yet. Run:  python -m chesscoach drills';
        notice(window.__noDrillsJs
          ? 'viewer/drills.js is missing (that is expected before the first run).'
          : 'drills.json is empty.', 'warn');
        return;
      }
      state.payload = payload;
      ui.genline.textContent = 'generated ' + (payload.generated_at || '?') +
        ' · ' + (payload.engine_id || 'unknown engine') +
        ' · ' + payload.drills.length + ' drills' +
        (Progress.served ? ' · served' : ' · file:// (local progress)');
      buildFilter();
      rebuildOrder();
      show(0);
    }).catch(function (err) {
      ui.prompt.textContent = 'failed to load drills: ' + err.message;
    });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }
})();
