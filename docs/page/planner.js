/* AutoReel's cut planner in JavaScript, for the text a visitor pastes into the page.
   The laptop runs the Python version (autoreel/planning). tests/test_page.py gives both the same texts
   and fails when they cut at different places. (In 3,000 other mixed texts 3 differed, where two cuts are
   equally good and only the last digits decide.) The word lists come from Python, in data.js. */
(() => {
  const L = globalThis.LISTS;
  const WORDS = /[\p{L}\p{N}_]+/gu, WORDS_Q = /[\p{L}\p{N}_']+/gu;
  const STOP = new Set(L.stopwords), TENSION = new Set(L.tension), ABBR = new Set(L.abbreviations);
  const PAUSE = { ",": 0.25, ".": 0.55, "?": 0.75, "!": 0.65 };
  const r2 = (x) => Number(x.toFixed(2));
  const starts = (text, list) => { const t = text.trim().toLowerCase(); return list.some((x) => t.startsWith(x)); };

  /* 1. Give every word a time at reading speed. */
  function timedWords(text) {
    let t = 0;
    return text.split(/\n\s*\n/).filter((p) => p.trim()).map((p) => {
      const words = p.trim().split(/\s+/).map((token) => {
        const chars = [...token], length = 0.4 * (0.55 + 0.09 * Math.min(chars.length, 12));
        const w = { text: token, start: r2(t), end: r2(t + length) };
        t += length + (PAUSE[chars[chars.length - 1]] ?? 0);
        return w;
      });
      t += 1.1;
      return words;
    });
  }

  /* 2. Words to sentences. A very long run is split at its best pause. */
  const endsSentence = (w) => L.endings.some((e) => w.text.endsWith(e)) && !ABBR.has(w.text.toLowerCase());
  function splitRunOn(words) {
    const duration = words[words.length - 1].end - words[0].start;
    if (duration <= 10 || words.length < 6) return [words];
    let bestK = -1, best = 0;
    for (let k = 2; k < words.length - 1; k++) {
      const score = words[k].start - words[k - 1].end + (L.clause.some((c) => words[k - 1].text.endsWith(c)) ? 0.3 : 0);
      if (score > best) { bestK = k; best = score; }
    }
    if (bestK < 0) { if (duration <= 25) return [words]; bestK = Math.floor(words.length / 2); }
    return [...splitRunOn(words.slice(0, bestK)), ...splitRunOn(words.slice(bestK))];
  }
  function buildSentences(paragraphs) {
    const out = [];
    let cur = [];
    const flush = () => {
      if (cur.length) for (const p of splitRunOn(cur)) out.push({ start: p[0].start, end: p[p.length - 1].end, text: p.map((w) => w.text).join(" "), words: p.map((w) => [w.text, w.start, w.end]) });
      cur = [];
    };
    for (const w of paragraphs.flat()) {
      if (cur.length && (w.start - cur[cur.length - 1].end >= 1.2 || w.end - cur[0].start > 25)) flush();
      cur.push(w);
      if (endsSentence(w)) flush();
    }
    flush();
    return out;
  }

  /* 3. How strong is each gap between two sentences: change of topic, pause, a word like "Now". */
  const stem = (w) => { for (const s of ["ing", "ed", "es", "s"]) if (w.endsWith(s) && w.length - s.length >= 3) return w.slice(0, -s.length); return w; };
  function vectors(texts) {
    const docs = texts.map((t) => (t.toLowerCase().match(WORDS) ?? []).filter((w) => !STOP.has(w) && w.length > 1).map(stem));
    const df = new Map();
    for (const d of docs) for (const w of new Set(d)) df.set(w, (df.get(w) ?? 0) + 1);
    return docs.map((d) => {
      const v = new Map();
      for (const w of d) v.set(w, (v.get(w) ?? 0) + 1);
      let n = 0;
      for (const [w, c] of v) { const x = (1 + Math.log(c)) * Math.sqrt(Math.log((1 + docs.length) / (1 + df.get(w))) + 1); v.set(w, x); n += x * x; }
      n = Math.sqrt(n) || 1;
      for (const [w, x] of v) v.set(w, x / n);
      return v;
    });
  }
  const dot = (a, b) => { let s = 0; for (const [w, x] of a) s += x * (b.get(w) ?? 0); return s; };
  const mean = (vs) => { const m = new Map(); for (const v of vs) for (const [w, x] of v) m.set(w, (m.get(w) ?? 0) + x / vs.length); return m; };
  function strengths(S, V) {
    const sims = [];
    for (let g = 0; g < S.length - 1; g++) {
      const l = mean(V.slice(Math.max(0, g - 1), g + 1)), r = mean(V.slice(g + 1, g + 3));
      sims.push(0.5 * (dot(l, r) / (Math.sqrt(dot(l, l)) * Math.sqrt(dot(r, r)) || 1)) + 0.5 * dot(V[g], V[g + 1]));
    }
    const E = 1e-7; // Python uses 32 bit numbers: treat values this close as equal, like it does
    let depth = sims.map((v, i) => {
      let l = i, r = i;
      while (l > 0 && sims[l - 1] >= sims[l] - E) l--;
      while (r < sims.length - 1 && sims[r + 1] >= sims[r] - E) r++;
      return sims[l] - v + sims[r] - v;
    });
    const peak = Math.max(0, ...depth);
    if (peak > 0) depth = depth.map((d) => d / peak);
    return depth.map((d, i) => {
      const pause = Math.min(Math.max(S[i + 1].start - S[i].end, 0) / 1.5, 1);
      return Math.min(Math.max(0.5 * d + 0.25 * pause + (starts(S[i + 1].text, L.markers) ? 0.1 : 0), 0), 1);
    });
  }

  /* 4. Suspense: how much does this sentence make you want the next one? */
  function suspense(S, i, median) {
    const s = S[i], text = s.text.trim(), low = text.toLowerCase(), words = low.match(WORDS_Q) ?? [], why = [];
    let score = 0;
    if (text.endsWith("?")) { score += 0.3; why.push("open question"); }
    const hits = L.phrases.filter((p) => low.includes(p));
    if (hits.length) { score += Math.min(0.3, 0.15 * hits.length); why.push(`'${hits[0]}'`); }
    const tense = [...new Set(words)].filter((w) => TENSION.has(w)).sort();
    if (tense.length) { score += Math.min(0.25, 0.08 * tense.length); why.push("tension: " + tense.slice(0, 3).join(", ")); }
    if (text.endsWith("!") || text.endsWith("...")) { score += 0.1; why.push("strong ending"); }
    if (i < S.length - 1) { const gap = S[i + 1].start - s.end; if (gap >= 0.8) { score += Math.min(0.15, gap / 10); why.push(`pause ${gap.toFixed(1)}s`); } }
    if (median && words.length / Math.max(s.end - s.start, 0.1) > median * 1.25) { score += 0.1; why.push("faster speech"); }
    return { score: Math.round(Math.min(score, 1) * 1000) / 1000, why };
  }

  /* 5. The best cut points for the whole story at once (dynamic programming). */
  const midThought = (text) => { if (starts(text, L.continuations)) return true; const c = [...text.trim()].find((x) => /\p{L}/u.test(x)) ?? ""; return c !== "" && c === c.toLowerCase() && c !== c.toUpperCase(); };
  function cuts(S, G, scores) {
    const n = S.length, best = Array(n + 1).fill(Infinity), prev = Array(n + 1).fill(-1);
    best[0] = 0;
    for (let j = 1; j <= n; j++) {
      const weak = 0.8 * (1 - (j === n ? 1 : 0.35 * G[j - 1] + 0.65 * scores[j - 1].score));
      for (let i = j - 1; i >= 0; i--) {
        const d = S[j - 1].end - S[i].start;
        if (d > L.max && j - i > 1) break;
        if (best[i] === Infinity) continue;
        const off = (d - L.preferred) / L.preferred;
        let c = 0.5 * off * off + weak;
        if (d < L.min) c += (3 * (L.min - d)) / L.min;
        if (i > 0 && midThought(S[i].text)) c += 0.1;
        if (best[i] + c < best[j] - 1e-12) { best[j] = best[i] + c; prev[j] = i; }
      }
    }
    const parts = [];
    for (let j = n; j > 0; j = prev[j]) parts.push([prev[j], j - 1]);
    return parts.reverse();
  }
  function clock(S, seconds = 120) {
    const parts = [];
    let first = 0;
    S.forEach((s, i) => { if (s.end - S[first].start >= seconds && i < S.length - 1) { parts.push([first, i]); first = i + 1; } });
    return [...parts, [first, S.length - 1]];
  }

  globalThis.planStory = (text) => {
    const S = buildSentences(timedWords(text));
    if (!S.length) return null;
    const rates = S.map((s) => (s.text.match(WORDS) ?? []).length / Math.max(s.end - s.start, 0.1)).sort((a, b) => a - b);
    const m = rates.length >> 1, median = rates.length % 2 ? rates[m] : (rates[m - 1] + rates[m]) / 2;
    const scores = S.map((_, i) => suspense(S, i, median));
    return { sentences: S.map((s, i) => ({ ...s, ...scores[i] })), autoreel: cuts(S, strengths(S, vectors(S.map((s) => s.text))), scores), clock: clock(S) };
  };
})();
