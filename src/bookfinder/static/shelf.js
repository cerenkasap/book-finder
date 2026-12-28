const $ = (id) => document.getElementById(id);
const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };
if (matchMedia("(hover: none)").matches) $("hint").textContent = "Tap a spine to open it. Swipe to browse.";
const reduceMotion = matchMedia("(prefers-reduced-motion: reduce)").matches;
let data = { books: [], genres: [], suggestions: [], owner: "", title: "" };
let genre = null;
let query = "";

// Stable pseudo-random numbers per title (FNV-1a), so a book always gets the same spine.
function hash(s) { let h = 2166136261; for (const c of s) h = Math.imul(h ^ c.charCodeAt(0), 16777619); return h >>> 0; }
// Bookcloth tones: [background, text].
const CLOTH = [["#7b3b2f","#f6ead8"],["#2f4a5c","#efe6d6"],["#4b5d3a","#f1ead9"],["#c9a96a","#2a2018"],["#e6dccb","#3a2e25"],
  ["#5a3e5d","#f3e8dc"],["#1f2a36","#e9d9b5"],["#a8603c","#fbefe0"],["#8c8a6e","#1f1c16"],["#33413b","#e8dcc2"],
  ["#b8463b","#fff3e6"],["#d8c3a0","#3b2f26"],["#3c3a5c","#efe4d2"],["#6e5a43","#f4ead8"],["#2d5c57","#f3ead8"]];
// Light text on dark covers, dark text on light ones (relative luminance).
function textOn(hex) {
  const [r, g, b] = [1, 3, 5].map((k) => parseInt(hex.slice(k, k + 2), 16) / 255);
  return 0.2126 * r + 0.7152 * g + 0.0722 * b > 0.55 ? "#231a1a" : "#fbf5ec";
}
// The real cover colour when the server found one, else a bookcloth tone from the title.
function spineStyle(title, i, color) {
  const h = hash(title);
  const real = /^#[0-9a-f]{6}$/i.test(color || "");
  const [bg, fg] = real ? [color, textOn(color)] : CLOTH[h % CLOTH.length];
  const height = 176 + (h >>> 4) % 92;                                                 // 176–267 px
  const width = Math.min(56, 28 + Math.round(title.length * 0.35) + ((h >>> 9) % 10)); // longer titles, thicker books
  return `--c:${bg};--fg:${fg};--h:${height}px;--w:${width}px;--i:${Math.min(i, 60)}`;
}
const MONTHS = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"];
const finished = (iso) => `Finished ${MONTHS[+iso.slice(5, 7) - 1]} ${iso.slice(0, 4)}`;

// ---- Search: plain words over title, author, genres and blurb; best matches first.
const STOP = new Set("a an and the of to in on for with about me my i some any book books read like that is are by".split(" "));
const words = (s) => s.toLowerCase().normalize("NFKD").replace(/[^\p{L}\p{N}\s-]/gu, " ").split(/\s+/)
  .filter((w) => w.length > 1 && !STOP.has(w));
// Everyday words people search with, mapped to the genre names Hardcover uses.
const ALIASES = { funny: "humor", hilarious: "humor", sad: "literary", scary: "horror", spooky: "horror",
  love: "romance", romantic: "romance", space: "sci-fi", future: "sci-fi", magic: "fantasy", dragons: "fantasy",
  murder: "mystery", crime: "mystery", thriller: "thriller", biography: "memoir", biographies: "memoir",
  true: "memoir", life: "memoir", mind: "psychology", habits: "self help", calm: "self help", past: "history" };
function score(b, terms) {
  const title = b.title.toLowerCase(), author = b.author.toLowerCase();
  const genres = b.genres.join(" ").toLowerCase(), desc = (b.description || "").toLowerCase();
  let s = 0;
  for (const t of terms) {
    if (ALIASES[t] && genres.includes(ALIASES[t])) s += 3;
    const stem = t.length > 4 ? t.replace(/(ies|es|s|ing|ed)$/, "") : t; // "mysteries" finds "mystery"
    if (title.includes(stem)) s += 5;
    if (author.includes(stem)) s += 4;
    if (genres.includes(stem)) s += 3;
    if (desc.includes(stem)) s += 1;
  }
  return s;
}
function visible() {
  let books = data.books.filter((b) => !genre || b.genres.includes(genre));
  const terms = words(query);
  if (terms.length) {
    books = books.map((b) => [b, score(b, terms)]).filter(([, s]) => s > 0)
      .sort((x, y) => y[1] - x[1]).map(([b]) => b);
  }
  return { books, searching: terms.length > 0 };
}

// ---- Hover card
const tip = $("tip");
function showTip(target, info) {
  $("tip-t").textContent = info.title;
  $("tip-a").textContent = info.author || "";
  $("tip-m").textContent = info.meta;
  $("tip-g").textContent = info.genre || ""; $("tip-g").hidden = !info.genre;
  const r = target.getBoundingClientRect();
  tip.classList.add("on");
  const w = tip.offsetWidth, h = tip.offsetHeight;
  const left = Math.max(8, Math.min(innerWidth - w - 8, r.left + r.width / 2 - w / 2));
  const top = r.top - h - 12 > 8 ? r.top - h - 12 : r.bottom + 12;
  tip.style.left = `${left}px`; tip.style.top = `${top}px`;
}
const hideTip = () => tip.classList.remove("on");
addEventListener("scroll", hideTip, { passive: true });

function spine(info, i, onOpen) {
  const s = el("button", "spine serif");
  s.type = "button";
  s.style.cssText = spineStyle(info.title, i, info.color);
  s.setAttribute("aria-label", info.author ? `${info.title} by ${info.author}` : info.title);
  s.append(el("span", "band"), el("span", "t", info.title), el("span", "a", info.author ? info.author.split(" ").at(-1) : ""));
  s.addEventListener("pointerenter", () => showTip(s, info));
  s.addEventListener("pointerleave", hideTip);
  s.addEventListener("focus", () => showTip(s, info));
  s.addEventListener("blur", hideTip);
  if (onOpen) s.addEventListener("click", () => { hideTip(); onOpen(); });
  return s;
}

function render() {
  hideTip();
  const { books, searching } = visible();
  const n = data.books.length;
  $("q").placeholder = innerWidth < 500 ? `Search my ${n} books` : `Search my ${n} book${n === 1 ? "" : "s"}, e.g. "funny memoirs"`;
  $("q-clear").hidden = !query;
  $("status").textContent = searching ? `${books.length} match${books.length === 1 ? "" : "es"}` : "";

  $("genres").hidden = data.genres.length === 0;
  $("genres").replaceChildren(...[null, ...data.genres].map((g) => {
    const c = el("button", "chip", g || "All");
    c.type = "button"; c.setAttribute("aria-pressed", String(g === genre));
    c.onclick = () => { genre = g; render(); };
    return c;
  }));

  // Newest first, with a bookend at each year (not while ranking search results).
  const items = []; let year = null;
  books.forEach((b, i) => {
    const y = b.finished_on.slice(0, 4);
    if (!searching && y !== year) {
      year = y;
      const be = el("div", "bookend"); be.setAttribute("aria-hidden", "true"); be.append(el("span", "", y));
      items.push(be);
    }
    items.push(spine({ title: b.title, author: b.author, meta: finished(b.finished_on), genre: b.genres[0], color: b.spine_color }, i, () => open(b)));
  });
  $("row").replaceChildren(...items);
  $("row").scrollLeft = 0;
  $("empty").hidden = books.length > 0 || n === 0;
  $("hint").hidden = books.length === 0;

  const recs = data.suggestions;
  // Each shelf carries its own count, so a number never sits above the wrong row.
  $("rec-count").textContent = "Be the first to recommend one";
  $("rec-count").hidden = recs.length > 0;
  $("rec-label").textContent = recs.length === 1 ? "1 recommended by a friend" : `${recs.length} recommended by friends`;
  $("rec-shelf").hidden = recs.length === 0;
  $("rec-row").replaceChildren(...recs.map((s, i) => {
    // Same card and colours as the books I read, from the catalog when the book was found.
    const meta = s.suggested_by ? `Recommended by ${s.suggested_by}` : "Recommended by a friend";
    return spine({ title: s.title, author: s.author, meta, genre: (s.genres || [])[0], color: s.spine_color }, i,
      () => open({ ...s, author: s.author || "", genres: s.genres || [] }, meta));
  }));

  // The recommender agent's picks: the hover card shows why each was chosen.
  const picks = data.picks || [];
  $("pick-shelf").hidden = picks.length === 0;
  $("pick-label").textContent = `${picks.length} picked for me by Claude, from my reading history`;
  $("pick-row").replaceChildren(...picks.map((p, i) => spine({
    title: p.title, author: p.author,
    meta: p.reason,
  }, i)));
  showTrace(data.pick_run, data.pick_feedback);
}

// "How Claude picked these": every tool call the agent made, and what the run cost.
const STEP_LABELS = {
  reading_stats: "Looked at my reading stats",
  reading_history: "Read my history",
  search_my_books: "Checked whether I've read",
  visitor_recommendations: "Read friends' suggestions",
  friends_suggestions: "Checked friends' suggestions, to avoid repeating them",
  search_catalog: "Searched the catalog for",
};
function showTrace(run, feedback) {
  $("pick-trace").hidden = !run;
  if (!run) return;
  const when = new Date(run.run_at).toLocaleDateString(undefined, { month: "short", day: "numeric" });
  const stats = [
    // "claude-haiku-5-5" -> "Claude Haiku 5.5"
    run.model.replace(/-(\d+)-(\d+)$/, " $1.$2").split("-").map((w) => w[0].toUpperCase() + w.slice(1)).join(" "),
    `${run.tool_calls} tool calls`,
    `${(run.input_tokens + run.output_tokens).toLocaleString()} tokens`
      + (run.cache_read_tokens ? ` (${Math.round(100 * run.cache_read_tokens / run.input_tokens)}% of reading from cache)` : ""),
    `${Math.round(run.seconds)} s`,
    when,
  ];
  if (run.cost_usd != null) stats.splice(3, 0, `$${run.cost_usd.toFixed(3)}`);
  if (feedback && feedback.liked_rate != null) {
    const rated = feedback.up + feedback.down;
    stats.push(`I liked ${Math.round(feedback.liked_rate * 100)}% of picks (${feedback.up} of ${rated})`);
  }
  $("trace-stats").replaceChildren(...stats.map((t) => el("li", null, t)));
  $("trace-steps").replaceChildren(...run.steps.map((s) => {
    const li = el("li");
    const asked = ["search_my_books", "search_catalog"].includes(s.tool) ? ` “${s.asked}”`
      : s.asked && !["overall stats", "all books", "friends' suggestions"].includes(s.asked) ? ` (${s.asked})` : "";
    li.append(el("span", "what", (STEP_LABELS[s.tool] || s.tool) + asked), el("span", "found", ` → ${s.found}`));
    return li;
  }));
  const dropped = run.dropped_already_read || [];
  const friends = run.dropped_friend_picks, unsafe = run.dropped_unsafe, unknown = run.dropped_not_in_catalog;
  $("trace-dropped").hidden = !(dropped.length || friends || unsafe || unknown);
  $("trace-dropped").textContent = [
    dropped.length && `Removed by the code check because I'd already read them: ${dropped.join(", ")}.`,
    friends && `Removed because a friend already recommended them: ${friends}.`,
    unsafe && `Removed by the safety check (links, private notes or oversized text): ${unsafe}.`,
    unknown && `Removed because no catalog search returned them: ${unknown}.`,
  ].filter(Boolean).join(" ");
}

function open(b, meta) {
  const img = $("d-cover");
  img.hidden = true; img.removeAttribute("src");
  if (b.cover_url && b.cover_url.startsWith("https://")) {
    img.onload = () => { img.hidden = false; }; img.onerror = () => { img.hidden = true; };
    img.src = b.cover_url;
  }
  $("d-title").textContent = b.title;
  $("d-author").textContent = b.author;
  $("d-meta").textContent = meta || finished(b.finished_on);
  $("d-tags").replaceChildren(...b.genres.map((g) => el("span", "", g)));
  $("d-desc").textContent = b.description || (meta ? "No description found for this one yet." : "");
  $("dlg").showModal();
}
for (const d of document.querySelectorAll("dialog")) {
  d.addEventListener("click", (e) => { if (e.target === d || e.target.closest("[data-close]")) d.close(); });
}

// ---- Drag to scroll with a mouse; touch and trackpads scroll natively.
for (const row of [$("row"), $("rec-row"), $("pick-row")]) {
  let startX = 0, startLeft = 0, moved = false;
  row.addEventListener("pointerdown", (e) => {
    if (e.pointerType !== "mouse" || e.button !== 0) return;
    startX = e.clientX; startLeft = row.scrollLeft; moved = false;
    const move = (ev) => {
      const dx = ev.clientX - startX;
      if (!moved && Math.abs(dx) > 5) { moved = true; row.classList.add("dragging"); hideTip(); }
      if (moved) row.scrollLeft = startLeft - dx;
    };
    const up = () => {
      removeEventListener("pointermove", move); removeEventListener("pointerup", up);
      setTimeout(() => row.classList.remove("dragging"), 0);
    };
    addEventListener("pointermove", move); addEventListener("pointerup", up);
  });
  row.addEventListener("click", (e) => { if (row.classList.contains("dragging")) e.stopPropagation(); }, true);
  row.addEventListener("scroll", hideTip, { passive: true });
}

// ---- Search box
let debounce;
$("q").addEventListener("input", () => {
  clearTimeout(debounce);
  debounce = setTimeout(() => { query = $("q").value; render(); }, 120);
});
$("q-clear").onclick = () => { $("q").value = ""; query = ""; render(); $("q").focus(); };

// ---- Typed greeting
function typeTitle(title) {
  const full = "Welcome to " + (title.startsWith("My ") ? "my " + title.slice(3) : title);
  const target = $("typed");
  if (reduceMotion) { target.textContent = full; return; }
  let i = 0;
  const step = () => { target.textContent = full.slice(0, ++i); if (i < full.length) setTimeout(step, 45 + Math.random() * 60); };
  setTimeout(step, 300);
}

// ---- Recommendations
$("open-suggest").onclick = () => { $("s-msg").textContent = ""; $("suggest-dlg").showModal(); $("s-title").focus(); };
$("suggest").addEventListener("submit", async (e) => {
  e.preventDefault();
  const body = { title: $("s-title").value.trim() };
  for (const [k, id] of [["author", "s-author"], ["suggested_by", "s-name"], ["message", "s-message"], ["website", "s-website"]]) {
    const v = $(id).value.trim(); if (v) body[k] = v;
  }
  $("s-send").disabled = true;
  try {
    const res = await fetch("/api/suggestions", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    });
    if (res.ok) { $("suggest").reset(); $("s-msg").textContent = "Thank you! It'll appear on the shelf once I've seen it. 📖"; }
    else if (res.status === 429) { $("s-msg").textContent = "You've sent a lot already. Please try again later."; }
    else if (res.status >= 500) { $("s-msg").textContent = "The library is taking a short break. Please try again in a minute."; }
    else { $("s-msg").textContent = "Something went wrong. Please check the title."; }
  } catch (_) { $("s-msg").textContent = "Couldn't send. Check your connection."; }
  finally { $("s-send").disabled = false; }
});

fetch("/api/shelf").then((r) => { if (!r.ok) throw new Error(r.status); return r.json(); })
  .then((d) => { data = d; typeTitle(d.title); render(); })
  .catch(() => { $("typed").textContent = "Back in a minute. Please reload the page."; });
