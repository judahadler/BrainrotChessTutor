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
    timer: $('timerbar'), prompt: $('prompt'), bc: $('bc-buttons'),
    verdict: $('verdict'), reveal: $('reveal'), lines: $('lines'), played: $('played'),
    explainH: $('explain-h'), explain: $('explain'), sources: $('sources'),
    notice: $('notice'), genline: $('genline'),
  };

  var state = {
    payload: { drills: [] },
    order: [],          // indices into payload.drills, filtered + ordered
    at: 0,              // position within order
    phase: 'idle',      // idle | runin | active | done
    started: 0,
    deadline: 0,
    ticker: null,
    runToken: 0,
    streak: 0,
    session: { pass: 0, total: 0 },
    bcChoice: null,
    skipRunIn: null,    // set during `runin`; any input calls it to jump ahead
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

  function rebuildOrder() {
    var want = ui.filter.value;
    var idx = [];
    state.payload.drills.forEach(function (d, i) {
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
    var html = '<option value="all">all categories (' + state.payload.drills.length + ')</option>';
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

  function timedMode() {
    var el = document.getElementById('timed');
    return !el || el.checked;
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
    if (!timedMode()) {
      // relaxed mode: no countdown, no timeout — time still recorded in ms
      ui.timer.className = 'timerbar';
      ui.timer.style.width = '100%';
      return;
    }
    var total = Math.max(1, seconds || 5) * 1000;
    // the countdown always measures from NOW, never from a start stamp that may
    // predate the position appearing on screen
    var deadline = Date.now() + total;
    state.deadline = deadline;
    ui.timer.className = 'timerbar';
    ui.timer.style.width = '100%';
    state.ticker = setInterval(function () {
      if (token !== state.runToken || state.phase !== 'active') { stopTimer(); return; }
      var left = deadline - Date.now();
      var frac = Math.max(0, left / total);
      ui.timer.style.width = (frac * 100).toFixed(1) + '%';
      ui.timer.className = 'timerbar' + (frac < 0.34 ? (frac < 0.15 ? ' out' : ' low') : '');
      if (left <= 0) { stopTimer(); finish('timeout', null, 'timeout'); }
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
  }

  function show(at) {
    cancelPending();
    state.at = Math.max(0, Math.min(at, state.order.length - 1));
    var drill = current();
    if (!drill) {
      ui.prompt.textContent = 'no drills match this filter.';
      return;
    }
    var token = state.runToken;
    state.phase = 'runin';
    state.bcChoice = null;
    hideReveal();
    ui.bc.classList.add('hidden');
    renderHead(drill);
    ui.timer.className = 'timerbar';
    ui.timer.style.width = '100%';
    board.setMode('idle');
    board.clearMarks();
    ui.prompt.className = 'prompt';
    ui.prompt.textContent = (drill.prev_plies || []).length ? 'watch…' : 'ready';

    var startFen = (drill.prev_plies || []).length ? drill.prev_fen : drill.fen;
    board.setPosition(startFen, { orientation: orientationFor(drill) });

    var moves = (drill.prev_plies || []).slice();
    var step = function (i) {
      if (token !== state.runToken || state.phase !== 'runin') return;  // navigated away / skipped
      if (i >= moves.length) { begin(drill, token); return; }
      board.playMove(moves[i], { animate: true }).then(function () {
        setTimeout(function () { step(i + 1); }, RUN_IN_MS - 180);
      });
    };
    if (moves.length) {
      // any click or keypress cuts the animation short and starts the drill on
      // a full, fresh clock — watching the same three plies again is not the
      // skill being trained
      state.skipRunIn = function () { begin(drill, token); };
      ui.prompt.textContent = 'watch… (click or press any key to skip)';
      setTimeout(function () { step(0); }, 350);
    } else {
      begin(drill, token);
    }
  }

  /* True when a run-in was pending and has just been skipped. */
  function skipRunIn() {
    if (state.phase !== 'runin' || !state.skipRunIn) return false;
    var fn = state.skipRunIn;
    state.skipRunIn = null;
    fn();
    return true;
  }

  function begin(drill, token) {
    if (token !== state.runToken || state.phase !== 'runin') return;
    state.skipRunIn = null;
    // authoritative: the drill FEN, not whatever the run-in ended on
    board.setPosition(drill.fen, { orientation: orientationFor(drill), keepMarks: true });
    state.phase = 'active';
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
    startTimer(drill.timer_seconds);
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
    // 2s yes/no timer used to leave no time at all to point at the piece
    startTimer(BLUNDER_CHECK_FOLLOWUP_SECONDS, true);
  }

  function onSquare(square) {
    if (state.phase !== 'active') return;
    var drill = current();
    var truth = drill.blunder_check || { answer: false, squares: [] };
    var hit = (truth.squares || []).indexOf(square) >= 0;
    finish(hit ? 'pass' : 'fail', null, hit ? 'best' : 'mistake', square);
  }

  function finish(result, moveUci, verdict, label) {
    // Only a LIVE drill can produce an attempt. Anything that arrives while the
    // run-in is still playing, after the drill was already answered, or from a
    // stale callback belonging to a drill the user navigated away from, is
    // dropped — it must not reach Progress and must not move the counters.
    if (state.phase !== 'active') return;
    var drillNow = current();
    if (!drillNow) return;
    stopTimer();
    state.phase = 'done';
    var drill = drillNow;
    board.setMode('idle');
    ui.bc.classList.add('hidden');
    ui.prompt.className = 'prompt';
    // the prompt was still asking a question that had already been answered
    ui.prompt.textContent = 'answered — n for next';

    if (result === 'pass') { state.streak += 1; } else { state.streak = 0; }
    state.session.total += 1;
    if (result === 'pass') state.session.pass += 1;
    ui.streak.textContent = state.streak;
    ui.acc.textContent = state.session.pass + '/' + state.session.total;

    var titles = {
      best: 'Best move', good: 'Good move', inaccuracy: 'Inaccuracy',
      mistake: 'Mistake', same_mistake: 'That is the move you played in the game',
      timeout: 'Out of time',
    };
    var kind = result === 'timeout' ? 'timeout' : verdict;
    var sub;
    if (drill.type === 'blunder_check') {
      var truth = drill.blunder_check || {};
      sub = truth.answer
        ? 'Yes — hanging on ' + (truth.squares || []).join(', ')
        : 'No — nothing was hanging.';
      setVerdict(result === 'pass' ? 'pass' : (result === 'timeout' ? 'timeout' : 'fail'),
                 result === 'pass' ? 'Correct' : (result === 'timeout' ? 'Out of time' : 'Wrong'),
                 sub);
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
      setVerdict(kind || 'unknown', title, sub);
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

    Progress.record({
      drill_id: drill.id,
      ts: new Date().toISOString(),
      result: result,
      move_uci: moveUci || null,
      ms: elapsedMs(),
    });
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
    // a click anywhere on the board area skips the run-in
    $('board').addEventListener('mousedown', function () { skipRunIn(); }, true);

    document.addEventListener('keydown', function (ev) {
      if (ev.metaKey || ev.ctrlKey || ev.altKey) return;
      var tag = (ev.target && ev.target.tagName) || '';
      if (tag === 'INPUT' || tag === 'SELECT' || tag === 'TEXTAREA') return;
      var key = ev.key;

      // ordering matters: during a LIVE blunder_check, `n` is the answer "no",
      // not "next drill". Once the drill is answered (or it is any other type)
      // `n` goes back to meaning next, which is what the footer says.
      var drill = current();
      var liveBlunderCheck = state.phase === 'active' && drill &&
                             drill.type === 'blunder_check' && state.bcChoice == null;
      if (liveBlunderCheck && (key === 'y' || key === 'Y')) {
        ev.preventDefault(); onBlunderAnswer('yes'); return;
      }
      if (liveBlunderCheck && (key === 'n' || key === 'N')) {
        ev.preventDefault(); onBlunderAnswer('no'); return;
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
