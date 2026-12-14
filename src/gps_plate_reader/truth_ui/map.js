"use strict";
// Map view: every physical plate at its estimated position (export.results via /api/map).
// Uses $, api, esc, fmt, status, store, openImage and editPlate from app.js.

const COLORS = {confirmed: "#2e7d4f", single: "#b26b00", conflict: "#b3261e", none: "#6b6b66"};
const AGREES_M = 30;                     // a reading this close to the estimate agrees with it

const mapState = {
  map: null, plates: [], byId: new Map(), markers: new Map(), selected: null,
  extra: null,                           // layer: readings, waypoint and official position of the selected plate
  loaded: false, stale: false, fitted: false,
};

// ---------------------------------------------------------------- switching views

function setView(view) {
  const map = view === "map";
  if (map && !window.L) { status("the map library could not be loaded (no internet?)", true); view = "details"; }
  document.body.classList.toggle("view-map", view === "map");
  $("#map-view").hidden = view !== "map";
  document.querySelectorAll("#views button").forEach((b) => b.classList.toggle("active", b.dataset.view === view));
  store.set("view", view);
  if (view === "map") showMap();
  else applySplit();                       // the photo may have been laid out while hidden
}

$("#views").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-view]");
  if (b) setView(b.dataset.view);
});
document.addEventListener("keydown", (e) => {
  if (e.target.closest("input, textarea, select") || e.ctrlKey || e.metaKey || e.altKey) return;
  if (e.key === "m") setView(document.body.classList.contains("view-map") ? "details" : "map");
});

const inMapView = () => document.body.classList.contains("view-map");

// from the details view (map buttons next to a physical plate)
function showOnMap(rpId) {
  setView("map");
  if (mapState.loaded && !mapState.stale) selectPlate_(rpId, true);
  else mapState.pending = rpId;
}

// from the map: the details view with this image, grouped under the plate
function showImage(imageId, rpId) {
  setView("details");
  openImage(imageId, rpId ?? undefined);
}

// the plates changed (regroup, edited by hand): reload when the map is shown next
function mapStale() {
  mapState.stale = true;
  if (inMapView()) showMap();
}

// ---------------------------------------------------------------- map and data

function initMap() {
  const m = L.map("map", {zoomControl: true, preferCanvas: false}).setView([51.2, 10.4], 6);
  L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
    maxZoom: 19, attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>',
  }).addTo(m);
  L.control.scale({imperial: false}).addTo(m);
  mapState.extra = L.layerGroup().addTo(m);
  m.on("popupclose", (e) => {
    if (e.popup._source?.options.rpId === mapState.selected) clearSelection();
  });
  mapState.map = m;
}

async function showMap() {
  if (!mapState.map) initMap();
  mapState.map.invalidateSize();
  if (mapState.loaded && !mapState.stale) return mapStatus();
  try {
    status("loading the map …");
    const {plates} = await api("/api/map");
    mapState.plates = plates;
    mapState.byId = new Map(plates.map((p) => [p.reference_point_id, p]));
    mapState.loaded = true;
    mapState.stale = false;
    drawMarkers();
    renderMapList();
    if (!mapState.fitted) {
      const pts = plates.map(placeOf).filter(Boolean).map((x) => x.at);
      if (pts.length) mapState.map.fitBounds(pts, {padding: [30, 30]});
      mapState.fitted = true;
    }
    const sel = mapState.pending ?? mapState.selected;
    mapState.pending = null;
    if (sel && mapState.byId.has(sel)) selectPlate_(sel, mapState.selected !== sel);
    mapStatus();
  } catch (err) {
    status(err.message, true);
  }
}

// where a plate is drawn: its estimate from the photos; without one (no photos yet) its
// official position, else the cache waypoint of a listed station
function placeOf(p) {
  if (p.lat != null) return {at: [p.lat, p.lon], by: "estimate"};
  if (p.official_lat != null) return {at: [p.official_lat, p.official_lon], by: "official position"};
  if (p.wp_lat != null) return {at: [p.wp_lat, p.wp_lon], by: "cache waypoint"};
  return null;
}

function drawMarkers() {
  for (const mk of mapState.markers.values()) mk.remove();
  mapState.markers.clear();
  for (const p of mapState.plates) {
    const place = placeOf(p);
    if (!place) continue;
    const listed = p.origin === "listing";
    const mk = L.circleMarker(place.at, {
      rpId: p.reference_point_id, radius: listed ? 8 : 7, weight: listed ? 3 : 1.5,
      color: listed ? "#1d1d1b" : "#ffffff", fillColor: COLORS[p.est_status] ?? COLORS.none, fillOpacity: .9,
    });
    mk.bindTooltip(esc(p.name), {direction: "top", offset: [0, -6]});
    mk.bindPopup(() => popupHtml(p), {maxWidth: 360});
    mk.on("click", () => selectPlate_(p.reference_point_id, false));
    mapState.markers.set(p.reference_point_id, mk);
  }
  applyFilter();
}

// ---------------------------------------------------------------- list and filter

function shownStatuses() {
  return [...document.querySelectorAll("#map-filters input[type=checkbox]")].filter((c) => c.checked).map((c) => c.value);
}

function matches(p) {
  const q = $("#map-search").value.trim().toLowerCase();
  if (!shownStatuses().includes(p.est_status ?? "none")) return false;
  // the folder in the header (shared with Details): a plate is in the folders its photos lie in,
  // a plate without photos only under "all"
  const folder = $("#folder").value;
  if (folder && !p.folders.includes(folder)) return false;
  return !q || [p.name, p.city, p.state, p.official_name, p.waypoint].some((s) => s && s.toLowerCase().includes(q));
}

// the count of what the filters show, kept up to date with them
function mapStatus() {
  const shown = mapState.plates.filter(matches).length, all = mapState.plates.length;
  status(shown === all ? `${all} physical plates on the map` : `${shown} of ${all} physical plates on the map`);
}

function applyFilter() {
  for (const p of mapState.plates) {
    const mk = mapState.markers.get(p.reference_point_id);
    if (!mk) continue;
    if (matches(p)) mk.addTo(mapState.map);
    else mk.remove();
  }
  const st = shownStatuses(), folder = $("#folder").value;
  const params = new URLSearchParams();
  if (st.length !== 4) params.set("status", st.join(","));
  if (folder) params.set("folder", folder);
  const qs = params.toString() ? `?${params}` : "";
  $("#export-csv").href = `/api/export.csv${qs}`;
  $("#export-gpx").href = `/api/export.gpx${qs}`;
  if (inMapView()) mapStatus();
}

function renderMapList() {
  const rows = mapState.plates.filter(matches);
  const count = (s) => mapState.plates.filter((p) => p.est_status === s).length;
  $("#map-summary").textContent = `${rows.length} of ${mapState.plates.length} physical plates · ` +
    `${count("confirmed")} confirmed, ${count("single")} single, ${count("conflict")} conflict · ` +
    `${mapState.plates.filter((p) => p.origin === "listing").length} listed in the cache`;
  $("#map-list tbody").innerHTML = rows.map((p) => `
    <tr data-rp="${p.reference_point_id}" class="${p.reference_point_id === mapState.selected ? "current" : ""}">
      <td>${esc(p.name)}<div class="sub">${p.origin === "listing" ? `listed${p.waypoint ? ` · ${esc(p.waypoint)}` : ""}` : "discovered"}${p.state ? ` · ${esc(p.state)}` : ""}</div></td>
      <td class="s-${esc(p.est_status ?? "none")}">${esc(p.est_status ?? "no position")}</td>
      <td>${p.photos ?? 0}${p.supporting_photos != null && p.supporting_photos !== p.photos ? ` (${p.supporting_photos})` : ""}${p.matched_photos ? ` <span class="sub" title="recognised by image matching">+${p.matched_photos}</span>` : ""}</td>
      <td>${p.reviewed ? `${p.reviewed} ✓` : ""}</td>
    </tr>`).join("");
}

$("#map-filters").addEventListener("input", () => { applyFilter(); renderMapList(); });
$("#map-new-plate").addEventListener("click", () => createPlate({}, async (rp) => {
  await showMap();
  selectPlate_(rp.reference_point_id, false);
}));
$("#map-list tbody").addEventListener("click", (e) => {
  const tr = e.target.closest("tr[data-rp]");
  if (tr) selectPlate_(Number(tr.dataset.rp), true);
});

// ---------------------------------------------------------------- a selected plate

// metres between two points (haversine)
function distance(lat1, lon1, lat2, lon2) {
  const rad = Math.PI / 180, dlat = (lat2 - lat1) * rad, dlon = (lon2 - lon1) * rad;
  const a = Math.sin(dlat / 2) ** 2 + Math.cos(lat1 * rad) * Math.cos(lat2 * rad) * Math.sin(dlon / 2) ** 2;
  return 2 * 6371008.8 * Math.asin(Math.sqrt(a));
}

const km = (m) => (m == null ? "" : m < 1000 ? `${m.toFixed(m < 10 ? 1 : 0)} m` : `${(m / 1000).toFixed(1)} km`);

function popupHtml(p) {
  const lines = [
    `<h4>${esc(p.name)}</h4>`,
    `<div><b class="s-${esc(p.est_status)}" style="color:${COLORS[p.est_status] ?? COLORS.none}">${esc(p.est_status ?? "no estimate")}</b> · ` +
      `${p.origin === "listing" ? "listed in the cache" : "discovered"}${p.state ? ` · ${esc(p.state)}` : ""}</div>`,
    p.lat != null ? `<div>${fmt(p.lat, 7)}, ${fmt(p.lon, 7)}${p.est_format ? ` (${esc(p.est_format)})` : ""}</div>` : "",
    p.est_source_text ? `<div class="src">${esc(p.est_source_text)}</div>` : "",
    `<div>${p.photos ?? 0} photo(s), ${p.supporting_photos ?? 0} agreeing${p.reviewed ? ` · ground truth in ${p.reviewed}` : ""}</div>`,
    p.waypoint ? `<div>cache waypoint ${esc(p.waypoint)}${p.waypoint_m != null ? `: ${km(p.waypoint_m)} away` : ""}</div>` : "",
    p.official_m != null ? `<div>official position: ${km(p.official_m)} away</div>` : "",
    p.image_ids.length ? `<div>images: ${p.image_ids.map((id) => `<button type="button" data-image="${id}" data-rp="${p.reference_point_id}">${id}</button>`).join("")}</div>` : "",
    p.matched_photos ? `<details><summary>${p.matched_photos} more photo(s) recognised by image matching</summary>${p.matched_image_ids.map((id) => `<button type="button" data-image="${id}" data-rp="${p.reference_point_id}">${id}</button>`).join("")}</details>` : "",
    p.lat == null && placeOf(p) ? `<div class="muted">no position from photos yet: shown at its ${placeOf(p).by}</div>` : "",
    placeOf(p) ? `<div>${mapLinks(...placeOf(p).at, p.name)}</div>` : "",
    p.qr_codes?.length ? `<div>QR: ${p.qr_codes.map(qrLink).join(" · ")}</div>` : "",
    `<div style="margin-top:4px"><button type="button" data-edit="${p.reference_point_id}">edit plate</button></div>`,
  ];
  return lines.join("");
}

$("#map").addEventListener("click", (e) => {
  const img = e.target.closest("button[data-image]");
  if (img) return showImage(Number(img.dataset.image), Number(img.dataset.rp));
  const ed = e.target.closest("button[data-edit]");
  if (ed) editPlate(Number(ed.dataset.edit));
});

function clearSelection() {
  mapState.selected = null;
  mapState.extra.clearLayers();
  document.querySelectorAll("#map-list tr.current").forEach((tr) => tr.classList.remove("current"));
}

async function selectPlate_(rpId, pan) {
  const p = mapState.byId.get(rpId);
  if (!p) return;
  mapState.selected = rpId;
  document.querySelectorAll("#map-list tr").forEach((tr) => tr.classList.toggle("current", Number(tr.dataset.rp) === rpId));
  $(`#map-list tr[data-rp="${rpId}"]`)?.scrollIntoView({block: "nearest"});
  const mk = mapState.markers.get(rpId);
  if (mk && !mapState.map.hasLayer(mk)) mk.addTo(mapState.map);   // filtered out, but asked for
  const place = placeOf(p);
  if (pan && place) mapState.map.setView(place.at, Math.max(mapState.map.getZoom(), 15));
  if (mk && !mk.isPopupOpen()) mk.openPopup();
  mapState.extra.clearLayers();
  if (!place) {                           // no marker: its popup at the middle of the map
    L.popup({maxWidth: 360}).setLatLng(mapState.map.getCenter()).setContent(popupHtml(p)).openOn(mapState.map);
    return;
  }
  const here = place.at;
  const line = (to, color) => L.polyline([here, to], {color, weight: 1.5, dashArray: "4 4", interactive: false}).addTo(mapState.extra);
  if (p.wp_lat != null) {
    if (p.waypoint_m > 2) line([p.wp_lat, p.wp_lon], "#777");
    L.circleMarker([p.wp_lat, p.wp_lon], {radius: 4, weight: 1, color: "#333", fillColor: "#777", fillOpacity: 1})
      .bindTooltip(`cache waypoint ${esc(p.waypoint)}${p.waypoint_m != null ? ` (${km(p.waypoint_m)})` : ""}`).addTo(mapState.extra);
  }
  if (p.official_lat != null) {
    if (place.by !== "official position") line([p.official_lat, p.official_lon], "#7b3fb3");
    L.circleMarker([p.official_lat, p.official_lon], {radius: 4, weight: 1, color: "#333", fillColor: "#7b3fb3", fillOpacity: 1})
      .bindTooltip(`official position${p.official_m != null ? ` (${km(p.official_m)})` : ""}`).addTo(mapState.extra);
  }
  try {
    const rs = await api(`/api/map/${rpId}/readings`);
    if (mapState.selected !== rpId) return;
    // a photo with ground truth: where the reviewer's reading puts the plate (one point per
    // photo); the model's readings of it then only show what it misread, without a line
    const reviewed = new Map(rs.filter((r) => r.truth_lat != null).map((r) => [r.image_id, r]));
    for (const r of reviewed.values()) {
      const agrees = r.truth_m != null && r.truth_m <= AGREES_M;
      if (!agrees) line([r.truth_lat, r.truth_lon], "#15803d");
      L.circleMarker([r.truth_lat, r.truth_lon], {radius: 4, weight: 1.5, color: "#15803d", fillColor: "#15803d", fillOpacity: agrees ? .8 : 0})
        .bindTooltip(`image ${r.image_id} · ground truth<br>${km(r.truth_m)} from the estimate`)
        .on("click", () => showImage(r.image_id, rpId))
        .addTo(mapState.extra);
    }
    for (const r of rs) {
      const agrees = r.estimate_m != null && r.estimate_m <= AGREES_M;
      if (r.truth_lat != null) {
        if (agrees) continue;                 // the ground-truth point stands for it
        const off = distance(r.lat, r.lon, r.truth_lat, r.truth_lon);
        L.circleMarker([r.lat, r.lon], {radius: 3, weight: 1, color: "#888", fillOpacity: 0, dashArray: "2 2"})
          .bindTooltip(`image ${r.image_id} · ${esc(r.format)} · ${esc(r.source_text)}<br>model misread: ` +
                       `${km(off)} from the ground truth of this photo`)
          .on("click", () => showImage(r.image_id, rpId))
          .addTo(mapState.extra);
        continue;
      }
      if (!agrees) line([r.lat, r.lon], "#2f6fb3");
      L.circleMarker([r.lat, r.lon], {radius: 4, weight: 1.5, color: "#2f6fb3", fillColor: "#2f6fb3", fillOpacity: agrees ? .8 : 0})
        .bindTooltip(`image ${r.image_id} · ${esc(r.format)} · ${esc(r.source_text)}<br>${km(r.estimate_m)} from the estimate` +
                     `${r.repair ? `<br>repair: ${esc(r.repair)}` : ""}`)
        .on("click", () => showImage(r.image_id, rpId))
        .addTo(mapState.extra);
    }
    const photos = await api(`/api/map/${rpId}/photos`);
    if (mapState.selected !== rpId) return;
    for (const ph of photos) {
      line([ph.lat, ph.lon], "#c2410c");
      L.circleMarker([ph.lat, ph.lon], {radius: 4, weight: 1.5, color: "#c2410c", fillColor: "#c2410c", fillOpacity: .8})
        .bindTooltip(`photo position (GPS) of image ${ph.image_id}${ph.accuracy_m != null ? ` ±${Math.round(ph.accuracy_m)} m` : ""}` +
                     `${ph.distance_m != null ? `<br>${km(ph.distance_m)} from the plate` : ""}${ph.taken_at ? `<br>taken ${esc(ph.taken_at.replace("T", " "))}` : ""}`)
        .on("click", () => showImage(ph.image_id, rpId))
        .addTo(mapState.extra);
    }
  } catch (err) {
    status(err.message, true);
  }
}

setView(store.get("view", "details"));
