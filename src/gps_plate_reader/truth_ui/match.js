"use strict";
// Visual matching (visual_match.py) in the Details view: matches and templates of the open
// photo in the overlay, a side-by-side comparison with the matched points, confirm/reject,
// and drawing a new template. Uses $, api, esc, el, px, toImage, toView, inImage, state, status,
// reviewer, setViewBox, loadList and showOnMap/mapStale from app.js and map.js.

const mstate = {drawing: false, start: null, box: null, polling: null, hover: null};

const STATUS_TEXT = {
  accepted: (m) => `accepted automatically (${m.inliers} ≥ ${state.detail.match_accept} points)`,
  candidate: (m) => `candidate: ${m.inliers} points, below ${state.detail.match_accept}: please confirm or reject`,
  confirmed: (m) => `confirmed by ${esc(m.reviewer)}`,
  rejected: (m) => `rejected by ${esc(m.reviewer)}`,
};

// ---------------------------------------------------------------- overlay (called by drawOverlay)

function drawMatches(g, font) {
  const d = state.detail;
  if (!d) return;
  const lw = {"vector-effect": "non-scaling-stroke"};
  for (const m of d.visual_matches ?? []) {
    if (!m.quad) continue;
    const grp = el("g", {class: `ov-match ov-match-${m.status}${mstate.hover === m.reference_point_id ? " ov-match-hl" : ""}`}, g);
    el("polygon", {points: m.quad.map((p) => p.join(",")).join(" "), ...lw, "stroke-width": 2.5}, grp);
    const top = m.quad.reduce((a, b) => (b[1] < a[1] ? b : a));
    const t = el("text", {x: top[0], y: top[1] - font / 4, "font-size": font * 0.7, class: "ov-label ov-match-label", "stroke-width": font / 10}, grp);
    t.textContent = `≈ ${m.plate?.name ?? "?"} (${m.inliers})`;
  }
  for (const tp of d.templates ?? []) {
    const [x0, y0, x1, y1] = tp.box;
    el("rect", {x: x0, y: y0, width: x1 - x0, height: y1 - y0, class: "ov-template", ...lw, "stroke-width": 2}, g);
    const t = el("text", {x: x0 + font / 5, y: y0 + font * 0.8, "font-size": font * 0.6, class: "ov-label ov-template-label", "stroke-width": font / 12}, g);
    t.textContent = `template: ${tp.name || tp.plate}`;
  }
  if (mstate.box) {
    const [x0, y0, x1, y1] = normBox(mstate.box);
    el("rect", {x: x0, y: y0, width: x1 - x0, height: y1 - y0, class: "ov-template ov-template-new", ...lw, "stroke-width": 2.5}, g);
  }
}

const normBox = ([x0, y0, x1, y1]) => [Math.min(x0, x1), Math.min(y0, y1), Math.max(x0, x1), Math.max(y0, y1)];

// ---------------------------------------------------------------- drawing a template (hooked into the viewer)

function templatePointer(e, phase) {
  if (!mstate.drawing) return false;
  if (phase === "down") {
    const p = inImage(toImage(e));
    mstate.start = p;
    mstate.box = [...p, ...p];
    $("#svg").setPointerCapture(e.pointerId);
  } else if (phase === "move" && mstate.start) {
    mstate.box = [...mstate.start, ...inImage(toImage(e))];
    drawOverlay();
  } else if (phase === "up" && mstate.start) {
    mstate.start = null;
    const [x0, y0, x1, y1] = normBox(mstate.box);
    if (x1 - x0 < 40 || y1 - y0 < 40) { mstate.box = null; status("drag a larger rectangle (at least 40 × 40 pixels)", true); }
    else endDrawing(false);
    drawOverlay();
    renderMatches();
  }
  return true;
}

function startDrawing() {
  if (!reviewer()) { $("#reviewer").focus(); return status("enter your name as reviewer first", true); }
  mstate.drawing = true;
  mstate.box = null;
  $("#viewer").classList.add("drawing");
  $("#mode-help").textContent = "drag a rectangle around the plate (or what is left of it) · wheel: zoom · Esc: cancel";
  $("#viewer").focus();
}

function endDrawing(cancel) {
  mstate.drawing = false;
  mstate.start = null;
  if (cancel) mstate.box = null;
  $("#viewer").classList.remove("drawing");
  $("#mode-help").textContent = "wheel: zoom · drag: pan · double-click: fit";
  drawOverlay();
  renderMatches();
}

$("#template-draw").addEventListener("click", startDrawing);
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && (mstate.drawing || mstate.box)) endDrawing(true);
});

// ---------------------------------------------------------------- the panel below the readings

function compareSvg(m) {
  // template cut-out left, the matched area of this photo right, lines between matched points
  const W = 640, H = 240, PW = 300, gap = W - 2 * PW;
  const tp = m.template;
  if (!tp || !m.quad || !state.size) return "";
  const qx = m.quad.map((p) => p[0]), qy = m.quad.map((p) => p[1]);
  const pad = 0.15 * Math.max(Math.max(...qx) - Math.min(...qx), Math.max(...qy) - Math.min(...qy));
  const right = [Math.max(0, Math.min(...qx) - pad), Math.max(0, Math.min(...qy) - pad),
                 Math.min(state.size.w, Math.max(...qx) + pad), Math.min(state.size.h, Math.max(...qy) + pad)];
  const panel = (box, x0) => {
    const [bx0, by0, bx1, by1] = box, s = Math.min(PW / (bx1 - bx0), H / (by1 - by0));
    const ox = x0 + (PW - (bx1 - bx0) * s) / 2 - bx0 * s, oy = (H - (by1 - by0) * s) / 2 - by0 * s;
    return {s, ox, oy, map: ([x, y]) => [ox + x * s, oy + y * s]};
  };
  const L = panel(tp.box, 0), R = panel(right, PW + gap);
  const tw = tp.image_width ?? tp.box[2], th = tp.image_height ?? tp.box[3];
  const id = `c${m.image_id}-${m.reference_point_id}`;
  const lines = m.pairs.map(([tx, ty, x, y]) => {
    const [a, b] = L.map([tx, ty]), [c, d] = R.map([x, y]);
    return `<line x1="${a}" y1="${b}" x2="${c}" y2="${d}"/><circle cx="${a}" cy="${b}" r="2.5"/><circle cx="${c}" cy="${d}" r="2.5"/>`;
  }).join("");
  const quad = m.quad.map((p) => R.map(p).join(",")).join(" ");
  return `<svg class="compare" viewBox="0 0 ${W} ${H}" role="img" aria-label="template and matched area with ${m.pairs.length} matched points">
    <defs><clipPath id="${id}l"><rect x="0" y="0" width="${PW}" height="${H}"/></clipPath>
          <clipPath id="${id}r"><rect x="${PW + gap}" y="0" width="${PW}" height="${H}"/></clipPath></defs>
    <rect class="bg" x="0" y="0" width="${W}" height="${H}"/>
    <image href="/api/images/${tp.image_id}/file" x="${L.ox}" y="${L.oy}" width="${tw * L.s}" height="${th * L.s}" clip-path="url(#${id}l)" preserveAspectRatio="none"/>
    <image href="/api/images/${state.detail.image.image_id}/file" x="${R.ox}" y="${R.oy}" width="${state.size.w * R.s}" height="${state.size.h * R.s}" clip-path="url(#${id}r)" preserveAspectRatio="none"/>
    <polygon class="quad" points="${quad}"/>
    <g class="pairs">${lines}</g>
    <text x="6" y="${H - 6}">template (image ${tp.image_id})</text><text x="${PW + gap + 6}" y="${H - 6}">this photo</text>
  </svg>`;
}

function renderMatches() {
  const box = $("#vmatches");
  const d = state.detail;
  if (!d) { box.innerHTML = ""; return; }
  const ms = d.visual_matches ?? [];
  const me = reviewer();
  const cards = ms.map((m) => {
    const buttons = m.verdict
      ? `<button type="button" data-verdict="" title="back to the decision by the score">undo</button>`
      : `<button type="button" data-verdict="confirmed">confirm</button><button type="button" data-verdict="rejected" class="danger">reject</button>`;
    return `<div class="vmatch vm-${m.status}" data-rp="${m.reference_point_id}">
      <div class="plate-head"><b>≈ ${esc(m.plate?.name ?? "?")}</b>
        <span class="vm-status">${STATUS_TEXT[m.status](m)}</span>
        <span class="muted" title="matches that passed the ratio test / of them consistent with one perspective mapping">${m.matches ?? "–"} matches → ${m.inliers} points</span>
        <span class="buttons-inline">${buttons}<button type="button" class="rp-map" data-map-rp="${m.reference_point_id}">map</button></span></div>
      ${compareSvg(m)}
    </div>`;
  }).join("");
  const tpls = (d.templates ?? []).map((t) => `
    <div class="vtemplate" data-template="${t.template_id}">template <b>${esc(t.name || `#${t.template_id}`)}</b> for ${esc(t.plate)}
      <span class="muted">(${esc(t.created_by || "")} ${esc((t.created_at || "").slice(0, 10))})</span>
      <button type="button" data-run="${t.reference_point_id}" title="search all photos for this plate again (all its templates, a few minutes)">search photos again</button>
      <button type="button" data-delete-template="${t.template_id}" class="danger">delete template</button></div>`).join("");
  const form = mstate.box && !mstate.drawing ? `
    <form id="template-form" class="vtemplate" autocomplete="off">
      <b>New template</b> <span class="muted">${normBox(mstate.box).map((v) => Math.round(v)).join(", ")}</span>
      <div class="plate-row"><label>Physical plate <input name="plate" list="rp-list" required placeholder="name" value="${esc(plateGuess())}"></label>
        <button type="button" id="template-new-plate" title="the plate is not in the list: create it">new…</button></div>
      <label>Name <input name="name" placeholder="e.g. socket with stains"></label>
      <div class="buttons"><button type="submit">save and search all photos</button><button type="button" id="template-cancel">cancel</button></div>
      <small class="muted">Searching takes a few minutes; the page stays usable. A template should show the plate and the
        surface right around it (stains, joints): that makes it unique.</small>
    </form>` : "";
  // progress on every photo; the result of a finished search only on the photo it was started
  // from (the status bar reports it too), not as a "Visual matches" section on every photo
  const job = mstate.job;
  const showJob = job && (job.running || ((job.result || job.error) && mstate.jobImage === state.current));
  const jobLine = showJob ? `<div class="vjob ${job.error ? "invalid" : "muted"}">${
    job.running ? `searching the photos for ${esc(job.plate)}: ${job.done} of ${job.total || "…"}`
    : job.error ? `matching failed: ${esc(job.error)}`
    : `${esc(job.plate)}: ${job.result.accepted} photos accepted, ${job.result.candidates} candidates for review (of ${job.result.photos})`}</div>` : "";
  box.innerHTML = (ms.length || tpls || form || jobLine)
    ? `<h3>Visual matches</h3>${jobLine}${form}${cards}${tpls}` : "";
  if (form) $("#template-form [name=plate]").focus();
}

$("#vmatches").addEventListener("mouseover", (e) => {
  const rp = Number(e.target.closest(".vmatch")?.dataset.rp) || null;
  if (rp !== mstate.hover) { mstate.hover = rp; drawOverlay(); }
});
$("#vmatches").addEventListener("click", async (e) => {
  const t = e.target;
  if (t.closest("button[data-map-rp]")) return showOnMap(Number(t.closest("button").dataset.mapRp));
  if (t.closest("#template-cancel")) return endDrawing(true);
  if (t.closest("#template-new-plate")) {
    const typed = $("#template-form [name=plate]").value.trim();
    return createPlate({name: state.rps.has(state.group) ? "" : typed}, (rp) => {
      $("#template-form [name=plate]").value = rp.name;
    });
  }
  const v = t.closest("button[data-verdict]");
  if (v) return verdict(Number(v.closest(".vmatch").dataset.rp), v.dataset.verdict || null);
  const run = t.closest("button[data-run]");
  if (run) return startJob(() => api("/api/match-run", {method: "POST", body: JSON.stringify({reference_point_id: Number(run.dataset.run)})}));
  const del = t.closest("button[data-delete-template]");
  if (del) {
    if (!reviewer()) return status("enter your name as reviewer first", true);
    if (!confirm("Delete this template? Its unreviewed matches go too (search again to find them with the other templates).")) return;
    try {
      await api(`/api/match-templates/${del.dataset.deleteTemplate}?reviewer=${encodeURIComponent(reviewer())}`, {method: "DELETE"});
      await refreshMatches(true);
    } catch (err) { status(err.message, true); }
    return;
  }
  const svg = t.closest("svg.compare");
  if (svg) zoomTo(Number(svg.closest(".vmatch").dataset.rp));
});
$("#vmatches").addEventListener("submit", (e) => {
  e.preventDefault();
  const f = e.target;
  const name = f.plate.value.trim();
  const rp = [...state.rps.values()].find((r) => r.name === name);
  if (!rp) return status(`no physical plate named "${name}"`, true);
  const box = normBox(mstate.box).map(Math.round);
  startJob(async () => {
    const r = await api("/api/match-templates", {method: "POST", body: JSON.stringify({
      reviewer: reviewer(), image_id: state.detail.image.image_id, reference_point_id: rp.reference_point_id,
      box, name: f.name.value.trim()})});
    mstate.box = null;
    return r.job;
  });
});

// the photo zoomed to the matched area
function zoomTo(rp) {
  const m = state.detail.visual_matches.find((x) => x.reference_point_id === rp);
  if (!m?.quad) return;
  const q = m.quad.map((p) => toView(p[0], p[1]));
  const xs = q.map((p) => p[0]), ys = q.map((p) => p[1]);
  const w = Math.max(...xs) - Math.min(...xs), h = Math.max(...ys) - Math.min(...ys);
  state.vb = {x: Math.min(...xs) - w * 0.4, y: Math.min(...ys) - h * 0.4, w: w * 1.8, h: h * 1.8};
  setViewBox();
}

async function verdict(rp, v) {
  if (!reviewer()) { $("#reviewer").focus(); return status("enter your name as reviewer first", true); }
  try {
    await api("/api/visual-matches", {method: "POST", body: JSON.stringify({
      image_id: state.detail.image.image_id, reference_point_id: rp, verdict: v, reviewer: reviewer()})});
    await refreshMatches(true);
    status(v ? `match ${v}` : "match back to the decision by the score");
  } catch (err) {
    status(err.message, true);
  }
}

// the visual matches of the open photo again (not the whole page: the ground-truth form may have changes)
async function refreshMatches(list) {
  if (!state.current) return;
  const d = await api(`/api/images/${state.current}`);
  state.detail.visual_matches = d.visual_matches;
  state.detail.templates = d.templates;
  renderMatches();
  drawOverlay();
  if (list) { await loadList(true); mapStale(); }
}

async function startJob(request) {
  try {
    mstate.jobImage = state.current;
    mstate.job = await request();
    renderMatches();
    drawOverlay();
    pollJob();
  } catch (err) {
    status(err.message, true);
  }
}

function pollJob() {
  clearTimeout(mstate.polling);
  mstate.polling = setTimeout(async () => {
    try {
      mstate.job = await api("/api/match-run");
      if (mstate.job.running) {
        status(`searching the photos for ${mstate.job.plate}: ${mstate.job.done} of ${mstate.job.total || "…"}`);
        renderMatches();
        return pollJob();
      }
      status(mstate.job.error ? `matching failed: ${mstate.job.error}` : `matching done: ${mstate.job.result.accepted} accepted, ${mstate.job.result.candidates} candidates`, !!mstate.job.error);
      await refreshMatches(true);
    } catch (err) {
      status(err.message, true);
    }
  }, 1000);
}

// a run started before the page was (re)loaded
api("/api/match-run").then((j) => { if (j.running) { mstate.job = j; pollJob(); } }).catch(() => {});

// the physical plate a template drawn on this photo most likely shows: the tree group it was
// opened from, else the ground truth (its plate, or a plate named like its place)
function plateGuess() {
  if (state.rps.has(state.group)) return state.rps.get(state.group).name;
  const rows = state.detail?.truth ?? [];
  const byId = rows.map((t) => state.rps.get(t.reference_point_id)).find(Boolean);
  if (byId) return byId.name;
  const names = new Set([...state.rps.values()].map((r) => r.name));
  return rows.map((t) => t.place).find((p) => p && names.has(p)) ?? "";
}

// ---------------------------------------------------------------- in the physical-plate dialog (called by editPlate)

function templateThumb(t) {
  const [x0, y0, x1, y1] = t.box, W = 120, H = 90;
  const s = Math.min(W / (x1 - x0), H / (y1 - y0));
  const ox = (W - (x1 - x0) * s) / 2 - x0 * s, oy = (H - (y1 - y0) * s) / 2 - y0 * s;
  return `<svg viewBox="0 0 ${W} ${H}"><clipPath id="tt${t.template_id}"><rect width="${W}" height="${H}"/></clipPath>
    <image href="/api/images/${t.image_id}/file" x="${ox}" y="${oy}" width="${(t.image_width ?? x1) * s}" height="${(t.image_height ?? y1) * s}"
      clip-path="url(#tt${t.template_id})" preserveAspectRatio="none"/></svg>`;
}

function renderPlateMatching(rp) {
  const box = $("#rp-matching");
  const c = rp.matches;
  const seen = c.accepted + c.confirmed;
  if (!rp.templates.length && !seen && !c.candidate && !c.rejected) {
    box.innerHTML = `<span class="muted">Visual matching: no templates. Draw one on a photo of this plate ("+ match template" above the photo).</span>`;
    return;
  }
  box.innerHTML = `<b>Visual matching</b>: ${seen} photo${seen === 1 ? "" : "s"} recognised
    (${c.accepted} by score, ${c.confirmed} confirmed)${c.candidate ? `, <span class="s-single">${c.candidate} to review</span>` : ""}${c.rejected ? `, ${c.rejected} rejected` : ""}
    <div class="tpls">${rp.templates.map((t) => `<figure>${templateThumb(t)}
      <figcaption>${esc(t.name || `template ${t.template_id}`)} · image ${t.image_id}</figcaption>
      <button type="button" data-delete-template="${t.template_id}" class="danger">delete</button></figure>`).join("")}</div>
    ${rp.templates.length ? `<button type="button" data-run="${rp.reference_point_id}" title="all templates of this plate against all photos, a few minutes in the background">search photos again</button>` : ""}`;
}

$("#rp-matching").addEventListener("click", async (e) => {
  const run = e.target.closest("button[data-run]");
  if (run) {
    $("#rp-dialog").close();
    return startJob(() => api("/api/match-run", {method: "POST", body: JSON.stringify({reference_point_id: Number(run.dataset.run)})}));
  }
  const del = e.target.closest("button[data-delete-template]");
  if (!del) return;
  if (!confirm("Delete this template? Its unreviewed matches go too (search again to find them with the other templates).")) return;
  try {
    await api(`/api/match-templates/${del.dataset.deleteTemplate}?reviewer=${encodeURIComponent(reviewer())}`, {method: "DELETE"});
    renderPlateMatching(await api(`/api/reference-points/${$("#rp-form").dataset.id}`));
    await refreshMatches(true);
  } catch (err) { status(err.message, true); }
});

// ---------------------------------------------------------------- list chips (called by renderList)

function matchChip(r) {
  return (r.matches ?? []).filter((m) => m.status !== "rejected").map((m) =>
    `<span class="chip match match-${m.status}" title="visual match: ${esc(m.name)}, ${m.inliers} points (${m.status})">≈ ${esc(m.name)}</span>`).join("");
}
