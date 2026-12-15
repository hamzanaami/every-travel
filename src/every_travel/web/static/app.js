"use strict";

// Times arrive as ISO strings with the local offset of each station, e.g. 2027-01-15T07:16:00+01:00.
// The wall-clock part is shown as is (local time at that place), and durations come from
// Date.parse, which honours the offsets, so they are exact across time zones.

const $ = (id) => document.getElementById(id);
const LABEL_TEXT = { cheapest: "Cheapest", fastest: "Fastest", balanced: "Balanced" };
const MODE_TEXT = { train: "Train", bus: "Bus", flight: "Flight", ferry: "Ferry", ground_transfer: "Transfer" };

/** Build an element. Text goes through text nodes only, never innerHTML. */
function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") el.className = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) {
    if (c === null || c === undefined || c === false) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return el;
}

const localTime = (iso) => iso.slice(11, 16);
const localDate = (iso) => iso.slice(0, 10);
const minutesBetween = (a, b) => Math.round((Date.parse(b) - Date.parse(a)) / 60000);

function fmtDuration(min) {
  const hrs = Math.floor(min / 60), m = min % 60;
  return hrs ? `${hrs}h${m ? ` ${String(m).padStart(2, "0")}m` : ""}` : `${m}m`;
}

function fmtMoney(amount, currency) {
  try {
    return new Intl.NumberFormat(undefined, { style: "currency", currency, maximumFractionDigits: 2 }).format(Number(amount));
  } catch {
    return `${amount} ${currency}`;
  }
}

function dayOffset(iso, baseDate) {
  const days = Math.round((Date.parse(localDate(iso)) - Date.parse(baseDate)) / 86400000);
  return days ? h("span", { class: "day", title: `${days > 0 ? "+" : ""}${days} day` }, `${days > 0 ? "+" : ""}${days}`) : null;
}

let nodes = {};
const placeName = (id) => (nodes[id] ? nodes[id].name : id);

// -- form --------------------------------------------------------------------------------------

// City fields are free text with suggestions: the server resolves a code ("paris", "PAR") or the
// start of a name ("Bordea"). In demo mode the few places are listed up front; with real data,
// suggestions are fetched as you type.
let mode = "demo";

function fillList(input, places) {
  $(`${input.id}-list`).replaceChildren(
    ...places.map((p) => h("option", { value: p.code }, `${p.name} · ${p.nodes.length} station(s)/airport(s)`)));
}

async function fetchPlaces(q) {
  const res = await fetch(`/api/places${q ? `?q=${encodeURIComponent(q)}` : ""}`);
  if (!res.ok) throw new Error(`Could not load places (${res.status}).`);
  return res.json();
}

async function loadPlaces() {
  const health = await (await fetch("/api/health")).json();
  mode = health.mode || "demo";
  const [from, to] = health.defaults || ["", ""];
  $("origin").value = from;
  $("destination").value = to;
  if (mode === "demo") {
    const places = await fetchPlaces();
    for (const input of [$("origin"), $("destination")]) fillList(input, places);
    return;
  }
  for (const input of [$("origin"), $("destination")]) {
    let timer = null, last = "";
    input.addEventListener("input", () => {
      clearTimeout(timer);
      timer = setTimeout(async () => {
        const q = input.value.trim();
        if (q.length < 2 || q === last) return;
        last = q;
        try { fillList(input, await fetchPlaces(q)); } catch { /* suggestions are optional */ }
      }, 200);
    });
  }
}

function initForm() {
  const tomorrow = new Date(Date.now() + 86400000);
  const iso = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
  $("date").value = iso(tomorrow);
  $("date").min = iso(new Date());

  const pos = $("positioning");
  const showPos = () => { $("pos-out").textContent = Number(pos.value) ? fmtDuration(Number(pos.value)) : "none"; };
  pos.addEventListener("input", showPos);
  showPos();

  $("swap").addEventListener("click", () => {
    const o = $("origin").value;
    $("origin").value = $("destination").value;
    $("destination").value = o;
  });
  $("search").addEventListener("submit", (e) => { e.preventDefault(); runSearch(); });

  // Once a search has run, changing an option runs it again (the slider waits until released).
  let timer = null;
  const modeBoxes = [...document.querySelectorAll('input[name="mode"]')];
  for (const el of [...["positioning", "max-legs", "vot", "penalty"].map($), ...modeBoxes]) {
    el.addEventListener("change", () => {
      if (!searched) return;
      clearTimeout(timer);
      timer = setTimeout(runSearch, 300);
    });
  }
}

// -- search ------------------------------------------------------------------------------------

let inflight = null;
let searched = false;

async function runSearch() {
  const body = {
    origin: $("origin").value.trim(),
    destination: $("destination").value.trim(),
    date: $("date").value,
    max_positioning_minutes: Number($("positioning").value),
    max_legs: Number($("max-legs").value),
    modes: [...document.querySelectorAll('input[name="mode"]:checked')].map((el) => el.value),
    value_of_time_per_hour: $("vot").value || "0",
    self_transfer_penalty: $("penalty").value || "0",
  };
  if (!body.date) return setStatus("Pick a date.", true);
  if (!body.modes.length) return setStatus("Tick at least one way to travel (train, bus, flight or ferry).", true);
  if (body.origin.length < 2 || body.destination.length < 2) return setStatus("Type a city for From and To.", true);
  if (body.origin.toLowerCase() === body.destination.toLowerCase()) return setStatus("Origin and destination must differ.", true);

  searched = true;
  const url = new URL(location.href);
  url.search = new URLSearchParams({ from: body.origin, to: body.destination, date: body.date }).toString();
  history.replaceState(null, "", url);

  inflight?.abort();
  inflight = new AbortController();
  $("go").disabled = true;
  setStatus("Searching trains, buses and flights…");
  try {
    const res = await fetch("/api/search", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
      signal: inflight.signal,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(errorText(data, res.status));
    // Show and share the resolved city codes ("Bordea" -> "bordeaux").
    $("origin").value = data.request.origin;
    $("destination").value = data.request.destination;
    url.search = new URLSearchParams({ from: data.request.origin, to: data.request.destination, date: body.date }).toString();
    history.replaceState(null, "", url);
    render(data);
  } catch (err) {
    if (err.name === "AbortError") return;
    $("results").replaceChildren();
    $("meta").hidden = true;
    setStatus(err.message || "Search failed.", true);
  } finally {
    $("go").disabled = false;
  }
}

function errorText(data, status) {
  if (typeof data.detail === "string") return data.detail;
  if (Array.isArray(data.detail)) return data.detail.map((d) => `${(d.loc || []).slice(1).join(".")}: ${d.msg}`).join("; ");
  return `Search failed (${status}).`;
}

function setStatus(text, isError = false) {
  const s = $("status");
  s.textContent = text;
  s.classList.toggle("error", isError);
}

// -- rendering ---------------------------------------------------------------------------------

function render(data) {
  nodes = data.nodes || {};
  const notes = $("notes");
  notes.replaceChildren(...data.notes.map((n) => h("div", { class: "note" }, n)));
  notes.hidden = data.notes.length === 0;

  const results = $("results");
  const children = [];
  const nearby = data.nearby_dates || [];
  // With date suggestions, the buttons below say it better than the text warnings.
  const warnings = nearby.length ? data.warnings.filter((w) => !w.startsWith("Nearest days") && !w.startsWith("No route")) : data.warnings;
  if (warnings.length) {
    children.push(h("ul", { class: "warnings result-warnings" }, warnings.map((w) => h("li", {}, w))));
  }
  if (!data.options.length && nearby.length) {
    const day = (iso) => new Date(`${iso}T12:00:00`).toLocaleDateString(undefined, { weekday: "short", day: "numeric", month: "short" });
    children.push(h("div", { class: "card empty" },
      h("p", {}, `No route on ${day(data.request.date)}. The nearest days with a route:`),
      h("div", { class: "nearby" }, nearby.map((iso) => {
        const b = h("button", { type: "button", class: "nearby-day" }, day(iso));
        b.addEventListener("click", () => { $("date").value = iso; runSearch(); });
        return b;
      }))));
  } else if (!data.options.length) {
    children.push(h("div", { class: "card empty" }, "No route found, even on the days around it. Try a longer hub radius in Options, or another date."));
  }
  data.options.forEach((opt, i) => children.push(renderOption(opt, data.request.date, i)));
  results.replaceChildren(...children);

  const s = data.stats;
  const n = data.options.length;
  setStatus(n ? `${n} option${n === 1 ? "" : "s"} worth considering, out of ${s.routes_considered} routes that connect.` : "");
  renderMeta(data);
}

function renderOption(opt, baseDate, index) {
  const first = opt.legs[0];
  const last = opt.legs[opt.legs.length - 1];
  const route = [first.origin, ...opt.legs.map((l) => l.destination)];

  const badges = opt.labels.length
    ? h("div", { class: "badges" }, opt.labels.map((l) => h("span", { class: `badge ${l}` }, LABEL_TEXT[l] || l)))
    : null;

  const risk = opt.self_transfers
    ? h("div", { class: "risk" }, h("strong", {}, `${opt.self_transfers} self-transfer${opt.self_transfers > 1 ? "s" : ""}`),
        ` · ${opt.tickets} separate tickets`)
    : h("div", { class: "risk" }, opt.tickets === 1 ? "One ticket, connections protected" : `${opt.tickets} tickets`);

  const top = h("div", { class: "opt-top" },
    h("div", { class: "price" }, opt.has_estimated_fares ? h("small", { title: "Includes estimated fares" }, "≈") : null,
      fmtMoney(opt.price, opt.currency)),
    h("div", { class: "times" },
      h("span", { class: "t" }, localTime(opt.depart)), dayOffset(opt.depart, baseDate),
      " → ",
      h("span", { class: "t" }, localTime(opt.arrive)), dayOffset(opt.arrive, baseDate),
      h("div", { class: "d" }, `${fmtDuration(opt.duration_minutes)} · ${placeName(first.origin)} → ${placeName(last.destination)}`)),
    h("div", { class: "modes", "aria-label": "Modes" }, opt.legs.map((l) => h("span", { class: `pill ${l.mode}` }, MODE_TEXT[l.mode] || l.mode))),
  );

  const via = route.slice(1, -1).map(placeName);
  const nWarn = opt.warnings.length;
  const details = h("details", { open: index === 0 && opt.legs.length > 1 ? true : null },
    h("summary", {}, via.length ? `Itinerary via ${via.join(", ")}` : "Itinerary (direct)",
      nWarn ? h("span", { class: "warn-count" }, ` · ${nWarn} warning${nWarn > 1 ? "s" : ""}`) : null),
    renderTimeline(opt, baseDate),
    nWarn ? h("ul", { class: "warnings" }, opt.warnings.map((w) => h("li", {}, w))) : null);

  return h("article", { class: `card option${opt.labels.includes("balanced") ? " headline" : ""}` },
    badges, top, risk, details);
}

function renderTimeline(opt, baseDate) {
  const items = [];
  opt.legs.forEach((leg, i) => {
    items.push(h("li", { class: "stop" },
      h("div", { class: "time" }, localTime(leg.depart), dayOffset(leg.depart, baseDate)),
      h("div", { class: "dot" }),
      h("div", { class: "place" }, placeName(leg.origin),
        h("div", { class: "ride" },
          h("span", { class: `pill ${leg.mode}` }, MODE_TEXT[leg.mode] || leg.mode),
          `${leg.carrier} · ${fmtDuration(minutesBetween(leg.depart, leg.arrive))}`,
          leg.ticket_legs > 1 && leg.ticket_seq > 0
            ? h("span", { class: "est" }, "same ticket")
            : h("span", {}, "· ", fmtMoney(leg.price, leg.currency), leg.fare_is_estimate ? h("span", { class: "est" }, " (estimate)") : null)),
        renderChange(opt.connections[i], leg.arrive, baseDate))));
  });
  const last = opt.legs[opt.legs.length - 1];
  items.push(h("li", { class: "stop" },
    h("div", { class: "time" }, localTime(last.arrive), dayOffset(last.arrive, baseDate)),
    h("div", { class: "dot" }),
    h("div", { class: "place" }, placeName(last.destination))));
  return h("ol", { class: "timeline" }, items);
}

function renderChange(conn, arrive, baseDate) {
  if (!conn) return null;
  // Arrive at conn.at_node, wait conn.gap_minutes, then board the next leg there.
  const self = conn.kind === "self_transfer";
  const text = self
    ? ` · change ${fmtDuration(conn.gap_minutes)} on separate tickets (minimum ${fmtDuration(conn.required_minutes)})${conn.tight ? ", tight" : ""}`
    : ` · change ${fmtDuration(conn.gap_minutes)}, same ticket (protected)`;
  return h("div", { class: `change${self ? " self" : ""}${conn.tight ? " tight" : ""}` },
    "Arrive ", h("strong", {}, localTime(arrive)), dayOffset(arrive, baseDate), text);
}

function renderMeta(data) {
  const s = data.stats;
  const meta = $("meta");
  const hubs = s.candidate_nodes.map(placeName).join(", ") || "none";
  meta.replaceChildren(
    h("div", {}, `Alternative hubs tried: ${hubs}. ${s.connections_rejected} connection(s) rejected as too short.`),
    h("div", {}, data.providers.map((p) => `${p.provider}: ${p.queries} queries, ${p.cache_hits} from cache`).join(" · ")),
  );
  meta.hidden = false;
}

// -- start -------------------------------------------------------------------------------------

/** A link like /?from=PAR&to=CAS&date=2027-01-15 fills the form and runs the search. */
function applyUrl() {
  const q = new URLSearchParams(location.search);
  if (q.get("from")) $("origin").value = q.get("from").slice(0, 80);
  if (q.get("to")) $("destination").value = q.get("to").slice(0, 80);
  if (/^\d{4}-\d{2}-\d{2}$/.test(q.get("date") || "")) $("date").value = q.get("date");
  if (q.has("from") || q.has("to") || q.has("date")) runSearch();
}

initForm();
loadPlaces()
  .then(applyUrl)
  .catch((err) => setStatus(err.message, true));
