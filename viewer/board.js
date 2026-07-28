/* board.js — SVG chessboard, click-to-move only (docs/DESIGN.md v1).
 *
 * Zero dependencies beyond window.Chess (vendor/chess.js, classic script).
 * No external requests: the piece artwork below is inlined.
 *
 * Piece artwork: the "cburnett" set by Colin M. L. Burnett, CC BY-SA 3.0 /
 * GFDL — https://commons.wikimedia.org/wiki/Category:SVG_chess_pieces
 * Taken verbatim from python-chess (chess/svg.py, GPL-3.0), with each group's
 * `id` attribute stripped so the same piece can appear many times in one DOM.
 * Native geometry is 45x45 per square, which is why SQ === 45 below.
 *
 * Usage:
 *   const board = createBoard(document.querySelector('#board'), {
 *     onMove: (m) => {...},        // {from,to,promotion,uci,san} — already applied
 *     onSquare: (sq) => {...},     // only in 'square' mode
 *   });
 *   board.setPosition(fen, {orientation: 'w'});
 *   await board.playMove('e2e4', {animate: true});
 *   board.setMode('move' | 'square' | 'idle');
 *   board.mark(['e5'], 'danger');
 */
(function (global) {
  'use strict';

  var PIECES = {
  "P": "<g class=\"white pawn\"><path d=\"M22.5 9c-2.21 0-4 1.79-4 4 0 .89.29 1.71.78 2.38C17.33 16.5 16 18.59 16 21c0 2.03.94 3.84 2.41 5.03-3 1.06-7.41 5.55-7.41 13.47h23c0-7.92-4.41-12.41-7.41-13.47 1.47-1.19 2.41-3 2.41-5.03 0-2.41-1.33-4.5-3.28-5.62.49-.67.78-1.49.78-2.38 0-2.21-1.79-4-4-4z\" fill=\"#fff\" stroke=\"#000\" stroke-width=\"1.5\" stroke-linecap=\"round\"/></g>",
  "N": "<g class=\"white knight\" fill=\"none\" fill-rule=\"evenodd\" stroke=\"#000\" stroke-width=\"1.5\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><path d=\"M 22,10 C 32.5,11 38.5,18 38,39 L 15,39 C 15,30 25,32.5 23,18\" style=\"fill:#ffffff; stroke:#000000;\"/><path d=\"M 24,18 C 24.38,20.91 18.45,25.37 16,27 C 13,29 13.18,31.34 11,31 C 9.958,30.06 12.41,27.96 11,28 C 10,28 11.19,29.23 10,30 C 9,30 5.997,31 6,26 C 6,24 12,14 12,14 C 12,14 13.89,12.1 14,10.5 C 13.27,9.506 13.5,8.5 13.5,7.5 C 14.5,6.5 16.5,10 16.5,10 L 18.5,10 C 18.5,10 19.28,8.008 21,7 C 22,7 22,10 22,10\" style=\"fill:#ffffff; stroke:#000000;\"/><path d=\"M 9.5 25.5 A 0.5 0.5 0 1 1 8.5,25.5 A 0.5 0.5 0 1 1 9.5 25.5 z\" style=\"fill:#000000; stroke:#000000;\"/><path d=\"M 15 15.5 A 0.5 1.5 0 1 1 14,15.5 A 0.5 1.5 0 1 1 15 15.5 z\" transform=\"matrix(0.866,0.5,-0.5,0.866,9.693,-5.173)\" style=\"fill:#000000; stroke:#000000;\"/></g>",
  "B": "<g class=\"white bishop\" fill=\"none\" fill-rule=\"evenodd\" stroke=\"#000\" stroke-width=\"1.5\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><g fill=\"#fff\" stroke-linecap=\"butt\"><path d=\"M9 36c3.39-.97 10.11.43 13.5-2 3.39 2.43 10.11 1.03 13.5 2 0 0 1.65.54 3 2-.68.97-1.65.99-3 .5-3.39-.97-10.11.46-13.5-1-3.39 1.46-10.11.03-13.5 1-1.354.49-2.323.47-3-.5 1.354-1.94 3-2 3-2zM15 32c2.5 2.5 12.5 2.5 15 0 .5-1.5 0-2 0-2 0-2.5-2.5-4-2.5-4 5.5-1.5 6-11.5-5-15.5-11 4-10.5 14-5 15.5 0 0-2.5 1.5-2.5 4 0 0-.5.5 0 2zM25 8a2.5 2.5 0 1 1-5 0 2.5 2.5 0 1 1 5 0z\"/></g><path d=\"M17.5 26h10M15 30h15m-7.5-14.5v5M20 18h5\" stroke-linejoin=\"miter\"/></g>",
  "R": "<g class=\"white rook\" fill=\"#fff\" fill-rule=\"evenodd\" stroke=\"#000\" stroke-width=\"1.5\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><path d=\"M9 39h27v-3H9v3zM12 36v-4h21v4H12zM11 14V9h4v2h5V9h5v2h5V9h4v5\" stroke-linecap=\"butt\"/><path d=\"M34 14l-3 3H14l-3-3\"/><path d=\"M31 17v12.5H14V17\" stroke-linecap=\"butt\" stroke-linejoin=\"miter\"/><path d=\"M31 29.5l1.5 2.5h-20l1.5-2.5\"/><path d=\"M11 14h23\" fill=\"none\" stroke-linejoin=\"miter\"/></g>",
  "Q": "<g class=\"white queen\" fill=\"#fff\" fill-rule=\"evenodd\" stroke=\"#000\" stroke-width=\"1.5\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><path d=\"M8 12a2 2 0 1 1-4 0 2 2 0 1 1 4 0zM24.5 7.5a2 2 0 1 1-4 0 2 2 0 1 1 4 0zM41 12a2 2 0 1 1-4 0 2 2 0 1 1 4 0zM16 8.5a2 2 0 1 1-4 0 2 2 0 1 1 4 0zM33 9a2 2 0 1 1-4 0 2 2 0 1 1 4 0z\"/><path d=\"M9 26c8.5-1.5 21-1.5 27 0l2-12-7 11V11l-5.5 13.5-3-15-3 15-5.5-14V25L7 14l2 12zM9 26c0 2 1.5 2 2.5 4 1 1.5 1 1 .5 3.5-1.5 1-1.5 2.5-1.5 2.5-1.5 1.5.5 2.5.5 2.5 6.5 1 16.5 1 23 0 0 0 1.5-1 0-2.5 0 0 .5-1.5-1-2.5-.5-2.5-.5-2 .5-3.5 1-2 2.5-2 2.5-4-8.5-1.5-18.5-1.5-27 0z\" stroke-linecap=\"butt\"/><path d=\"M11.5 30c3.5-1 18.5-1 22 0M12 33.5c6-1 15-1 21 0\" fill=\"none\"/></g>",
  "K": "<g class=\"white king\" fill=\"none\" fill-rule=\"evenodd\" stroke=\"#000\" stroke-width=\"1.5\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><path d=\"M22.5 11.63V6M20 8h5\" stroke-linejoin=\"miter\"/><path d=\"M22.5 25s4.5-7.5 3-10.5c0 0-1-2.5-3-2.5s-3 2.5-3 2.5c-1.5 3 3 10.5 3 10.5\" fill=\"#fff\" stroke-linecap=\"butt\" stroke-linejoin=\"miter\"/><path d=\"M11.5 37c5.5 3.5 15.5 3.5 21 0v-7s9-4.5 6-10.5c-4-6.5-13.5-3.5-16 4V27v-3.5c-3.5-7.5-13-10.5-16-4-3 6 5 10 5 10V37z\" fill=\"#fff\"/><path d=\"M11.5 30c5.5-3 15.5-3 21 0m-21 3.5c5.5-3 15.5-3 21 0m-21 3.5c5.5-3 15.5-3 21 0\"/></g>",
  "p": "<g class=\"black pawn\"><path d=\"M22.5 9c-2.21 0-4 1.79-4 4 0 .89.29 1.71.78 2.38C17.33 16.5 16 18.59 16 21c0 2.03.94 3.84 2.41 5.03-3 1.06-7.41 5.55-7.41 13.47h23c0-7.92-4.41-12.41-7.41-13.47 1.47-1.19 2.41-3 2.41-5.03 0-2.41-1.33-4.5-3.28-5.62.49-.67.78-1.49.78-2.38 0-2.21-1.79-4-4-4z\" fill=\"#000\" stroke=\"#000\" stroke-width=\"1.5\" stroke-linecap=\"round\"/></g>",
  "n": "<g class=\"black knight\" fill=\"none\" fill-rule=\"evenodd\" stroke=\"#000\" stroke-width=\"1.5\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><path d=\"M 22,10 C 32.5,11 38.5,18 38,39 L 15,39 C 15,30 25,32.5 23,18\" style=\"fill:#000000; stroke:#000000;\"/><path d=\"M 24,18 C 24.38,20.91 18.45,25.37 16,27 C 13,29 13.18,31.34 11,31 C 9.958,30.06 12.41,27.96 11,28 C 10,28 11.19,29.23 10,30 C 9,30 5.997,31 6,26 C 6,24 12,14 12,14 C 12,14 13.89,12.1 14,10.5 C 13.27,9.506 13.5,8.5 13.5,7.5 C 14.5,6.5 16.5,10 16.5,10 L 18.5,10 C 18.5,10 19.28,8.008 21,7 C 22,7 22,10 22,10\" style=\"fill:#000000; stroke:#000000;\"/><path d=\"M 9.5 25.5 A 0.5 0.5 0 1 1 8.5,25.5 A 0.5 0.5 0 1 1 9.5 25.5 z\" style=\"fill:#ececec; stroke:#ececec;\"/><path d=\"M 15 15.5 A 0.5 1.5 0 1 1 14,15.5 A 0.5 1.5 0 1 1 15 15.5 z\" transform=\"matrix(0.866,0.5,-0.5,0.866,9.693,-5.173)\" style=\"fill:#ececec; stroke:#ececec;\"/><path d=\"M 24.55,10.4 L 24.1,11.85 L 24.6,12 C 27.75,13 30.25,14.49 32.5,18.75 C 34.75,23.01 35.75,29.06 35.25,39 L 35.2,39.5 L 37.45,39.5 L 37.5,39 C 38,28.94 36.62,22.15 34.25,17.66 C 31.88,13.17 28.46,11.02 25.06,10.5 L 24.55,10.4 z \" style=\"fill:#ececec; stroke:none;\"/></g>",
  "b": "<g class=\"black bishop\" fill=\"none\" fill-rule=\"evenodd\" stroke=\"#000\" stroke-width=\"1.5\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><path d=\"M9 36c3.39-.97 10.11.43 13.5-2 3.39 2.43 10.11 1.03 13.5 2 0 0 1.65.54 3 2-.68.97-1.65.99-3 .5-3.39-.97-10.11.46-13.5-1-3.39 1.46-10.11.03-13.5 1-1.354.49-2.323.47-3-.5 1.354-1.94 3-2 3-2zm6-4c2.5 2.5 12.5 2.5 15 0 .5-1.5 0-2 0-2 0-2.5-2.5-4-2.5-4 5.5-1.5 6-11.5-5-15.5-11 4-10.5 14-5 15.5 0 0-2.5 1.5-2.5 4 0 0-.5.5 0 2zM25 8a2.5 2.5 0 1 1-5 0 2.5 2.5 0 1 1 5 0z\" fill=\"#000\" stroke-linecap=\"butt\"/><path d=\"M17.5 26h10M15 30h15m-7.5-14.5v5M20 18h5\" stroke=\"#fff\" stroke-linejoin=\"miter\"/></g>",
  "r": "<g class=\"black rook\" fill=\"#000\" fill-rule=\"evenodd\" stroke=\"#000\" stroke-width=\"1.5\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><path d=\"M9 39h27v-3H9v3zM12.5 32l1.5-2.5h17l1.5 2.5h-20zM12 36v-4h21v4H12z\" stroke-linecap=\"butt\"/><path d=\"M14 29.5v-13h17v13H14z\" stroke-linecap=\"butt\" stroke-linejoin=\"miter\"/><path d=\"M14 16.5L11 14h23l-3 2.5H14zM11 14V9h4v2h5V9h5v2h5V9h4v5H11z\" stroke-linecap=\"butt\"/><path d=\"M12 35.5h21M13 31.5h19M14 29.5h17M14 16.5h17M11 14h23\" fill=\"none\" stroke=\"#fff\" stroke-width=\"1\" stroke-linejoin=\"miter\"/></g>",
  "q": "<g class=\"black queen\" fill=\"#000\" fill-rule=\"evenodd\" stroke=\"#000\" stroke-width=\"1.5\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><g fill=\"#000\" stroke=\"none\"><circle cx=\"6\" cy=\"12\" r=\"2.75\"/><circle cx=\"14\" cy=\"9\" r=\"2.75\"/><circle cx=\"22.5\" cy=\"8\" r=\"2.75\"/><circle cx=\"31\" cy=\"9\" r=\"2.75\"/><circle cx=\"39\" cy=\"12\" r=\"2.75\"/></g><path d=\"M9 26c8.5-1.5 21-1.5 27 0l2.5-12.5L31 25l-.3-14.1-5.2 13.6-3-14.5-3 14.5-5.2-13.6L14 25 6.5 13.5 9 26zM9 26c0 2 1.5 2 2.5 4 1 1.5 1 1 .5 3.5-1.5 1-1.5 2.5-1.5 2.5-1.5 1.5.5 2.5.5 2.5 6.5 1 16.5 1 23 0 0 0 1.5-1 0-2.5 0 0 .5-1.5-1-2.5-.5-2.5-.5-2 .5-3.5 1-2 2.5-2 2.5-4-8.5-1.5-18.5-1.5-27 0z\" stroke-linecap=\"butt\"/><path d=\"M11 38.5a35 35 1 0 0 23 0\" fill=\"none\" stroke-linecap=\"butt\"/><path d=\"M11 29a35 35 1 0 1 23 0M12.5 31.5h20M11.5 34.5a35 35 1 0 0 22 0M10.5 37.5a35 35 1 0 0 24 0\" fill=\"none\" stroke=\"#fff\"/></g>",
  "k": "<g class=\"black king\" fill=\"none\" fill-rule=\"evenodd\" stroke=\"#000\" stroke-width=\"1.5\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><path d=\"M22.5 11.63V6\" stroke-linejoin=\"miter\"/><path d=\"M22.5 25s4.5-7.5 3-10.5c0 0-1-2.5-3-2.5s-3 2.5-3 2.5c-1.5 3 3 10.5 3 10.5\" fill=\"#000\" stroke-linecap=\"butt\" stroke-linejoin=\"miter\"/><path d=\"M11.5 37c5.5 3.5 15.5 3.5 21 0v-7s9-4.5 6-10.5c-4-6.5-13.5-3.5-16 4V27v-3.5c-3.5-7.5-13-10.5-16-4-3 6 5 10 5 10V37z\" fill=\"#000\"/><path d=\"M20 8h5\" stroke-linejoin=\"miter\"/><path d=\"M32 29.5s8.5-4 6.03-9.65C34.15 14 25 18 22.5 24.5l.01 2.1-.01-2.1C20 18 9.906 14 6.997 19.85c-2.497 5.65 4.853 9 4.853 9M11.5 30c5.5-3 15.5-3 21 0m-21 3.5c5.5-3 15.5-3 21 0m-21 3.5c5.5-3 15.5-3 21 0\" stroke=\"#fff\"/></g>"
  };

  var SQ = 45;
  var BOARD = SQ * 8;
  var FILES = 'abcdefgh';
  var ANIM_MS = 180;
  var SVG_NS = 'http://www.w3.org/2000/svg';

  function el(name, attrs) {
    var node = document.createElementNS(SVG_NS, name);
    for (var k in attrs) if (attrs[k] != null) node.setAttribute(k, attrs[k]);
    return node;
  }

  function squareName(file, rank) {
    return FILES[file] + (rank + 1);
  }

  function parseFen(fen) {
    // → {e4: 'P', ...}; only the placement field matters here.
    var rows = String(fen).split(' ')[0].split('/');
    var map = {};
    for (var r = 0; r < 8; r++) {
      var rank = 7 - r;
      var file = 0;
      var row = rows[r] || '';
      for (var i = 0; i < row.length; i++) {
        var c = row[i];
        if (c >= '1' && c <= '8') {
          file += Number(c);
        } else {
          map[squareName(file, rank)] = c;
          file++;
        }
      }
    }
    return map;
  }

  function createBoard(container, opts) {
    opts = opts || {};

    var svg = el('svg', {
      viewBox: '0 0 ' + BOARD + ' ' + BOARD,
      class: 'cb-board',
      role: 'img',
    });
    var layers = {
      squares: el('g', { class: 'cb-squares' }),
      marks: el('g', { class: 'cb-marks' }),
      pieces: el('g', { class: 'cb-pieces' }),
      hints: el('g', { class: 'cb-hints' }),
    };
    svg.appendChild(layers.squares);
    svg.appendChild(layers.marks);
    svg.appendChild(layers.pieces);
    svg.appendChild(layers.hints);
    container.innerHTML = '';
    container.appendChild(svg);

    var promoBox = document.createElement('div');
    promoBox.className = 'cb-promo hidden';
    container.appendChild(promoBox);

    var state = {
      game: new global.Chess(),
      orientation: 'w',
      mode: 'idle',
      selected: null,
      pieceEls: {},
      marks: [],
      pendingPromo: null,
    };

    // ------------------------------------------------------------ geometry

    function xy(square) {
      var file = FILES.indexOf(square[0]);
      var rank = Number(square[1]) - 1;
      if (state.orientation === 'b') { file = 7 - file; rank = 7 - rank; }
      return { x: file * SQ, y: (7 - rank) * SQ };
    }

    function squareAt(clientX, clientY) {
      var box = svg.getBoundingClientRect();
      if (!box.width || !box.height) return null;
      var col = Math.floor(((clientX - box.left) / box.width) * 8);
      var row = Math.floor(((clientY - box.top) / box.height) * 8);
      if (col < 0 || col > 7 || row < 0 || row > 7) return null;
      var file = col;
      var rank = 7 - row;
      if (state.orientation === 'b') { file = 7 - file; rank = 7 - rank; }
      return squareName(file, rank);
    }

    // ------------------------------------------------------------ drawing

    function drawSquares() {
      layers.squares.innerHTML = '';
      for (var rank = 0; rank < 8; rank++) {
        for (var file = 0; file < 8; file++) {
          var name = squareName(file, rank);
          var p = xy(name);
          var light = (file + rank) % 2 === 1;
          layers.squares.appendChild(el('rect', {
            x: p.x, y: p.y, width: SQ, height: SQ,
            class: 'cb-sq ' + (light ? 'light' : 'dark'),
          }));
          if ((state.orientation === 'w' && rank === 0) ||
              (state.orientation === 'b' && rank === 7)) {
            var f = el('text', {
              x: p.x + SQ - 3, y: p.y + SQ - 3,
              class: 'cb-coord ' + (light ? 'on-light' : 'on-dark'),
              'text-anchor': 'end',
            });
            f.textContent = name[0];
            layers.squares.appendChild(f);
          }
          if ((state.orientation === 'w' && file === 0) ||
              (state.orientation === 'b' && file === 7)) {
            var t = el('text', {
              x: p.x + 3, y: p.y + 12,
              class: 'cb-coord ' + (light ? 'on-light' : 'on-dark'),
            });
            t.textContent = name[1];
            layers.squares.appendChild(t);
          }
        }
      }
    }

    function drawPieces() {
      layers.pieces.innerHTML = '';
      state.pieceEls = {};
      var map = parseFen(state.game.fen());
      Object.keys(map).forEach(function (sq) {
        var art = PIECES[map[sq]];
        if (!art) return;
        var p = xy(sq);
        var g = el('g', { class: 'cb-piece', transform: 'translate(' + p.x + ',' + p.y + ')' });
        g.innerHTML = art;
        g.dataset.square = sq;
        layers.pieces.appendChild(g);
        state.pieceEls[sq] = g;
      });
    }

    function drawMarks() {
      layers.marks.innerHTML = '';
      state.marks.forEach(function (m) {
        var p = xy(m.square);
        layers.marks.appendChild(el('rect', {
          x: p.x, y: p.y, width: SQ, height: SQ,
          class: 'cb-mark ' + m.kind,
        }));
      });
      if (state.selected) {
        var s = xy(state.selected);
        layers.marks.appendChild(el('rect', {
          x: s.x, y: s.y, width: SQ, height: SQ, class: 'cb-mark selected',
        }));
      }
    }

    function drawHints(targets) {
      layers.hints.innerHTML = '';
      (targets || []).forEach(function (t) {
        var p = xy(t.to);
        if (t.capture) {
          layers.hints.appendChild(el('circle', {
            cx: p.x + SQ / 2, cy: p.y + SQ / 2, r: SQ / 2 - 2, class: 'cb-hint capture',
          }));
        } else {
          layers.hints.appendChild(el('circle', {
            cx: p.x + SQ / 2, cy: p.y + SQ / 2, r: SQ / 6, class: 'cb-hint',
          }));
        }
      });
    }

    function redraw() {
      drawSquares();
      drawMarks();
      drawPieces();
      drawHints(null);
    }

    // ------------------------------------------------------- interaction

    function legalFrom(square) {
      var moves = state.game.moves({ square: square, verbose: true }) || [];
      return moves.map(function (m) {
        return { to: m.to, capture: m.flags.indexOf('c') >= 0 || m.flags.indexOf('e') >= 0,
                 promotion: m.flags.indexOf('p') >= 0 };
      });
    }

    function select(square) {
      var piece = state.game.get(square);
      if (!piece || piece.color !== state.game.turn()) return false;
      var targets = legalFrom(square);
      if (!targets.length) return false;
      state.selected = square;
      drawMarks();
      drawHints(targets);
      return true;
    }

    function deselect() {
      state.selected = null;
      drawMarks();
      drawHints(null);
    }

    function showPromo(from, to) {
      state.pendingPromo = { from: from, to: to };
      var color = state.game.turn();
      promoBox.innerHTML = '';
      ['q', 'r', 'b', 'n'].forEach(function (kind) {
        var btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'cb-promo-btn' + (kind === 'q' ? ' default' : '');
        btn.title = { q: 'Queen', r: 'Rook', b: 'Bishop', n: 'Knight' }[kind];
        var mini = el('svg', { viewBox: '0 0 45 45' });
        mini.innerHTML = PIECES[color === 'w' ? kind.toUpperCase() : kind];
        btn.appendChild(mini);
        btn.addEventListener('click', function (ev) {
          ev.stopPropagation();
          hidePromo();
          commit(from, to, kind);
        });
        promoBox.appendChild(btn);
      });
      var cancel = document.createElement('button');
      cancel.type = 'button';
      cancel.className = 'cb-promo-cancel';
      cancel.textContent = 'cancel';
      cancel.addEventListener('click', function (ev) { ev.stopPropagation(); hidePromo(); });
      promoBox.appendChild(cancel);
      promoBox.classList.remove('hidden');
    }

    function hidePromo() {
      state.pendingPromo = null;
      promoBox.classList.add('hidden');
      deselect();
    }

    function commit(from, to, promotion) {
      var move = state.game.move({ from: from, to: to, promotion: promotion || 'q' });
      if (!move) { deselect(); return; }
      state.selected = null;
      redraw();
      api.mark([{ square: from, kind: 'lastmove' }, { square: to, kind: 'lastmove' }]);
      if (opts.onMove) {
        opts.onMove({
          from: from, to: to, promotion: move.promotion || null,
          uci: from + to + (move.promotion || ''), san: move.san,
        });
      }
    }

    svg.addEventListener('click', function (ev) {
      if (state.mode === 'square') {
        var sq = squareAt(ev.clientX, ev.clientY);
        if (sq && opts.onSquare) opts.onSquare(sq);
        return;
      }
      if (state.mode !== 'move' || state.pendingPromo) return;
      var square = squareAt(ev.clientX, ev.clientY);
      if (!square) return;
      if (state.selected) {
        if (square === state.selected) { deselect(); return; }
        var targets = legalFrom(state.selected).filter(function (t) { return t.to === square; });
        if (targets.length) {
          if (targets.some(function (t) { return t.promotion; })) {
            showPromo(state.selected, square);
          } else {
            commit(state.selected, square, null);
          }
          return;
        }
      }
      if (!select(square)) deselect();
    });

    // --------------------------------------------------------------- api

    var api = {
      get game() { return state.game; },
      get orientation() { return state.orientation; },

      setPosition: function (fen, options) {
        options = options || {};
        var loaded = state.game.load(fen);
        if (!loaded) return false;
        if (options.orientation) state.orientation = options.orientation === 'b' ? 'b' : 'w';
        state.selected = null;
        state.marks = options.keepMarks ? state.marks : [];
        hidePromo();
        redraw();
        return true;
      },

      setOrientation: function (side) {
        state.orientation = side === 'b' ? 'b' : 'w';
        redraw();
      },

      setMode: function (mode) {
        state.mode = mode;
        container.classList.toggle('cb-interactive', mode === 'move' || mode === 'square');
        container.classList.toggle('cb-picking', mode === 'square');
        if (mode !== 'move') deselect();
      },

      mark: function (marks) {
        state.marks = marks || [];
        drawMarks();
      },

      clearMarks: function () { api.mark([]); },

      /* Play a uci move with a short slide. Resolves when the board is settled. */
      playMove: function (uci, options) {
        options = options || {};
        var from = uci.slice(0, 2), to = uci.slice(2, 4), promo = uci.slice(4, 5) || 'q';
        var mover = state.pieceEls[from];
        var move = state.game.move({ from: from, to: to, promotion: promo });
        if (!move) return Promise.resolve(null);
        var finish = function () {
          redraw();
          api.mark([{ square: from, kind: 'lastmove' }, { square: to, kind: 'lastmove' }]);
          return move;
        };
        if (!options.animate || !mover) return Promise.resolve(finish());
        var dest = xy(to);
        layers.pieces.appendChild(mover); // draw on top of whatever it captures
        mover.classList.add('moving');
        mover.setAttribute('transform', 'translate(' + dest.x + ',' + dest.y + ')');
        return new Promise(function (resolve) {
          setTimeout(function () { resolve(finish()); }, ANIM_MS);
        });
      },

      destroy: function () { container.innerHTML = ''; },
    };

    redraw();
    return api;
  }

  global.createBoard = createBoard;
  global.CB_PIECES = PIECES;
})(window);
