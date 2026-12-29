(() => {
  const $ = (s) => document.querySelector(s), S = STORY.sentences, end = S[S.length - 1].end;
  const calm = matchMedia("(prefers-reduced-motion: reduce)").matches;
  const time = (t) => `${Math.floor(t / 60)}:${String(Math.floor(t % 60)).padStart(2, "0")}`;
  const esc = (s) => s.replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);
  const REASON = [[/^open question/, "a question stays open"], [/^'(.+)'/, "it says “$1”"], [/^tension: (.+)/, "tense words: $1"], [/^pause (.+)s/, "a pause of $1 seconds"], [/^faster speech/, "faster speech"], [/^strong ending/, "a strong ending"]];
  const why = (list) => { const t = list.map((r) => { const m = REASON.find(([x]) => x.test(r)); return m ? r.replace(m[0], m[1]) : r; }).join(", ").replace(/\bi\b/g, "I"); return t ? esc(t[0].toUpperCase() + t.slice(1)) + "." : "Nothing here makes you want more."; };

  /* which paragraph (and picture) a sentence belongs to: a pause over a second starts a new one */
  let p = 0;
  const picture = S.map((s, i) => { if (i && s.start - S[i - 1].end > 1.5) p++; return SCENE_OF[Math.min(p, SCENE_OF.length - 1)]; });

  /* the strip on the light table: cut after the first part */
  const uniq = picture.filter((x, i) => x !== picture[i - 1]);
  const frames = (list) => list.map((x) => `<div class="f">${scene(x)}</div>`).join("");
  // reporound: ok, scene() gives our own drawings, never a visitor's text
  $("#stripA").innerHTML = frames([...uniq.slice(0, 5).slice(-4)]);
  // reporound: ok, scene() gives our own drawings, never a visitor's text
  $("#stripB").innerHTML = frames(uniq.slice(5, 11));
  if (!calm) addEventListener("scroll", () => { const y = Math.min(scrollY, 900); $("#stripA").style.translate = `${-y * 0.12}px 0`; $("#stripB").style.translate = `${y * 0.1}px ${y * 0.05}px`; }, { passive: true });

  /* the suspense line */
  let mode = "autoreel", chosen = STORY.autoreel[0][1];
  const svg = $("#graph");
  function draw() {
    const W = svg.clientWidth, H = svg.clientHeight, top = 30, base = H - 26, x = (t) => (t / end) * W, y = (v) => base - (v / 0.6) * (base - top);
    const pts = S.map((s) => [x((s.start + s.end) / 2), y(s.score)]);
    const line = "M" + pts.map((q) => q.map((n) => n.toFixed(1)).join(" ")).join("L");
    const cuts = STORY[mode].slice(0, -1).map(([, b]) => b);
    svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
    svg.innerHTML = `<path class="area" d="${line}L${W} ${base}L0 ${base}z"/><path class="curve" d="${line}"/>`
      + [0, 1, 2, 3, 4, 5, 6, 7].map((m) => `<text class="axis" x="${x(m * 60)}" y="${H - 4}"${m === 7 ? ' text-anchor="end"' : m ? ' text-anchor="middle"' : ""}>${m ? m + " min" : "0"}</text>`).join("")
      + STORY[mode].map(([a, b], i) => `<text class="tag" x="${(x(S[a].start) + x(S[b].end)) / 2}" y="14" text-anchor="middle">Part ${i + 1}</text>`).join("")
      + cuts.map((b) => `<path class="cut" d="M${x((S[b].end + S[b + 1].start) / 2)} 22V${base}"/><circle class="dot" cx="${pts[b][0]}" cy="${pts[b][1]}" r="7"/>`).join("")
      + `<path class="me" d="M${pts[chosen][0]} ${pts[chosen][1]}V${base}"/><circle cx="${pts[chosen][0]}" cy="${pts[chosen][1]}" r="5"/>`;
  }
  function say(i) {
    chosen = i;
    $("#said").innerHTML = `<q>${esc(S[i].text)}</q><p>${time(S[i].start)}, suspense ${Math.round(S[i].score * 100)} of 100. ${why(S[i].why)}</p>`;
    draw();
  }
  function setMode(m) {
    mode = m;
    document.querySelectorAll("[data-mode]").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.mode === m)));
    const parts = STORY[m], ends = parts.slice(0, -1).map(([, b]) => b);
    // reporound: ok, every sentence and reason goes through esc()
    $("#ends").innerHTML = ends.map((b, i) => `<li${S[b].score < 0.2 ? ' class="flat"' : ""}><span>Part ${i + 1} ends with</span><q>${esc(S[b].text)}</q><small>${why(S[b].why)}</small></li>`).join("");
    const all = parts.map(([a, b]) => Math.round(S[b].end - S[a].start));
    $("#sum").textContent = `Parts of ${all.slice(0, -1).join(", ")} and ${all[all.length - 1]} seconds.` + (m === "clock" ? " The clock doesn't know the story, so it stops in the middle of a thought." : " Every part stays between one and a half and three minutes.");
    say(ends[0]);
  }
  document.querySelectorAll("[data-mode]").forEach((b) => b.addEventListener("click", () => setMode(b.dataset.mode)));
  const pick = (e) => { const r = svg.getBoundingClientRect(), t = ((e.clientX - r.left) / r.width) * end; let i = S.findIndex((s) => s.end >= t); if (i < 0) i = S.length - 1; if (i !== chosen) say(i); };
  svg.addEventListener("pointermove", pick); svg.addEventListener("pointerdown", pick);
  addEventListener("resize", draw);
  setMode("autoreel");

  /* the phone */
  const parts = STORY.autoreel;
  let part = 0, playing = false, at = 0, last = 0, shown = "", line = "";
  // reporound: ok, scene() gives our own drawings, never a visitor's text
  $("#parts").innerHTML = parts.map(([a, b], i) => `<button type="button" aria-pressed="${!i}">${scene(picture[b])}<span>Part ${i + 1}</span></button>`).join("");
  const cover = (big, small) => { $("#cover").innerHTML = `<strong>${big}</strong><span>${small}</span>`; $("#cover").classList.remove("gone"); };
  function frame(t) {
    const [a, b] = parts[part], i = Math.max(a, Math.min(b, S.findIndex((s, k) => k >= a && s.end >= t)));
    const s = S[i];
    // reporound: ok, scene() gives our own drawings, never a visitor's text
    if (picture[i] !== shown) { shown = picture[i]; $("#pic").innerHTML = scene(shown); }
    /* three words at a time, the spoken one in yellow, like the subtitles AutoReel burns in */
    let w = s.words.findIndex((x) => x[2] >= t); if (w < 0) w = s.words.length - 1;
    const g = Math.floor(w / 3) * 3, html = s.words.slice(g, g + 3).map((x, k) => (g + k === w ? `<b>${esc(x[0])}</b>` : esc(x[0]))).join(" ");
    // reporound: ok, every word goes through esc() two lines above
    if (html !== line) { line = html; $("#sub").innerHTML = html; }
    $("#bar").style.width = `${(100 * (t - S[a].start)) / (S[b].end - S[a].start)}%`;
  }
  function choose(i) {
    part = i; at = S[parts[i][0]].start; playing = false; shown = ""; frame(at); $("#sub").textContent = line = "";
    $("#play").className = ""; $("#play").setAttribute("aria-label", `Play part ${i + 1}`);
    [...$("#parts").children].forEach((b, k) => b.setAttribute("aria-pressed", String(k === i)));
    cover(`Part ${i + 1}`, "The bell on Kallu Point");
  }
  function tick(now) {
    if (!playing) return;
    at += Math.min(0.1, (now - last) / 1000); last = now;
    const stop = S[parts[part][1]].end;
    if (at >= stop) { playing = false; $("#play").className = ""; const more = part < parts.length - 1; if (more) choose(part + 1); cover(more ? `Part ${part + 1}` : "The end", more ? "is out tomorrow. Or press play now." : "Play part 1 again."); if (!more) { part = 0; at = S[0].start; } return; }
    frame(at); requestAnimationFrame(tick);
  }
  $("#play").addEventListener("click", () => { playing = !playing; $("#play").className = playing ? "on" : ""; $("#play").setAttribute("aria-label", playing ? "Pause" : "Play"); if (playing) { $("#cover").classList.add("gone"); last = performance.now(); requestAnimationFrame(tick); } });
  $("#parts").addEventListener("click", (e) => { const b = e.target.closest("button"); if (b) choose([...$("#parts").children].indexOf(b)); });
  choose(0);
  /* used by the film of this page: show the last seconds of a part */
  globalThis.jumpTo = (i, before = 6) => { choose(i); at = S[parts[i][1]].end - before; $("#play").click(); };

  /* your own text */
  $("#fill").addEventListener("click", () => { $("#text").value = S.map((s, i) => (i && s.start - S[i - 1].end > 1.5 ? "\n\n" : i ? " " : "") + s.text).join(""); $("#form").requestSubmit(); });
  $("#form").addEventListener("submit", (e) => {
    e.preventDefault();
    const text = $("#text").value.slice(0, 60000), n = (text.match(/\S+/g) ?? []).length;
    $("#mine").innerHTML = "";
    if (n < 20) { $("#msg").textContent = "Paste a little more text first."; return; }
    const r = planStory(text), P = r.autoreel;
    $("#msg").textContent = P.length === 1 ? `${n} words fit in one part, so there is nothing to cut.` : `${n} words, about ${Math.round(r.sentences[r.sentences.length - 1].end / 60)} minutes, ${P.length} parts.`;
    // reporound: ok, every sentence and reason goes through esc()
    $("#mine").innerHTML = P.slice(0, 30).map(([a, b], i) => { const s = r.sentences[b], sec = Math.round(s.end - r.sentences[a].start), final = i === P.length - 1; return `<li><span>Part ${i + 1}, ${time(sec)} long, ends with</span><q>${esc(s.text)}</q><small>${final ? "The end of your text." : why(s.why)}</small></li>`; }).join("");
  });
})();
