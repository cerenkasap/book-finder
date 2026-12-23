const $ = (id) => document.getElementById(id);
const KEY = "bookfinder_api_key";
let books = [];
let year = "all";
let rating = 0;

// ---------- helpers ----------
const authHeaders = () => {
  const k = localStorage.getItem(KEY);
  return k ? { "X-API-Key": k } : {};
};
async function api(path, opts = {}) {
  const res = await fetch(path, { ...opts, headers: { ...authHeaders(), ...(opts.headers || {}) } });
  if (res.status === 401) {
    showLock(localStorage.getItem(KEY) ? "That password didn't work. Try again." : "");
    throw new Error("locked");
  }
  return res;
}
function toast(msg) {
  const t = $("toast");
  t.textContent = msg; t.hidden = false;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => (t.hidden = true), 3500);
}
const stars = (n) => (n ? "★".repeat(n) + "☆".repeat(5 - n) : "");
const fmtDate = (iso) => new Date(iso + "T00:00:00").toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
function ago(iso) {
  const s = (Date.now() - new Date(iso)) / 1000;
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  if (s < 86400) return `${Math.round(s / 3600)} h ago`;
  return `${Math.round(s / 86400)} d ago`;
}
// Stable color per title for books without a cover image.
function hue(text) { let h = 0; for (const c of text) h = (h * 31 + c.charCodeAt(0)) % 360; return h; }
function placeholder(book) {
  const d = document.createElement("div");
  d.className = "cover placeholder";
  const h = hue(book.title);
  d.style.background = `linear-gradient(160deg, hsl(${h} 45% 42%), hsl(${(h + 40) % 360} 45% 28%))`;
  d.textContent = book.title;
  return d;
}
function coverEl(book) {
  if (book.cover_url && book.cover_url.startsWith("https://")) {
    const img = document.createElement("img");
    img.className = "cover"; img.loading = "lazy"; img.alt = ""; img.src = book.cover_url;
    img.onerror = () => img.replaceWith(placeholder(book));
    return img;
  }
  return placeholder(book);
}

// ---------- lock ----------
function showLock(msg = "") {
  $("app").hidden = true; $("add-btn").hidden = true; $("lock").hidden = false;
  $("lock-error").textContent = msg; $("lock-key").focus();
}
$("lock-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  localStorage.setItem(KEY, $("lock-key").value.trim());
  $("lock-key").value = "";
  try { await start(); } catch (_) { /* showLock already ran */ }
});
$("lock-btn").addEventListener("click", () => { localStorage.removeItem(KEY); showLock(); });

// ---------- load + render ----------
async function start() {
  const res = await api("/finished?limit=1000");
  books = await res.json();
  $("lock").hidden = true; $("app").hidden = false; $("add-btn").hidden = false;
  render();
  loadStatus().catch(() => {});
  loadPicks().catch(() => {});
}

function render() {
  const thisYear = String(new Date().getFullYear());
  const rated = books.filter((b) => b.rating);
  const avg = rated.length ? (rated.reduce((s, b) => s + b.rating, 0) / rated.length).toFixed(1) + " ★" : "–";
  const authors = {};
  for (const b of books) authors[b.author] = (authors[b.author] || 0) + 1;
  const top = Object.entries(authors).sort((a, b) => b[1] - a[1])[0];
  const statData = [
    [books.filter((b) => b.finished_on.startsWith(thisYear)).length, `books in ${thisYear}`],
    [books.length, "books in total"],
    [avg, "average rating"],
    [top && top[1] > 1 ? top[0] : "–", "most read author"],
  ];
  $("stats").replaceChildren(...statData.map(([n, l]) => {
    const d = document.createElement("div"); d.className = "stat";
    const num = document.createElement("div"); num.className = "num"; num.textContent = n;
    if (String(n).length > 12) num.style.fontSize = "1.1rem";
    const lbl = document.createElement("div"); lbl.className = "lbl"; lbl.textContent = l;
    d.append(num, lbl); return d;
  }));

  const years = [...new Set(books.map((b) => b.finished_on.slice(0, 4)))].sort().reverse();
  $("years").replaceChildren(...["all", ...years].map((y) => {
    const c = document.createElement("button");
    c.className = "chip"; c.type = "button"; c.textContent = y === "all" ? "All" : y;
    c.setAttribute("aria-pressed", String(y === year));
    c.onclick = () => { year = y; render(); };
    return c;
  }));

  const q = $("search").value.trim().toLowerCase();
  const shown = books.filter((b) =>
    (year === "all" || b.finished_on.startsWith(year)) &&
    (!q || b.title.toLowerCase().includes(q) || b.author.toLowerCase().includes(q)));
  $("grid").replaceChildren(...shown.map((b) => {
    const card = document.createElement("button");
    card.className = "card"; card.type = "button";
    card.setAttribute("aria-label", `${b.title} by ${b.author}`);
    const t = document.createElement("div"); t.className = "t"; t.textContent = b.title;
    const a = document.createElement("div"); a.className = "a"; a.textContent = b.author;
    const s = document.createElement("div"); s.className = "stars"; s.textContent = stars(b.rating);
    card.append(coverEl(b), t, a, s);
    card.onclick = () => openDetail(b);
    return card;
  }));
  const empty = $("empty");
  empty.hidden = shown.length > 0;
  empty.textContent = books.length
    ? "No books match that search."
    : "No books yet. Click “Sync” to pull your Hardcover history, or “Log a book”.";
}
$("search").addEventListener("input", render);

// ---------- detail ----------
function openDetail(b) {
  $("d-cover").replaceChildren(coverEl(b));
  $("d-title").textContent = b.title;
  $("d-author").textContent = b.author;
  $("d-stars").textContent = stars(b.rating);
  $("d-meta").textContent = `Finished ${fmtDate(b.finished_on)} · from ${b.source === "hardcover" ? "Hardcover" : "this app"}`;
  $("d-notes").hidden = !b.notes; $("d-notes").textContent = b.notes || "";
  $("d-desc").textContent = b.description || "";
  $("detail-dlg").showModal();
}
$("d-close").onclick = () => $("detail-dlg").close();

// ---------- add a book ----------
function drawRating() {
  $("f-rating").replaceChildren(...[1, 2, 3, 4, 5].map((n) => {
    const s = document.createElement("button");
    s.type = "button"; s.textContent = "★"; s.className = n <= rating ? "on" : "";
    s.setAttribute("role", "radio"); s.setAttribute("aria-checked", String(n === rating));
    s.setAttribute("aria-label", `${n} star${n > 1 ? "s" : ""}`);
    s.onclick = () => { rating = rating === n ? 0 : n; drawRating(); };
    return s;
  }));
}
$("add-btn").onclick = () => {
  $("add-form").reset(); rating = 0; drawRating();
  $("f-date").valueAsDate = new Date();
  $("add-dlg").showModal(); $("f-title").focus();
};
$("add-cancel").onclick = () => $("add-dlg").close();
$("add-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const data = { title: $("f-title").value.trim(), author: $("f-author").value.trim(), source: "form" };
  if ($("f-date").value) data.finished_on = $("f-date").value;
  if ($("f-notes").value.trim()) data.notes = $("f-notes").value.trim();
  if (rating) data.rating = rating;
  $("add-save").disabled = true;
  try {
    const res = await api("/finished", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data),
    });
    if (!res.ok) { toast("Couldn't save that. Check the title and author."); return; }
    const body = await res.json();
    $("add-dlg").close();
    toast(body.created ? `Saved “${body.book.title}” 🎉` : `“${body.book.title}” was already in your log.`);
    await start();
  } catch (_) { /* locked */ } finally { $("add-save").disabled = false; }
});

// ---------- sync ----------
async function loadStatus() {
  const res = await api("/sync/status");
  const s = await res.json();
  const el = $("sync-text");
  const dot = document.createElement("span"); dot.className = "dot";
  let text;
  $("sync-btn").hidden = !s.enabled;
  $("full-sync").hidden = !s.enabled;
  if (!s.enabled) { dot.classList.add("off"); text = "Hardcover not connected"; }
  else if (s.last_error) { dot.classList.add("warn"); text = `Last sync failed ${ago(s.last_run_at)}`; }
  else if (s.last_run_at) { text = `Synced ${ago(s.last_run_at)}`; }
  else { dot.classList.add("off"); text = "Not synced yet"; }
  if (s.enabled && s.auto_minutes) text += ` · auto every ${s.auto_minutes} min`;
  el.replaceChildren(dot, text);
  el.title = s.last_error || "";
}
async function doSync(full) {
  const btn = $("sync-btn");
  btn.disabled = true; btn.textContent = full ? "Re-syncing…" : "Syncing…";
  try {
    const res = await api(`/sync/hardcover${full ? "?full=true" : ""}`, { method: "POST" });
    const body = await res.json();
    if (res.ok) {
      toast(body.created || body.updated
        ? `Hardcover: ${body.created} new, ${body.updated} updated`
        : "Already up to date ✓");
      await start();
    } else {
      toast(`Sync failed: ${body.detail}`);
      loadStatus().catch(() => {});
    }
  } catch (_) { /* locked */ } finally { btn.disabled = false; btn.textContent = "↻ Sync"; }
}
$("open-shelf").onclick = () => window.open("/shelf", "_blank", "noopener");
async function loadSuggestions() {
  const res = await api("/suggestions");
  const items = await res.json();
  const list = $("sugg-list");
  if (!items.length) { list.textContent = "No new suggestions."; return; }
  list.replaceChildren(...items.map((s) => {
    const row = document.createElement("div"); row.className = "sugg";
    const info = document.createElement("div");
    const t = document.createElement("div"); t.textContent = s.title + (s.author ? ` by ${s.author}` : "");
    const w = document.createElement("div"); w.className = "who";
    w.textContent = [s.suggested_by && `from ${s.suggested_by}`, s.message && `“${s.message}”`].filter(Boolean).join(" · ");
    info.append(t, w);
    const act = (label, action, cls) => {
      const b = document.createElement("button"); b.type = "button"; b.className = cls; b.textContent = label;
      b.onclick = async () => { await api(`/suggestions/${s.id}/${action}`, { method: "POST" }); loadSuggestions(); };
      return b;
    };
    row.append(info, act("Approve", "approve", "btn-primary"), act("Dismiss", "dismiss", "btn-ghost"));
    return row;
  }));
}
$("open-suggestions").onclick = async () => {
  $("sugg-list").textContent = "Loading…"; $("sugg-dlg").showModal();
  try { await loadSuggestions(); } catch (_) { $("sugg-dlg").close(); }
};
$("sugg-close").onclick = () => $("sugg-dlg").close();
$("sync-btn").onclick = () => doSync(false);
$("full-sync").onclick = () => { $("menu").hidden = true; doSync(true); };
$("recommend-now").onclick = async () => {
  $("menu").hidden = true;
  try {
    const res = await api("/recommend", { method: "POST" });
    const job = await res.json();
    if (!res.ok) { toast(`Couldn't get picks: ${job.detail}`); return; }
    toast("Claude is reading your shelf… this takes a minute or two");
    followJob(job.id);
  } catch (_) { /* locked */ }
};
// The run happens in the background: ask how it's going until it ends.
async function followJob(id) {
  clearTimeout(followJob.timer);
  try {
    const res = await api(`/recommend/jobs/${id}`);
    const job = await res.json();
    if (res.ok && job.status === "done") {
      toast(job.picks.length ? `New picks: ${job.picks.join(", ")}` : "Claude found no new picks this time");
      loadPicks().catch(() => {});
      return;
    }
    if (res.ok && job.status === "failed") {
      toast(`Couldn't get picks: ${job.error}`);
      loadPicks().catch(() => {});
      return;
    }
  } catch (e) { if (e.message === "locked") return; /* offline or restarting: keep asking */ }
  followJob.timer = setTimeout(() => followJob(id), 4000);
}

// ---------- Claude's picks, with my 👍/👎 ----------
function rateText(f) {
  if (f.liked_rate == null) return "Rate them to track how good the picks are";
  return `👍 ${f.up} · 👎 ${f.down} · ${Math.round(f.liked_rate * 100)}% liked so far`;
}
async function loadPicks() {
  const res = await api("/picks");
  if (!res.ok) return;
  const data = await res.json();
  $("picks").hidden = data.picks.length === 0 && !data.last_error;
  $("picks-error").hidden = !data.last_error;
  $("picks-error").textContent = data.last_error ? `The last run failed: ${data.last_error}` : "";
  $("picks-rate").textContent = rateText(data.feedback);
  $("picks-list").replaceChildren(...data.picks.map((p) => {
    const row = document.createElement("div"); row.className = "pick";
    const info = document.createElement("div");
    const t = document.createElement("div"); t.textContent = `${p.title} by ${p.author}`;
    const why = document.createElement("div"); why.className = "why"; why.textContent = p.reason;
    info.append(t, why);
    const btn = (vote, emoji, label) => {
      const b = document.createElement("button");
      b.type = "button"; b.className = "vote"; b.textContent = emoji;
      b.setAttribute("aria-label", `${label}: ${p.title}`);
      b.setAttribute("aria-pressed", String(p.vote === vote));
      b.onclick = async () => {
        const next = p.vote === vote ? null : vote; // tap again to take it back
        const r = await api("/picks/feedback", {
          method: "PUT", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ title: p.title, vote: next }),
        });
        if (r.ok) loadPicks(); else toast("Couldn't save that vote");
      };
      return b;
    };
    row.append(info, btn("up", "👍", "Good pick"), btn("down", "👎", "Not for me"));
    return row;
  }));
}

$("menu-btn").onclick = (e) => {
  e.stopPropagation();
  const m = $("menu"); m.hidden = !m.hidden;
  $("menu-btn").setAttribute("aria-expanded", String(!m.hidden));
};
document.addEventListener("click", () => { $("menu").hidden = true; $("menu-btn").setAttribute("aria-expanded", "false"); });

start().catch(() => {});
