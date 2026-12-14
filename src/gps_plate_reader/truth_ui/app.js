"use strict";
// Ground-truth review page. Talks to truth_app.py (same origin).

const $ = (sel, root = document) => root.querySelector(sel);
const PHOTO_FAR_M = 500;                  // as sightings.PHOTO_FAR_M: a reading farther from the photo's GPS is suspect
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
const fmt = (x, d = 6) => (x == null ? "" : Number(x).toFixed(d));
const SVG = "http://www.w3.org/2000/svg";

const store = {
  get(k, d) { try { return localStorage.getItem(k) ?? d; } catch { return d; } },
  set(k, v) { try { localStorage.setItem(k, v); } catch { /* private mode */ } },
};

const state = {
  images: [], flags: {}, physical: {}, tags: [], shown: [], current: null, group: null, detail: null,
  collapsed: new Set(JSON.parse(store.get("collapsed", "[]"))),   // groups folded in the tree
  run: null, plate: null, vb: null, size: null,
  // ground-truth form: "view" shows row `row` read-only, "edit" changes it (editing = its id),
  // "new" adds a row; snapshot = the form when editing began (unsaved changes?)
  // row: the stored row shown (Cancel returns to it); copyOf: the row a new one was copied from
  mode: "new", row: null, copyOf: null, editing: null, snapshot: null,
  rps: new Map(),                               // physical plates: id -> {name, origin, est_status, photos}
  region: null, drawing: false, handle: null,   // true corners being edited in the photo
};

function status(msg, isError = false) {
  const el = $("#status");
  el.textContent = msg;
  el.classList.toggle("error", isError);
}

async function api(path, opts = {}) {
  const res = await fetch(path, {headers: {"Content-Type": "application/json"}, ...opts});
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || res.statusText);
  return data;
}

const reviewer = () => $("#reviewer").value.trim();

// ---------------------------------------------------------------- list

async function loadList(keepScroll = false) {
  const top = $("#list-pane").scrollTop;
  const data = await api(`/api/images?reviewer=${encodeURIComponent(reviewer())}`);
  state.images = data.images;
  state.flags = data.flags;
  state.physical = data.physical;
  state.tags = data.tags;
  renderFolders();
  renderTagPick();
  renderList();
  if (keepScroll) $("#list-pane").scrollTop = top;
}

// the folder filter offers the folders the photos lie in (data/images/<GC code>/, own photos)
function renderFolders() {
  const sel = $("#folder");
  const want = sel.value || store.get("folder", "");
  const folders = [...new Set(state.images.map((r) => r.folder).filter(Boolean))].sort((a, b) => a.localeCompare(b));
  const count = (f) => state.images.filter((r) => r.folder === f).length;
  sel.innerHTML = `<option value="">all</option>` + folders.map((f) =>
    `<option value="${esc(f)}">${esc(f)} (${count(f)})</option>`).join("");
  sel.value = folders.includes(want) ? want : "";
}

// the tag filter: photos with any of the ticked tags (tags are typed in the image details)
const pickedTags = () => JSON.parse(store.get("tags", "[]")).filter((t) => state.tags.includes(t));
function renderTagPick() {
  const picked = pickedTags();
  const count = (t) => state.images.filter((r) => r.tags.includes(t)).length;
  $("#tag-options").innerHTML = state.tags.length ? state.tags.map((t) =>
    `<label><input type="checkbox" value="${esc(t)}" ${picked.includes(t) ? "checked" : ""}> ${esc(t)} (${count(t)})</label>`).join("")
    : '<span class="muted">no tags yet: add them in the image details</span>';
  $("#tagpick-label").textContent = picked.length ? picked.join(" or ") : "all";
}

function renderList() {
  const f = $("#filter").value;
  const folder = $("#folder").value;
  const picked = pickedTags();
  let rows = folder ? state.images.filter((r) => r.folder === folder) : state.images;
  if (picked.length) rows = rows.filter((r) => r.tags.some((t) => picked.includes(t)));
  if (f === "todo") rows = rows.filter((r) => r.status && !r.reviewed_by_me && r.priority > 0)
    .sort((a, b) => b.priority - a.priority || a.image_id - b.image_id);
  else if (f === "mine") rows = rows.filter((r) => r.reviewed_by_me);
  else if (f === "truth") rows = rows.filter((r) => r.truth_rows > 0);
  else if (f === "unprocessed") rows = rows.filter((r) => !r.status);
  // digit repair candidates (repair.py): a one-digit repair that makes the plate's own cross-check pass
  else if (f === "repair1") rows = rows.filter((r) => r.repairs.some((h) => h.source === "cross-check" && h.digits === 1));
  else if (f === "repair") rows = rows.filter((r) => r.repairs.length);
  // visual matches (visual_match.py): below the threshold and not reviewed / all
  else if (f === "match-review") rows = rows.filter((r) => r.matches.some((m) => m.status === "candidate"))
    .sort((a, b) => Math.max(...b.matches.map((m) => m.inliers)) - Math.max(...a.matches.map((m) => m.inliers)));
  else if (f === "match") rows = rows.filter((r) => r.matches.length);
  else if (f === "pixel") rows = rows.filter((r) => r.pixel === "unreadable" || r.pixel === "impaired")
    .sort((a, b) => (a.pixel === "unreadable" ? 0 : 1) - (b.pixel === "unreadable" ? 0 : 1) || a.image_id - b.image_id);
  const weight = (flag) => (["kept_out", "contradicts", "conflict"].includes(flag) ? 3 : ["unverified", "low_conf", "error"].includes(flag) ? 2 : 1);
  // gid: the group (physical plate id, 0 = none) the row is listed under in the tree
  const row = (r, gid = null) => `
    <tr data-id="${r.image_id}" ${gid != null ? `data-in="${gid}"` : ""} class="${isCurrent(r.image_id, gid) ? "current" : ""} ${r.reviewed_by_me ? "done" : ""} ${gid != null ? "member" : ""}">
      <td>${r.image_id}</td>
      <td title="${esc(r.folder || "")}: ${esc(r.author || "")} ${esc(r.log_date || "")}">${r.source === "listing" ? "L" : r.source === "local" ? "own" : "log"}</td>
      <td>${r.status ? r.priority : '<span class="muted">–</span>'}</td>
      <td>${matchChip(r)}${repairChip(r)}${pixelChip(r.pixel)}${r.duplicates.length ? `<span class="chip dup" title="same file as image ${r.duplicates.join(", ")}">×${r.duplicates.length + 1}</span>` : ""}${r.status === "no_plate" ? '<span class="chip">no plate</span>' : ""}${r.qr ? '<span class="chip qr" title="QR code found in the photo">QR</span>' : ""}${r.tags.map((t) => `<span class="chip tag">${esc(t)}</span>`).join("")}${r.flags.map((fl) =>
        `<span class="chip w${weight(fl)}" title="${esc(state.flags[fl])}">${fl.replace("_", " ")}</span>`).join("")}</td>
      <td>${r.truth_rows || ""}</td>
    </tr>`;
  $("#tree-tools").hidden = !$("#group").checked;
  if (!$("#group").checked) {
    state.shown = rows.map((r) => ({image_id: r.image_id, group: null}));
    $("#list tbody").innerHTML = rows.map((r) => row(r)).join("");
    $("#list-summary").textContent = `${rows.length} of ${state.images.length} images${folder ? ` (folder ${folder})` : ""}${picked.length ? ` (tag ${picked.join(" or ")})` : ""}`;
    return;
  }
  // tree: one group per physical plate, by name; images without one last
  const groups = new Map();
  for (const r of rows) {
    for (const id of r.physical.length ? r.physical : [0]) {
      if (!groups.has(id)) groups.set(id, []);
      groups.get(id).push(r);
    }
  }
  const pp = (id) => state.physical[id] || {name: "no physical plate", origin: "", est_status: ""};
  const order = [...groups.keys()].sort((a, b) => (a === 0) - (b === 0)
    || pp(a).name.localeCompare(pp(b).name, "de", {numeric: true, sensitivity: "base"}));
  const shown = [];
  $("#list tbody").innerHTML = order.map((id) => {
    const g = groups.get(id), p = pp(id), open = !state.collapsed.has(String(id));
    if (open) g.forEach((r) => shown.push({image_id: r.image_id, group: id}));
    const done = g.filter((r) => r.reviewed_by_me).length;
    return `<tr class="group" data-group="${id}" title="${id ? `physical plate ${id}` : "no plate linked"}">
      <td colspan="5"><span class="twisty">${open ? "▾" : "▸"}</span>${esc(p.name)}${id ? `<button type="button" class="rp-edit" data-rp="${id}" title="change name, official data and notes of this physical plate">edit</button><button type="button" class="rp-map" data-map-rp="${id}" title="show this physical plate on the map">map</button>` : ""}
        <span class="muted">${p.origin === "listing" ? "listed" : p.origin ? "discovered" : ""}${p.est_status ? ` · ${esc(p.est_status)}` : ""} · ${g.length} image${g.length === 1 ? "" : "s"}${done ? ` · ${done} ✓` : ""}</span></td>
    </tr>${open ? g.map((r) => row(r, id)).join("") : ""}`;
  }).join("");
  state.shown = shown;
  state.treeGroups = [...groups.keys()].map(String);
  $("#list-summary").textContent = `${rows.length} of ${state.images.length} images in ${groups.size} groups (an image with several plates is listed under each)`;
}

// fold or unfold every group of the tree at once
function foldTree(folded) {
  state.collapsed = folded ? new Set([...state.collapsed, ...(state.treeGroups ?? [])]) : new Set();
  store.set("collapsed", JSON.stringify([...state.collapsed]));
  renderList();
}
$("#collapse-all").addEventListener("click", () => foldTree(true));
$("#expand-all").addEventListener("click", () => foldTree(false));

$("#list tbody").addEventListener("click", (e) => {
  const onMap = e.target.closest("button[data-map-rp]");
  if (onMap) return showOnMap(Number(onMap.dataset.mapRp));
  const edit = e.target.closest("button[data-rp]");
  if (edit) return editPlate(Number(edit.dataset.rp));
  const g = e.target.closest("tr[data-group]");
  if (g) {
    const k = g.dataset.group;
    if (!state.collapsed.delete(k)) state.collapsed.add(k);
    store.set("collapsed", JSON.stringify([...state.collapsed]));
    return renderList();
  }
  const tr = e.target.closest("tr[data-id]");
  if (tr) openImage(Number(tr.dataset.id), tr.dataset.in != null ? Number(tr.dataset.in) : null);
});

// pixel quality class (pixel_quality.py), only when it is a warning
const PIXEL_TIP = {
  unreadable: "pixel quality: characters too small or blurred to read (provisional thresholds)",
  impaired: "pixel quality: some digits at risk (provisional thresholds)",
};
function pixelChip(c) {
  return PIXEL_TIP[c] ? `<span class="chip px-${c}" title="${PIXEL_TIP[c]}">px ${c}</span>` : "";
}

// one line per reading: class, character heights, edges, text sizes
function pixelLine(p) {
  const q = p.pixel_quality;
  if (!q) return "";
  const px = (v) => (v == null ? "–" : `${Math.round(v * 10) / 10} px`);
  const sizes = q.sizes.length
    ? q.sizes.map(([h, n, rows]) => `${Math.round(h)} px ×${n}`).join(", ")
    : "no text rows found";
  return `<div class="pixel muted" title="char height: area-weighted median over all text (drives the class); smallest: smallest text size with 6+ characters; edges: ~1 px sharp, more when blurred; text sizes: height × characters; plate: square root of its area. Thresholds are provisional.">
    pixel quality: <span class="px-${p.pixel_class}">${esc(p.pixel_class || "?")}</span> ·
    characters ${px(q.char_px)}, smallest text ${px(q.small_px)} · edges ${px(q.edge_px)} ·
    text sizes ${sizes} · plate ${q.plate_px} px</div>`;
}

// digit repair hints of an image: chip with the fewest changed digits, the hints as tooltip
function repairChip(r) {
  if (!r.repairs.length) return "";
  const digits = Math.min(...r.repairs.map((h) => h.digits));
  const tip = r.repairs.map((h) => `plate ${h.plate_id}, ${h.source}: ${h.text}`).join("\n");
  return `<span class="chip repair" title="${esc(tip)}">repair ${digits}</span>`;
}

// in the tree an image can be listed under several plates: the row it was opened from counts
const isCurrent = (id, gid) => id === state.current && (gid == null || state.group == null || gid === state.group);

function step(delta) {
  const i = state.shown.findIndex((r) => r.image_id === state.current && (r.group == null || state.group == null || r.group === state.group));
  const next = state.shown[i < 0 ? 0 : i + delta];
  if (next) openImage(next.image_id, next.group);
}

// ---------------------------------------------------------------- detail

// group: the physical plate the image was opened under (tree view); its plate is selected.
// row: the ground-truth row to show (default: the one shown before on the same image, else
// the first); force: discard unsaved changes in the form without asking (after a save)
async function openImage(id, group = undefined, {row = null, force = false} = {}) {
  if (!force && !confirmDiscard()) return;
  try {
    status(`loading image ${id} …`);
    const d = await api(`/api/images/${id}`);
    const keep = row ?? (id === state.current ? state.row : null);
    if (group !== undefined || id !== state.current) state.group = group ?? null;
    state.current = id;
    state.detail = d;
    if (mstate.drawing || mstate.box) endDrawing(true);   // a template drawn on another photo
    state.run = d.extractions[0]?.extraction_id ?? null;
    const plates = currentRun()?.plates ?? [];
    state.plate = (plates.find((p) => state.group && p.reference_point?.reference_point_id === state.group) ?? plates[0])?.plate_id ?? null;
    $("#empty").hidden = true;
    $("#detail").hidden = false;
    $("#truth-pane").hidden = false;
    document.querySelectorAll("#list tr.current").forEach((tr) => tr.classList.remove("current"));
    const tr = $(`#list tr[data-id="${id}"]${state.group != null ? `[data-in="${state.group}"]` : ""}`) ?? $(`#list tr[data-id="${id}"]`);
    if (tr) { tr.classList.add("current"); tr.scrollIntoView({block: "nearest"}); }
    renderHead();
    renderTags();
    applySplit();                                 // the meta line's height differs per image
    loadPhoto();
    renderRuns();
    const shown = d.truth.find((t) => t.truth_id === keep) ?? d.truth[0];
    state.row = null;
    if (shown) showRow(shown);
    else resetForm();
    status("");
  } catch (err) {
    status(err.message, true);
  }
}

const currentRun = () => state.detail?.extractions.find((x) => x.extraction_id === state.run);
const currentPlate = () => currentRun()?.plates.find((p) => p.plate_id === state.plate);

function renderHead() {
  const im = state.detail.image;
  $("#title").textContent = `Image ${im.image_id} · ${im.source}`;
  const log = im.log_text ? `<details><summary>log text</summary><pre>${esc(im.log_text)}</pre></details>` : "";
  const original = im.source === "local" ? `/api/images/${im.image_id}/file` : im.url;
  const by = [im.folder, [im.author, im.log_date, im.log_type].filter(Boolean).join(" ")].filter(Boolean);
  const pp = im.photo_position;
  const gps = pp ? `<div class="photo-gps">Photo GPS: <a href="https://www.openstreetmap.org/?mlat=${pp.lat}&mlon=${pp.lon}#map=18/${pp.lat}/${pp.lon}" target="_blank" rel="noopener">${fmt(pp.lat)} ${fmt(pp.lon)}</a>${
    pp.accuracy_m != null ? ` ±${Math.round(pp.accuracy_m)} m` : ""}${pp.taken_at ? ` · taken ${esc(pp.taken_at.replace("T", " "))}` : ""}${
    pp.plates.map((p) => ` · <b>${km(p.distance_m)}</b> from ${esc(p.name)}${p.est_status === "confirmed" ? "" : ` (${esc(p.est_status)})`}`).join("")}</div>` : "";
  const where = im.plate_locations.map((p) => `<div class="plate-loc">${esc(p.name)}${p.est_status === "confirmed" ? "" : ` (${esc(p.est_status)})`}: ${fmt(p.lat)} ${fmt(p.lon)} · ${mapLinks(p.lat, p.lon, p.name)}</div>`).join("");
  $("#meta").innerHTML = `${by.map(esc).join(" · ")} ·
    ${esc(im.file_name)} ${im.width ? `· ${im.width}×${im.height}` : ""} ·
    <a href="${esc(original)}" target="_blank" rel="noopener">original</a>${where}${gps}${qrLine(im.qr_codes)}
    ${state.detail.duplicates.length ? `<div class="dup">Same file as image ${state.detail.duplicates.join(", ")}: their model runs are listed too, and ground truth recorded here applies to all of them.</div>` : ""}${log}`;
}

function renderTags() {
  const im = state.detail.image;
  $("#tags-edit").innerHTML = `Tags: ${im.tags.map((t) => `<span class="chip tag">${esc(t)}<button type="button" class="tag-del" data-tag="${esc(t)}" title="remove the tag">×</button></span>`).join("")}
    <input id="tag-new" list="tag-list" placeholder="add tag" size="14" maxlength="40"><datalist id="tag-list">${state.tags.filter((t) => !im.tags.includes(t)).map((t) => `<option value="${esc(t)}">`).join("")}</datalist>`;
}

// a position in Apple Maps and Google Maps (new tab)
function mapLinks(lat, lon, name = "") {
  const a = `https://maps.apple.com/?ll=${lat},${lon}&q=${encodeURIComponent(name || `${lat},${lon}`)}`;
  const g = `https://www.google.com/maps/search/?api=1&query=${lat},${lon}`;
  return `<a href="${esc(a)}" target="_blank" rel="noopener noreferrer">Apple Maps</a> · <a href="${esc(g)}" target="_blank" rel="noopener noreferrer">Google Maps</a>`;
}

// the photo details fold away (remembered per browser); tags and photo tools stay
function foldHead(folded) {
  $("#meta").hidden = folded;
  $("#head-fold").setAttribute("aria-expanded", String(!folded));
  $("#head-fold .twisty").textContent = folded ? "▸" : "▾";
  store.set("headFolded", folded ? "1" : "");
  if (state.detail) applySplit();                // the photo gets the space
}
$("#head-fold").addEventListener("click", () => foldHead(!$("#meta").hidden));
foldHead(store.get("headFolded", "") === "1");

// QR codes decoded in the photo (qr.py): usually the provider's page, sometimes the plate's own
const qrLink = (t) => /^(https?:\/\/|www\.)/i.test(t)
  ? `<a href="${esc(/^www\./i.test(t) ? `http://${t}` : t)}" target="_blank" rel="noopener noreferrer">${esc(t)}</a>` : esc(t);
const qrLine = (codes) => codes?.length ? `<div class="qr-codes">QR: ${codes.map((c) => qrLink(c.text ?? c)).join(" · ")}</div>` : "";

async function addTag(tag) {
  tag = tag.trim();
  if (!tag) return;
  await api(`/api/images/${state.current}/tags`, {method: "POST", body: JSON.stringify({tag, reviewer: reviewer()})});
  await refreshTags();
}
async function removeTag(tag) {
  await api(`/api/images/${state.current}/tags?tag=${encodeURIComponent(tag)}`, {method: "DELETE"});
  await refreshTags();
}
async function refreshTags() {
  const id = state.current;
  const [detail] = await Promise.all([api(`/api/images/${id}`), loadList(true)]);
  if (state.current !== id) return;
  state.detail.image.tags = detail.image.tags;
  renderTags();
  $("#tag-new")?.focus();
}
$("#tags-edit").addEventListener("click", (e) => {
  const del = e.target.closest(".tag-del");
  if (del) removeTag(del.dataset.tag).catch((err) => alert(err.message));
});
$("#tags-edit").addEventListener("keydown", (e) => {
  if (e.target.id === "tag-new" && e.key === "Enter") { e.preventDefault(); addTag(e.target.value).catch((err) => alert(err.message)); }
});

function renderRuns() {
  const runs = state.detail.extractions;
  $("#runs").innerHTML = runs.length ? runs.map((x) => `
    <button data-run="${x.extraction_id}" class="${x.extraction_id === state.run ? "active" : ""}"
      title="${esc(x.extracted_at)}">#${x.extraction_id}${x.image_id !== state.current ? ` (image ${x.image_id})` : ""} ${esc(x.model)} ${esc(x.algo_version)} · ${esc(x.status)}${x.duration_s ? ` · ${x.duration_s}s` : ""}</button>`).join("")
    : '<span class="muted">not processed yet</span>';
  renderPlates();
  renderMatches();
  drawOverlay();
  const plates = currentRun()?.plates ?? [];
  const statuses = [...new Set(plates.map((p) => p.reading_status).filter(Boolean))];
  $("#runs-summary").textContent = runs.length
    ? `${runs.length} run${runs.length === 1 ? "" : "s"} · ${plates.length} plate${plates.length === 1 ? "" : "s"} in the shown run${statuses.length ? ` (${statuses.join(", ")})` : ""}`
    : "";
}

// the model runs and their readings fold away (remembered per browser), e.g. to see the visual matches
function foldRuns(folded) {
  $("#runs-body").hidden = folded;
  $("#runs-fold").setAttribute("aria-expanded", String(!folded));
  $("#runs-fold .twisty").textContent = folded ? "▸" : "▾";
  store.set("runsFolded", folded ? "1" : "");
}
$("#runs-fold").addEventListener("click", () => foldRuns(!$("#runs-body").hidden));
foldRuns(store.get("runsFolded", "") === "1");

$("#runs").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-run]");
  if (!b) return;
  state.run = Number(b.dataset.run);
  state.plate = currentRun()?.plates[0]?.plate_id ?? null;
  renderRuns();
});

function renderPlates() {
  const run = currentRun();
  if (!run) { $("#plates").innerHTML = ""; return; }
  const missed = run.not_detected.map((s) => `<div class="v-not_detected">plate ${s.plate_no} of the ground truth: not detected</div>`).join("");
  const err = run.error ? `<div class="invalid">${esc(run.error)}</div>` : "";
  $("#plates").innerHTML = err + missed + (run.plates.length ? run.plates.map((p) => {
    const rp = p.reference_point;
    const sc = p.score ? `<span class="v-${p.score.verdict}">truth: <b>${p.score.verdict}</b>${p.score.distance_m != null ? ` (${Math.round(p.score.distance_m)} m)` : ""}${p.score.names ? `, names ${p.score.names}` : ""}</span>` : "";
    const coords = p.coordinates.map((c) => `
      <tr class="${c.valid ? "" : "invalid"}">
        <td>${esc(c.format || "")}</td><td>${esc(c.source_text)}</td>
        <td>${c.valid ? `${fmt(c.lat)} ${fmt(c.lon)}` : esc(c.parse_error || "invalid")}</td>
        <td class="p-${c.place_check || ""}">${esc(c.place_note || "")}</td>
        <td>${c.estimate_m != null ? Math.round(c.estimate_m) + " m" : ""}</td>
        ${c.photo_m != null ? `<td class="${c.photo_m > PHOTO_FAR_M ? "invalid" : ""}" title="distance to the GPS position of the photo">photo ${km(c.photo_m)}</td>` : ""}
      </tr>`).join("");
    return `<div class="plate ${p.plate_id === state.plate ? "selected" : ""}" data-plate="${p.plate_id}">
      <div class="plate-head">
        <b>plate ${p.order_no ?? "?"}</b>
        <span>conf ${esc(p.detect_confidence || "?")}</span>
        <span class="r-${p.reading_status}">reading ${esc(p.reading_status || "")}</span>
        ${p.cross_check ? `<span>cross-check ${esc(p.cross_check)}</span>` : ""}
        ${pixelChip(p.pixel_class)}
        <span>${rp ? `→ ${esc(rp.name)} (${esc(rp.origin)}, ${esc(rp.est_status || "")}, ${esc(p.link_method || "")})<button type="button" class="rp-edit" data-rp="${rp.reference_point_id}" title="change name, official data and notes of this physical plate">edit</button><button type="button" class="rp-map" data-map-rp="${rp.reference_point_id}" title="show this physical plate on the map">map</button>` : '<span class="muted">no physical plate</span>'}</span>
        ${sc}
      </div>
      <pre>${esc(p.plate_text || "")}</pre>${qrLine(p.qr_codes)}
      ${p.coordinates.length ? `<table class="coords"><tbody>${coords}</tbody></table>` : ""}
      ${pixelLine(p)}
      ${p.warnings.length ? `<div class="muted">${esc(p.warnings.join(" · "))}</div>` : ""}
    </div>`;
  }).join("") : '<span class="muted">no plate detected</span>');
}

$("#plates").addEventListener("click", (e) => {
  const onMap = e.target.closest("button[data-map-rp]");
  if (onMap) return showOnMap(Number(onMap.dataset.mapRp));
  const edit = e.target.closest("button[data-rp]");
  if (edit) return editPlate(Number(edit.dataset.rp));
  const card = e.target.closest(".plate[data-plate]");
  if (card) selectPlate(Number(card.dataset.plate));
});

function selectPlate(id) {
  state.plate = id;
  document.querySelectorAll(".plate").forEach((el) => el.classList.toggle("selected", Number(el.dataset.plate) === id));
  drawOverlay();
  if (state.mode === "new") {                     // a new row follows the selected plate
    const clean = snapshot() === state.snapshot;
    $("#truth-form").plate_no.value = currentPlate()?.order_no ?? 1;
    if (clean) state.snapshot = snapshot();       // not a change of the reviewer's
  }
}

// ---------------------------------------------------------------- image viewer

function loadPhoto() {
  const im = state.detail.image;
  const photo = $("#photo");
  const setSize = (w, h) => {
    state.size = {w, h};
    photo.setAttribute("width", w);
    photo.setAttribute("height", h);
    $("#turn").setAttribute("transform", turnTransform());
    fit();
    drawOverlay();
  };
  photo.setAttribute("href", `/api/images/${im.image_id}/file`);
  if (im.width && im.height) setSize(im.width, im.height);
  const probe = new Image();
  probe.onload = () => { if (!im.width) setSize(probe.naturalWidth, probe.naturalHeight); };
  probe.onerror = () => status("image file not found", true);
  probe.src = `/api/images/${im.image_id}/file`;
}

// Turning for viewing (image.rotation, degrees clockwise): the photo and its overlay sit in
// #turn, so everything stored stays in pixels of the photo as loaded. The view box and the
// pointer are in the turned frame: toImage() maps a pointer back to photo pixels.
const turned = () => [90, 270].includes(state.detail?.image.rotation);
const viewSize = () => (turned() ? {w: state.size.h, h: state.size.w} : state.size);
function turnTransform() {
  const r = state.detail.image.rotation, {w, h} = state.size;
  return r === 90 ? `translate(${h} 0) rotate(90)` : r === 180 ? `translate(${w} ${h}) rotate(180)`
    : r === 270 ? `translate(0 ${w}) rotate(270)` : "";
}
function toImage(evt) {
  const pt = $("#svg").createSVGPoint();
  pt.x = evt.clientX; pt.y = evt.clientY;
  return pt.matrixTransform($("#turn").getScreenCTM().inverse());
}
// a box or point in photo pixels in the turned frame (for zooming to it)
function toView(x, y) {
  const r = state.detail.image.rotation, {w, h} = state.size;
  return r === 90 ? [h - y, x] : r === 180 ? [w - x, h - y] : r === 270 ? [y, w - x] : [x, y];
}
async function rotate(by) {
  const im = state.detail.image;
  const {rotation} = await api(`/api/images/${im.image_id}/rotation`, {method: "POST", body: JSON.stringify({rotation: (im.rotation + by + 360) % 360})});
  im.rotation = rotation;
  $("#turn").setAttribute("transform", turnTransform());
  fit();
}
$("#rotate-left").addEventListener("click", () => rotate(-90).catch((e) => status(e.message, true)));
$("#rotate-right").addEventListener("click", () => rotate(90).catch((e) => status(e.message, true)));

function setViewBox() {
  const v = state.vb;
  $("#svg").setAttribute("viewBox", `${v.x} ${v.y} ${v.w} ${v.h}`);
  drawOverlay();                                // keep the corner markers the same size on screen
}
window.addEventListener("resize", () => { if (state.size) drawOverlay(); });

// image units per screen pixel at the current zoom
function px() {
  const m = $("#svg").getScreenCTM();
  return m && m.a ? 1 / m.a : Math.max(state.size.w, state.size.h) / 800;
}

function fit() {
  if (!state.size) return;
  const {w, h} = viewSize();
  state.vb = {x: 0, y: 0, w, h};
  setViewBox();
}

// a point clamped to the image (corner handles cannot leave it)
function inImage(p) {
  return [Math.round(Math.min(Math.max(p.x, 0), state.size.w)), Math.round(Math.min(Math.max(p.y, 0), state.size.h))];
}

function toSvg(evt) {
  const svg = $("#svg");
  const pt = svg.createSVGPoint();
  pt.x = evt.clientX; pt.y = evt.clientY;
  return pt.matrixTransform(svg.getScreenCTM().inverse());
}

$("#svg").addEventListener("wheel", (e) => {
  if (!state.vb) return;
  e.preventDefault();
  const p = toSvg(e);
  const k = e.deltaY < 0 ? 0.8 : 1.25;
  const v = state.vb;
  state.vb = {x: p.x - (p.x - v.x) * k, y: p.y - (p.y - v.y) * k, w: v.w * k, h: v.h * k};
  setViewBox();
}, {passive: false});

let drag = null;
$("#svg").addEventListener("pointerdown", (e) => {
  if (templatePointer(e, "down")) return;        // drawing a match template (match.js)
  if (state.drawing) {
    state.region.push(inImage(toImage(e)));
    if (state.region.length === 4) state.drawing = false;
    regionChanged();
    if (!state.drawing) suggestPlateNo();
    return;
  }
  // pan from anywhere, also inside a plate; a press without movement selects the plate
  const plate = e.target.closest("[data-plate]")?.dataset.plate;
  drag = {start: toSvg(e), x: e.clientX, y: e.clientY, moved: false, plate};
  $("#svg").setPointerCapture(e.pointerId);
});
$("#svg").addEventListener("pointermove", (e) => {
  if (templatePointer(e, "move")) return;
  if (state.handle != null) {
    state.region[state.handle] = inImage(toImage(e));
    drawOverlay();
    return;
  }
  if (!drag || !state.vb) return;
  if (!drag.moved && Math.hypot(e.clientX - drag.x, e.clientY - drag.y) < 4) return;   // click, not yet a drag
  drag.moved = true;
  const p = toSvg(e);
  state.vb.x -= p.x - drag.start.x;
  state.vb.y -= p.y - drag.start.y;
  setViewBox();
});
$("#svg").addEventListener("pointerup", (e) => {
  if (templatePointer(e, "up")) return;
  if (drag && !drag.moved && drag.plate) selectPlate(Number(drag.plate));
  drag = null;
  if (state.handle != null) { state.handle = null; regionChanged(); suggestPlateNo(); }
});
$("#svg").addEventListener("dblclick", fit);

// ---------------------------------------------------------------- photo / readings divider

const SPLIT_MIN = 0.25, SPLIT_MAX = 0.75, SPLIT_DEFAULT = 0.6;
let split = Number(store.get("split", SPLIT_DEFAULT)) || SPLIT_DEFAULT;

// the space photo and readings share: the detail column below title and meta line
function splitSpace() {
  const d = $("#detail"), v = $("#viewer");
  return d.getBoundingClientRect().bottom - v.getBoundingClientRect().top - $("#split").offsetHeight;
}

function applySplit() {
  const v = $("#viewer");
  if ($("#detail").hidden || matchMedia("(max-width: 700px)").matches) { v.style.height = ""; return; }
  split = Math.min(SPLIT_MAX, Math.max(SPLIT_MIN, split));
  v.style.height = `${Math.round(splitSpace() * split)}px`;
  $("#split").setAttribute("aria-valuenow", Math.round(split * 100));
  if (state.size) drawOverlay();                // markers keep their size on screen
}

function setSplit(f) {
  split = f;
  applySplit();
  store.set("split", String(Math.round(split * 1000) / 1000));
}

let splitDrag = null;
$("#split").addEventListener("pointerdown", (e) => {
  splitDrag = {top: $("#viewer").getBoundingClientRect().top, space: splitSpace()};
  $("#split").setPointerCapture(e.pointerId);
  $("#split").classList.add("dragging");
});
$("#split").addEventListener("pointermove", (e) => {
  if (splitDrag) setSplit((e.clientY - splitDrag.top) / splitDrag.space);
});
$("#split").addEventListener("pointerup", () => { splitDrag = null; $("#split").classList.remove("dragging"); });
$("#split").addEventListener("dblclick", () => setSplit(SPLIT_DEFAULT));
$("#split").addEventListener("keydown", (e) => {
  if (e.key === "ArrowUp" || e.key === "ArrowDown") {
    e.preventDefault();
    setSplit(split + (e.key === "ArrowUp" ? -0.05 : 0.05));
  }
});
window.addEventListener("resize", applySplit);
$("#show-all").addEventListener("change", drawOverlay);

function el(name, attrs, parent) {
  const n = document.createElementNS(SVG, name);
  for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
  parent.appendChild(n);
  return n;
}

function drawOverlay() {
  const g = $("#overlay");
  g.innerHTML = "";
  const run = currentRun();
  if (!state.size) return;
  const font = Math.max(state.size.w, state.size.h) / 35;
  for (const t of state.detail.truth) {
    if (t.region) el("polygon", {points: t.region.map((p) => p.join(",")).join(" "), class: "ov-truth", "vector-effect": "non-scaling-stroke", "stroke-width": 2}, g);
  }
  for (const p of run?.plates ?? []) {
    const sel = p.plate_id === state.plate;
    if (!sel && !$("#show-all").checked) continue;
    const grp = el("g", {class: sel ? "ov-sel" : "ov-dim", "data-plate": p.plate_id, style: "cursor:pointer"}, g);
    if (p.box) {
      const [x1, y1, x2, y2] = p.box;
      el("rect", {x: x1, y: y1, width: x2 - x1, height: y2 - y1, class: "ov-box", "vector-effect": "non-scaling-stroke", "stroke-width": sel ? 3 : 2}, grp);
    }
    if (p.corners) {
      el("polygon", {points: p.corners.map((c) => c.join(",")).join(" "), class: "ov-corners", "vector-effect": "non-scaling-stroke", "stroke-width": sel ? 3 : 2}, grp);
      const u = px();
      if (sel) p.corners.forEach((c, i) => {
        for (const cls of ["ov-handle-halo", "ov-corner-pt"]) {    // outer ring + small centre ring
          el("circle", {cx: c[0], cy: c[1], r: 8 * u, class: cls, "vector-effect": "non-scaling-stroke"}, grp);
          el("circle", {cx: c[0], cy: c[1], r: 2 * u, class: cls, "vector-effect": "non-scaling-stroke"}, grp);
        }
        const t = el("text", {x: c[0] + 9 * u, y: c[1] - 9 * u, "font-size": 13 * u, class: "ov-label ov-label-detected", "stroke-width": 2.5 * u}, grp);
        t.textContent = i + 1;
      });
    }
    const anchor = p.box ? [p.box[0], p.box[1]] : p.corners?.[0];
    if (anchor) {
      const t = el("text", {x: anchor[0] + font / 4, y: anchor[1] + font, "font-size": font, class: "ov-label", "stroke-width": font / 8}, grp);
      t.textContent = p.order_no ?? "?";
    }
  }
  drawMatches(g, font);                          // visual matches and templates (match.js)
  drawRegion(g, font);
  // labels upright on screen, whichever way the photo is turned
  const r = state.detail.image.rotation;
  if (r) for (const t of g.querySelectorAll("text")) t.setAttribute("transform", `rotate(${-r} ${t.getAttribute("x")} ${t.getAttribute("y")})`);
}

function drawRegion(g, font) {
  const r = state.region;
  if (!r || !r.length) return;
  const pts = r.map((c) => c.join(",")).join(" ");
  el(r.length === 4 ? "polygon" : "polyline", {points: pts, class: "ov-region", "vector-effect": "non-scaling-stroke", "stroke-width": 3}, g);
  const rad = 9 * px();                                          // constant size on screen
  r.forEach((c, i) => {
    const h = el("g", {class: "ov-handle", "data-handle": i, style: state.mode === "view" ? "cursor: inherit" : ""}, g);
    for (const cls of ["ov-handle-halo", "ov-handle-line"]) {
      el("circle", {cx: c[0], cy: c[1], r: rad, class: cls, "vector-effect": "non-scaling-stroke"}, h);
      el("line", {x1: c[0] - rad * 1.4, y1: c[1], x2: c[0] + rad * 1.4, y2: c[1], class: cls, "vector-effect": "non-scaling-stroke"}, h);
      el("line", {x1: c[0], y1: c[1] - rad * 1.4, x2: c[0], y2: c[1] + rad * 1.4, class: cls, "vector-effect": "non-scaling-stroke"}, h);
    }
    const t = el("text", {x: c[0] + rad * 1.2, y: c[1] - rad * 1.2, "font-size": rad * 1.45, class: "ov-label ov-label-region", "stroke-width": rad / 3.6}, g);
    t.textContent = i + 1;
    if (state.mode === "view") return;             // a shown row's corners stay as stored
    h.addEventListener("pointerdown", (e) => {
      e.stopPropagation();
      state.handle = i;
      $("#svg").setPointerCapture(e.pointerId);
    });
  });
}

function regionChanged() {
  const r = state.region;
  $("#region-state").textContent = !r || !r.length ? "none" : r.length < 4 ? `${r.length} of 4 clicked` : "set (drag the green handles to adjust)";
  $("#viewer").classList.toggle("drawing", state.drawing);
  $("#mode-help").textContent = state.drawing
    ? `click corner ${r.length + 1} of 4 (top left, top right, bottom right, bottom left) · wheel: zoom · Esc: cancel`
    : "wheel: zoom · drag: pan · double-click: fit";
  drawOverlay();
}

// the detected plate with the form's plate number, else the selected one
$("#region-from-detection").addEventListener("click", () => {
  const p = currentPlate();
  if (!p?.corners) return status("select a detected plate first", true);
  state.region = p.corners.map((c) => [...c]);
  state.drawing = false;
  regionChanged();
  suggestPlateNo();
});
$("#region-draw").addEventListener("click", () => {
  state.region = [];
  state.drawing = true;
  regionChanged();
  $("#viewer").focus();
});
$("#region-clear").addEventListener("click", () => {
  state.region = null;
  state.drawing = false;
  regionChanged();
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && state.drawing) {
    state.drawing = false;
    if (state.region?.length < 4) state.region = null;
    regionChanged();
  }
});

// ---------------------------------------------------------------- ground truth

function renderTruth() {
  const rows = state.detail.truth;
  const me = reviewer();
  $("#truth-rows tbody").innerHTML = rows.length ? rows.map((t) => `
    <tr data-truth="${t.truth_id}" class="${state.row === t.truth_id ? "shown" : ""}" title="${esc(t.notes ? `${t.notes}\n\n` : "")}click to show this row">
      <td>${t.counts ? "★" : ""}</td>
      <td>${t.plate_no}</td>
      <td>${esc(t.reviewer)} <span class="muted">(${esc(t.reviewer_kind)}, ${esc((t.reviewed_at || "").slice(0, 16))})</span></td>
      <td>${t.has_plate == null ? "?" : t.has_plate ? "yes" : "no"}</td>
      <td>${esc(t.legible || "")}</td>
      <td>${t.lat != null ? `${fmt(t.lat, 5)} ${fmt(t.lon, 5)}` : ""}</td>
      <td>${esc(t.place || "")}</td>
    </tr>`).join("") : '<tr><td colspan="7" class="muted">none yet</td></tr>';
  const n = state.detail.numbering?.[me];
  $("#numbering").innerHTML = n?.issues.length ? `${n.issues.map((i) => `<div>⚠ ${esc(i)}</div>`).join("")}
    ${n.changes.length ? '<button type="button" id="renumber">Renumber by region</button>' : ""}` : "";
}

$("#numbering").addEventListener("click", async (e) => {
  if (e.target.id !== "renumber") return;
  const n = state.detail.numbering[reviewer()];
  const list = n.changes.map(([t, a, b]) => `row ${t}: plate ${a} → ${b}`).join("\n");
  if (!confirm(`Renumber your rows in reading order of their regions?\n\n${list}`)) return;
  try {
    const r = await api("/api/renumber", {method: "POST", body: JSON.stringify({reviewer: reviewer(), image_id: state.current})});
    status(`${r.changes.length} row(s) renumbered`);
    await openImage(state.current);
    loadList(true);
  } catch (err) {
    status(err.message, true);
  }
});

// reading order of boxes (as truth.reading_order): rows from the top, left to right within a row
function readingOrder(items) {
  const box = (pts) => ({top: Math.min(...pts.map((p) => p[1])), bottom: Math.max(...pts.map((p) => p[1])), left: Math.min(...pts.map((p) => p[0]))});
  const sorted = items.map((it) => ({it, b: box(it.region)})).sort((a, b) => a.b.top - b.b.top);
  const rows = [];
  for (const x of sorted) {
    const last = rows[rows.length - 1];
    if (last && x.b.top < Math.max(...last.map((y) => y.b.bottom))) last.push(x);
    else rows.push([x]);
  }
  return rows.flatMap((row) => row.sort((a, b) => a.b.left - b.b.left).map((x) => x.it));
}

// plate no. for the region being edited, from its place among the reviewer's other regions
function suggestPlateNo() {
  const f = $("#truth-form");
  if (state.region?.length !== 4 || radioValue(f, "has_plate") === "0") return;
  const others = state.detail.truth.filter((t) => t.reviewer === reviewer() && t.truth_id !== state.editing && t.has_plate !== 0);
  const fixed = new Set(others.filter((t) => !t.region).map((t) => t.plate_no));
  const me = {region: state.region, self: true};
  const order = readingOrder([...others.filter((t) => t.region), me]);
  let n = 0, k = 0;
  for (const it of order) {
    do n++; while (fixed.has(n));
    if (it.self) k = n;
  }
  if (k && Number(f.plate_no.value) !== k) {
    f.plate_no.value = k;
    status(`plate no. set to ${k} by the region's position (change it if needed)`);
  }
}

$("#truth-rows").addEventListener("click", (e) => {
  const tr = e.target.closest("tr[data-truth]");
  if (!tr) return;
  const row = state.detail.truth.find((t) => t.truth_id === Number(tr.dataset.truth));
  if (row && (state.mode === "view" && row.truth_id === state.row || !confirmDiscard())) return;
  if (row) showRow(row);
});

function setRadio(form, name, value) {
  const v = value == null ? "" : String(value === true ? 1 : value === false ? 0 : value);
  form.querySelectorAll(`input[name="${name}"]`).forEach((r) => { r.checked = r.value === v; });
}

// the form's content, to tell whether something was changed since editing began
function snapshot() {
  const f = $("#truth-form");
  return JSON.stringify([[...new FormData(f)].filter(([k]) => k !== "truth_id"),
                         [...f.querySelectorAll("input[type=radio]")].map((r) => r.checked), state.region]);
}

function confirmDiscard() {
  if (state.mode === "view" || !state.detail || snapshot() === state.snapshot) return true;
  return confirm("Discard the changes in the ground-truth form?");
}

const ownRow = (row) => Boolean(row && reviewer() && row.reviewer === reviewer());

function setMode(mode) {
  state.mode = mode;
  renderForm();
  state.snapshot = mode === "view" ? null : snapshot();   // after unlocking: FormData skips disabled fields
  drawOverlay();                                 // the corner handles are draggable only while editing
}

// fields locked in "view"; the buttons say what can be done next
function renderForm() {
  const mode = state.mode;
  const row = state.detail?.truth.find((t) => t.truth_id === state.row);
  const copied = state.detail?.truth.find((t) => t.truth_id === state.copyOf);
  $("#truth-fields").disabled = mode === "view";
  $("#save").textContent = mode === "view" ? (ownRow(row) ? "Edit" : "Copy as new row")
    : mode === "edit" ? "Save" : "Save as new row";
  $("#save").title = mode === "view" && !ownRow(row)
    ? "rows can only be changed by their reviewer: start a new row of your own from this one" : "";
  $("#cancel").hidden = mode === "view";
  $("#cancel").title = mode === "edit" || row ? "discard the changes and show the row as stored" : "clear the form";
  $("#reset-form").hidden = mode !== "view";
  $("#delete").hidden = mode !== "edit";
  $("#form-title").innerHTML = mode === "view" ? `Row ${row.truth_id} by ${esc(row.reviewer)} <span class="muted">(read-only)</span>`
    : mode === "edit" ? `Edit row ${state.editing}`
    : copied ? `New row <span class="muted">(copied from row ${copied.truth_id} by ${esc(copied.reviewer)})</span>` : "New row";
  renderTruth();
}

// show a stored row read-only
function showRow(row) {
  state.row = row.truth_id;
  state.copyOf = null;
  state.editing = null;
  fillForm(row);
  setMode("view");
}

// Edit (own row) or Copy as new row (someone else's)
function startEditing() {
  const row = state.detail.truth.find((t) => t.truth_id === state.row);
  if (!row) return;
  if (!reviewer()) { $("#reviewer").focus(); return status("enter your name as reviewer first", true); }
  if (ownRow(row)) {
    state.editing = row.truth_id;
    $("#truth-form").truth_id.value = row.truth_id;
    setMode("edit");
  } else {
    state.editing = null;
    state.copyOf = row.truth_id;
    $("#truth-form").truth_id.value = "";
    setMode("new");
  }
}

function fillForm(row) {
  const f = $("#truth-form");
  f.truth_id.value = "";
  f.plate_no.value = row.plate_no;
  f.basis.value = row.basis || "photo";
  setRadio(f, "has_plate", row.has_plate);
  setRadio(f, "coordinates_printed", row.has_plate === 0 ? "na" : row.coordinates_printed);
  setRadio(f, "legible", row.legible);
  syncLegible();
  for (const k of ["text", "printed_names", "place", "notes"]) f[k].value = row[k] || "";
  f.reference_point.value = rpName(row.reference_point_id);
  rpHint();
  state.region = row.region ? row.region.map((c) => [...c]) : null;
  state.drawing = false;
  regionChanged();
  preview();
}

// an empty form for a new row
function resetForm() {
  const f = $("#truth-form");
  f.reset();
  state.copyOf = null;                            // state.row stays: Cancel returns to it
  state.editing = null;
  f.truth_id.value = "";
  f.plate_no.value = currentPlate()?.order_no ?? 1;
  syncLegible();
  $("#parsed").innerHTML = "";
  $("#placecheck").innerHTML = "";
  rpHint();                                       // the field is empty now: no line under it
  state.region = null;
  state.drawing = false;
  regionChanged();
  setMode("new");
}

$("#reset-form").addEventListener("click", resetForm);
// back to the stored row (or an empty form if there is none), without saving
$("#cancel").addEventListener("click", () => {
  const row = state.detail?.truth.find((t) => t.truth_id === state.row);
  if (row) showRow(row);
  else resetForm();
  status("");
});
$("#copy-text").addEventListener("click", () => {
  const p = currentPlate();
  if (!p) return status("select a model reading first", true);
  const f = $("#truth-form");
  f.text.value = p.plate_text || "";              // plate no. stays: it may differ from the detection's
  preview();
  status("model text copied: correct it against the photo");
});

// no plate -> coordinates printed '–' (not applicable); nothing printed -> legible '–'
function syncLegible() {
  const f = $("#truth-form");
  const noPlate = radioValue(f, "has_plate") === "0";
  f.querySelectorAll('input[name="coordinates_printed"]').forEach((r) => {
    r.disabled = noPlate || r.value === "na";      // "–" is set by "no plate" only
  });
  if (noPlate) setRadio(f, "coordinates_printed", "na");
  if (!noPlate && radioValue(f, "coordinates_printed") === "na") setRadio(f, "coordinates_printed", null);
  // legible: '–' without printed coordinates, 'no' if that can't be told, else the reviewer's choice
  const printed = radioValue(f, "coordinates_printed");
  const fixed = noPlate || printed === "0" ? "" : printed === "" ? "no" : null;
  if (fixed !== null) setRadio(f, "legible", fixed);
  else if (radioValue(f, "legible") === "") f.querySelectorAll('input[name="legible"]').forEach((r) => { r.checked = false; });
  f.querySelectorAll('input[name="legible"]').forEach((r) => { r.disabled = fixed !== null || r.value === ""; });
}
document.querySelectorAll('#truth-form input[name="coordinates_printed"]').forEach((r) =>
  r.addEventListener("change", syncLegible));

function radioValue(form, name) {
  return form.querySelector(`input[name="${name}"]:checked`)?.value ?? "";
}

$("#truth-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  if (state.mode === "view") return startEditing();   // the button says "Edit" while a row is shown
  if (!reviewer()) { $("#reviewer").focus(); return status("enter your name as reviewer first", true); }
  const f = e.target;
  const flag = (v) => (v === "" || v === "na" ? null : v === "1");
  const body = {
    reviewer: reviewer(), image_id: state.current, truth_id: f.truth_id.value || null,
    plate_no: Number(f.plate_no.value), basis: f.basis.value,
    has_plate: flag(radioValue(f, "has_plate")), coordinates_printed: flag(radioValue(f, "coordinates_printed")),
    legible: radioValue(f, "legible") || null, text: f.text.value, printed_names: f.printed_names.value,
    place: f.place.value, notes: f.notes.value,
  };
  const rp = rpId(f.reference_point.value);
  if (rp === undefined) return status(`physical plate "${f.reference_point.value.trim()}": ${$("#rp-hint").textContent}; pick one from the list`, true);
  body.reference_point_id = rp;
  const noPlate = radioValue(f, "has_plate") === "0";
  if (!noPlate && Number(f.plate_no.value) === 0) return status("plate no. 0 means 'no plate in the photo': number plates from 1 in reading order", true);
  if (radioValue(f, "coordinates_printed") === "1" && !radioValue(f, "legible")) return status("choose whether the coordinates are legible", true);
  if (state.drawing || state.region?.length && state.region.length !== 4) return status("finish the 4 corners or clear them", true);
  body.region = state.region;   // null clears it
  // a row with a physical plate regroups the plates on the server: say so while it runs
  status(body.reference_point_id || state.editing ? "saving … (regrouping the physical plates)" : "saving …");
  $("#save").disabled = true;
  try {
    const r = await api("/api/truth", {method: "POST", body: JSON.stringify(body)});
    await openImage(state.current, undefined, {row: r.truth_id, force: true});   // shown read-only
    status(`row ${r.truth_id} saved`);
    loadList(true);
    loadReferencePoints();                        // a regroup may have renamed or added plates
  } catch (err) {
    status(err.message, true);
  } finally {
    $("#save").disabled = false;
  }
});

$("#delete").addEventListener("click", async () => {
  const id = state.editing;
  if (!id || !confirm(`Delete ground-truth row ${id}?`)) return;
  status("deleting …");
  try {
    await api(`/api/truth/${id}?reviewer=${encodeURIComponent(reviewer())}`, {method: "DELETE"});
    await openImage(state.current, undefined, {force: true});
    status(`row ${id} deleted`);
    loadList(true);
  } catch (err) {
    status(err.message, true);
  }
});

let previewTimer = null;
function preview() {
  clearTimeout(previewTimer);
  previewTimer = setTimeout(async () => {
    const f = $("#truth-form");
    if (!f.text.value.trim() && !f.printed_names.value.trim()) { $("#parsed").innerHTML = ""; $("#placecheck").innerHTML = ""; return; }
    try {
      const r = await api("/api/parse", {method: "POST", body: JSON.stringify({text: f.text.value, names: f.printed_names.value})});
      const part = r.partly;
      $("#parsed").innerHTML = part ? `<div class="r-single">partly legible: ${part.unknown} unknown character(s) → lat ${fmt(part.lat[0])}…${fmt(part.lat[1])}, lon ${fmt(part.lon[0])}…${fmt(part.lon[1])} (range up to ${part.size_m.toLocaleString()} m); readings inside count as correct</div>`
        : r.coordinates.length ? r.coordinates.map((c) => c.partly   // '?' in it: not an error
        ? `<div class="muted">${esc(c.format || "")} ${esc(c.source_text)}: partly legible, not used for the position</div>`
        : c.valid
        ? `<div class="p-consistent">${esc(c.format)} → ${fmt(c.lat)} ${fmt(c.lon)} <span class="muted">(${esc(c.source_text)})</span></div>`
        : `<div class="invalid">${esc(c.format || "")} ${esc(c.source_text)}: ${esc(c.errors.join("; "))}</div>`).join("")
        + (r.cross_check ? `<div class="${r.cross_check === "ok" ? "" : "r-conflict"}">cross-check${r.cross_check_partly ? ` with the legible digits of the ${esc(r.cross_check_partly)}` : ""}: ${esc(r.cross_check)}${r.cross_check_m != null ? ` (${r.cross_check_m < 10 ? r.cross_check_m.toFixed(2) : Math.round(r.cross_check_m).toLocaleString()} m apart)` : ""}</div>` : "")
        + (r.repair ? `<div class="repair">digit repair: ${esc(r.repair.text)} would pass (${r.repair.distance_m.toFixed(2)} m)</div>`
           : r.cross_check === "mismatch" ? '<div class="muted">digit repair: no unique explanation (1–2 changed digits)</div>' : "")
        : f.text.value.trim() ? '<span class="muted">no coordinate recognized</span>' : "";
      $("#placecheck").innerHTML = r.place ? `<span class="p-${r.place.result}">place check: ${esc(r.place.result)} – ${esc(r.place.note)}</span>` : "";
    } catch (err) {
      $("#parsed").textContent = err.message;
    }
  }, 350);
}
$("#truth-form").text.addEventListener("input", preview);
$("#truth-form").printed_names.addEventListener("input", preview);
document.querySelectorAll('#truth-form input[name="has_plate"]').forEach((r) => r.addEventListener("change", () => {
  const f = $("#truth-form");
  if (r.checked && r.value === "0") f.plate_no.value = 0;
  else if (r.checked && Number(f.plate_no.value) === 0) f.plate_no.value = currentPlate()?.order_no ?? 1;
  syncLegible();
}));

// ---------------------------------------------------------------- physical plates

// the form shows a physical plate by name (unique); the database stores its id
async function loadReferencePoints() {
  const rps = await api("/api/reference-points");
  state.rps = new Map(rps.map((r) => [r.reference_point_id, r]));
  // some browsers show only the label, so it starts with the name; city and state in it let
  // the browser match a typed city as well
  $("#rp-list").innerHTML = rps.map((r) => `<option value="${esc(r.name)}">${esc(r.name)} · ${esc(rpLabel(r))}</option>`).join("");
  const f = $("#truth-form");                    // names may have changed: show the current one
  const row = state.mode === "view" && state.detail?.truth.find((t) => t.truth_id === state.row);
  if (row) f.reference_point.value = rpName(row.reference_point_id);
  rpHint();
}

const rpName = (id) => (id == null ? "" : state.rps.get(id)?.name ?? `#${id}`);

function rpLabel(r) {
  const where = [r.city, r.state].filter((x, i, a) => x && a.indexOf(x) === i).join(", ");
  return [where, r.origin, r.est_status, r.photos ? `${r.photos} photo${r.photos === 1 ? "" : "s"}` : ""]
    .filter(Boolean).join(" · ");
}

// lower case without accents: 'Koeln', 'koln' and 'Köln' all find Köln, 'Strasse' Straße
const fold = (s) => (s || "").normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase()
  .replace(/ß/g, "ss").replace(/ae/g, "a").replace(/oe/g, "o").replace(/ue/g, "u").replace(/ss/g, "s").trim();

// what the typed text means: {id} for one plate, {id: null} for none, else {matches} (0 or several)
function rpMatch(text) {
  const v = fold(text);
  if (!v) return {id: null};
  const all = [...state.rps.values()];
  const exact = all.filter((r) => fold(r.name) === v);
  if (exact.length === 1) return {id: exact[0].reference_point_id};
  const m = text.trim().match(/^#?(\d+)$/);    // an id: '#12' or '12'
  if (m) return state.rps.has(Number(m[1])) ? {id: Number(m[1])} : {matches: []};
  const matches = all.filter((r) => [r.name, r.city, r.state].some((x) => fold(x).includes(v)));
  return matches.length === 1 ? {id: matches[0].reference_point_id} : {matches};
}

// null: none; a number: the plate; undefined: unknown or ambiguous
function rpId(text) {
  const r = rpMatch(text);
  return "id" in r ? r.id : undefined;
}

// under the field: which plate the text stands for, or why it stands for none
function rpHint() {
  const text = $("#truth-form").reference_point.value;
  const r = rpMatch(text);
  const el = $("#rp-hint");
  el.classList.toggle("invalid", !("id" in r));
  if ("id" in r) {
    const p = r.id == null ? null : state.rps.get(r.id);
    // other plates the text also fits ('Potsdam' -> also Potsdam (2), Potsdam (3)): the
    // browser's list leaves out the entry equal to the text, so say what else there is
    const v = fold(text);
    const also = p ? [...state.rps.values()].filter((o) => o !== p && [o.name, o.city].some((x) => fold(x).includes(v))) : [];
    el.textContent = !p ? "" : (fold(p.name) === v ? rpLabel(p) : `→ ${p.name} (${rpLabel(p)})`)
      + (also.length ? ` · also: ${also.slice(0, 4).map((o) => `${o.name} (${o.est_status || o.origin})`).join(", ")}${also.length > 4 ? ", …" : ""}` : "");
  } else {
    el.textContent = r.matches.length
      ? `${r.matches.length} plates match: ${r.matches.slice(0, 6).map((p) => p.name).join(", ")}${r.matches.length > 6 ? ", …" : ""}`
      : "no physical plate of this name";
  }
}
$("#truth-form").reference_point.addEventListener("input", rpHint);

// ---------------------------------------------------------------- editing a physical plate

const RP_FIELDS = ["name", "official_name", "city", "status", "operator", "official_text", "official_lat",
                   "official_lon", "official_system", "official_source", "notes"];

// official coordinates as published (UTM, …): converted by the server as you type; they then
// fill the decimal fields, which stay locked while the text is there
let officialSeq = 0;
async function officialPreview() {
  const f = $("#rp-form"), text = f.official_text.value.trim(), seq = ++officialSeq;
  for (const k of ["official_lat", "official_lon"]) f[k].readOnly = Boolean(text);
  if (!text) { $("#official-preview").textContent = ""; return; }
  try {
    const p = await api(`/api/official-position?text=${encodeURIComponent(text)}&system=${encodeURIComponent(f.official_system.value.trim())}`);
    if (seq !== officialSeq) return;
    f.official_lat.value = p.lat.toFixed(8);
    f.official_lon.value = p.lon.toFixed(8);
    $("#official-preview").textContent = `${p.format} → ${fmt(p.lat, 7)} ${fmt(p.lon, 7)} (EPSG ${p.epsg})${p.warnings.length ? ` · ${p.warnings.join("; ")}` : ""}`;
  } catch (err) {
    if (seq === officialSeq) $("#official-preview").textContent = err.message;
  }
}
$("#rp-form").official_text.addEventListener("input", officialPreview);
$("#rp-form").official_system.addEventListener("input", officialPreview);

// a new physical plate (map list, template form): the same dialog without a plate;
// onCreated(rp) is called after saving
function createPlate(prefill = {}, onCreated = null) {
  if (!reviewer()) { $("#reviewer").focus(); return status("enter your name as reviewer first", true); }
  const f = $("#rp-form");
  f.dataset.id = "";
  state.onPlateCreated = onCreated;
  for (const k of RP_FIELDS) f[k].value = prefill[k] ?? "";
  officialPreview();
  $("#rp-title").textContent = "New physical plate";
  $("#rp-meta").textContent = "discovered, without position until readings or official coordinates give one; " +
    "kept by every regroup (its notes say who created it)";
  $("#rp-matching").innerHTML = "";
  $("#rp-save").textContent = "Create";
  $("#rp-dialog").showModal();
  f.name.focus();
}

async function editPlate(id) {
  if (!reviewer()) { $("#reviewer").focus(); return status("enter your name as reviewer first", true); }
  try {
    const rp = await api(`/api/reference-points/${id}`);
    const f = $("#rp-form");
    f.dataset.id = id;
    state.onPlateCreated = null;
    $("#rp-save").textContent = "Save";
    renderPlateMatching(rp);                       // templates and matches (match.js)
    for (const k of RP_FIELDS) f[k].value = rp[k] ?? "";
    officialPreview();
    $("#rp-title").textContent = `Physical plate ${id}`;
    $("#rp-meta").textContent = [rp.origin === "listing" ? "from the listing" : "discovered", rp.state,
      rp.est_status && `estimate ${rp.est_status} ${fmt(rp.est_lat)} ${fmt(rp.est_lon)}`,
      rp.photos && `${rp.photos} photo${rp.photos === 1 ? "" : "s"}`].filter(Boolean).join(" · ");
    $("#rp-dialog").showModal();
    f.name.focus();
  } catch (err) {
    status(err.message, true);
  }
}

$("#rp-cancel").addEventListener("click", () => $("#rp-dialog").close());
$("#about-open").addEventListener("click", () => $("#about-dialog").showModal());
$("#about-close").addEventListener("click", () => $("#about-dialog").close());
$("#rp-form").addEventListener("submit", async (e) => {
  e.preventDefault();                              // stays open on an error
  const f = e.target;
  const body = {reviewer: reviewer(), ...Object.fromEntries(RP_FIELDS.map((k) => [k, f[k].value]))};
  $("#rp-save").disabled = true;
  try {
    const rp = await api(f.dataset.id ? `/api/reference-points/${f.dataset.id}` : "/api/reference-points",
                         {method: "POST", body: JSON.stringify(body)});
    $("#rp-dialog").close();
    if (!f.dataset.id) {
      await loadReferencePoints();
      mapStale();
      state.onPlateCreated?.(rp);
      return status(`physical plate "${rp.name}" created (${rp.reference_point_id})`);
    }
    await loadList(true);                          // the tree shows the new name
    await loadReferencePoints();
    mapStale();
    // the readings of the open image show it too, unless the ground-truth form has changes
    if (state.current && (state.mode === "view" || snapshot() === state.snapshot)) await openImage(state.current);
    status(`physical plate ${rp.reference_point_id} saved as "${rp.name}"`);
  } catch (err) {
    status(err.message, true);
  } finally {
    $("#rp-save").disabled = false;
  }
});

// ---------------------------------------------------------------- setup

$("#reviewer").value = store.get("reviewer", "");
$("#reviewer").addEventListener("change", () => {
  store.set("reviewer", reviewer());
  loadList(true);
  if (state.detail) renderForm();                 // Edit or Copy as new row depends on the reviewer
});
$("#filter").value = store.get("filter", "todo");
$("#group").checked = store.get("group", "0") === "1";
$("#group").addEventListener("change", () => { store.set("group", $("#group").checked ? "1" : "0"); renderList(); });
$("#filter").addEventListener("change", () => { store.set("filter", $("#filter").value); renderList(); });
// one folder choice for Details and Map
function setFolder(folder) {
  store.set("folder", folder);
  if ([...$("#folder").options].some((o) => o.value === folder)) $("#folder").value = folder;
  renderList();
}
$("#folder").addEventListener("change", () => {
  setFolder($("#folder").value);
  if (mapState.loaded) { renderMapFolders(); applyFilter(); renderMapList(); }
});
$("#tag-options").addEventListener("change", () => {
  store.set("tags", JSON.stringify([...$("#tag-options").querySelectorAll("input:checked")].map((c) => c.value)));
  renderTagPick();
  renderList();
});
$("#goto").addEventListener("change", () => { const id = Number($("#goto").value); if (id) openImage(id); });
$("#prev").addEventListener("click", () => step(-1));
$("#next").addEventListener("click", () => step(1));
document.addEventListener("keydown", (e) => {
  if (e.target.closest("input, textarea, select") || document.body.classList.contains("view-map")) return;
  if (e.key === "j") step(1);
  if (e.key === "k") step(-1);
  if (e.key === "g" && !e.ctrlKey && !e.metaKey && !e.altKey) foldTruth(!$("#truth-pane").classList.contains("folded"));
});

// ground-truth column folded to the right border (remembered per browser)
function foldTruth(folded) {
  $("main").classList.toggle("truth-folded", folded);
  $("#truth-pane").classList.toggle("folded", folded);
  const b = $("#truth-fold");
  b.textContent = folded ? "«" : "»";
  b.setAttribute("aria-expanded", String(!folded));
  b.title = folded ? "show the ground-truth column (g)" : "fold the column to the right (g)";
  store.set("truthFolded", folded ? "1" : "");
  if (state.size) drawOverlay();                // the photo got wider or narrower
}
$("#truth-fold").addEventListener("click", (e) => {
  e.stopPropagation();
  foldTruth(!$("#truth-pane").classList.contains("folded"));
});
$("#truth-pane").addEventListener("click", () => { if ($("#truth-pane").classList.contains("folded")) foldTruth(false); });
foldTruth(store.get("truthFolded", "") === "1");

$("#regroup").addEventListener("click", async () => {
  const b = $("#regroup");
  b.disabled = true;
  status("regrouping …");
  try {
    const r = await api("/api/regroup", {method: "POST", body: "{}"});
    await loadList(true);
    await loadReferencePoints();
    mapStale();
    if (state.current) await openImage(state.current);
    status(`regrouped: ${r.physical} physical plates (${r.confirmed} confirmed, ${r.single} single, ${r.conflict} conflict), ` +
           `${r.set_aside} readings set aside, ${r.links_changed} link(s) changed`);
  } catch (err) {
    status(err.message, true);
  } finally {
    b.disabled = false;
  }
});

// the server keeps the Python code it was started with: say so when the files changed
async function checkCode() {
  try {
    const {code_changed: files} = await api("/api/status");
    const w = $("#code-warning");
    w.hidden = !files.length;
    w.textContent = files.length ? "code changed since the server started: restart it, then run reparse-plates" : "";
    w.title = files.join(", ");
  } catch { /* server gone: the next request says so */ }
}
setInterval(checkCode, 60_000);
window.addEventListener("focus", checkCode);

(async () => {
  checkCode();
  try {
    await loadList();
    await loadReferencePoints();
    if (!reviewer()) status("enter your name as reviewer (top) to save rows");
  } catch (err) {
    status(err.message, true);
  }
})();
