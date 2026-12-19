/*
 * The Glow Statistics page in Home Assistant's sidebar.
 *
 * Overview: the last 30 days' energy cost, a card per meter, and the connection to Hildebrand Glow
 * (the connection itself, the meters' freshness and an activity log). Settings, for administrators:
 * every setting of the integration (its Configure dialog only links here), tariff overrides, a
 * re-import and the Bright login.
 *
 * The Overview and its "Connection to Hildebrand Glow" section follow the Overview page and its
 * "Link to Bright" section of david40i9's ha-glow-dcc integration (https://github.com/david40i9/ha-glow-dcc). Thank you!
 *
 * A plain web component without dependencies. The server works out the figures
 * (glow_statistics/overview); today's values and prices come straight from the sensors.
 */

const DOMAIN = "glow_statistics";
const LOG_ROWS = 50; // activity lines shown before "Show all"
const PERMISSION_WARN_DAYS = 30;
const REFRESH_MS = 60000;
const BUSY_REFRESH_MS = 10000;

const METERS = {
  electricity: { icon: "mdi:transmission-tower-import", glyph: "↓", color: "var(--energy-grid-consumption-color, #488fc2)" },
  export: { icon: "mdi:transmission-tower-export", glyph: "↑", color: "var(--energy-grid-return-color, #8353d1)" },
  gas: { icon: "mdi:fire", glyph: "▲", color: "var(--energy-gas-color, #8e021b)" },
};
const ORDER = { electricity: 0, gas: 1, export: 2 };
const FUEL_NAMES = { electricity: "Electricity", gas: "Gas", export: "Export" }; // tariff override fuels
const PERIOD_DAYS = 30; // the Overview's totals cover the 30 full UK days up to yesterday
const CHIP_MARK = { good: "✓", warning: "!", error: "×", info: "i" };
const STATE_CHIP = {
  arriving: ["good", "Arriving"],
  failed: ["warning", "Last check failed"],
  quiet: ["warning", "No new data"],
  waiting: ["info", "Waiting for the first import"],
};

// ------------------------------------------------------------------ helpers

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value === undefined || value === null || value === false) continue;
    if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key === "class") node.className = value;
    else if (key === "value") node.value = value;
    else if (key === "checked") node.checked = Boolean(value);
    else node.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children.flat()) {
    if (child === undefined || child === null || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

function chip(level, text) {
  return el("span", { class: `chip ${level}` }, el("b", { "aria-hidden": "true" }, CHIP_MARK[level] || "i"), text);
}

function num(stateObj) {
  if (!stateObj || ["unknown", "unavailable", ""].includes(stateObj.state)) return null;
  const value = Number(stateObj.state);
  return Number.isFinite(value) ? value : null;
}

function parseDate(iso) {
  return iso ? new Date(iso) : null;
}

const MAX_TIME_RATES = 6; // time bands per override, as the integration allows
const HALF_HOURS = Array.from({ length: 48 }, (_, k) => `${String(Math.floor(k / 2)).padStart(2, "0")}:${k % 2 ? "30" : "00"}`);

function timeSelect(cls, value) {
  return el("select", { class: cls, "aria-label": cls === "band-from" ? "Band starts at" : "Band ends at" },
    HALF_HOURS.map((t) => el("option", { value: t, selected: t === value }, t)));
}

/** "London (C)", from the regions the integration sends with the settings. */
function regionName(settings, letter) {
  const name = settings.octopus && settings.octopus.regions ? settings.octopus.regions[letter] : null;
  return name ? `${name} (${letter})` : `region ${letter}`;
}

/** "8.50p 00:00–06:00, 15.00p 13:00–16:00". */
function timeRatesText(f, bands) {
  return bands.map((b) => `${f.pence(Number(b.unit_rate))} ${b.from}–${b.to}`).join(", ");
}

/** A calendar day ("2026-12-18") as a time on that day in any UK-ish time zone, for Fmt.day. */
function dayDate(isoDay) {
  return new Date(`${isoDay}T12:00:00Z`);
}

class Fmt {
  constructor(hass) {
    this.lang = (hass.locale && hass.locale.language) || hass.language || "en-GB";
    this.tz = (hass.config && hass.config.time_zone) || undefined;
    const opts = (o) => ({ timeZone: this.tz, ...o });
    this._key = new Intl.DateTimeFormat("en-CA", opts({ year: "numeric", month: "2-digit", day: "2-digit" }));
    this._clock = new Intl.DateTimeFormat(this.lang, opts({ hour: "2-digit", minute: "2-digit", hourCycle: "h23" }));
    this._day = new Intl.DateTimeFormat(this.lang, opts({ day: "numeric", month: "short" }));
    this._dayYear = new Intl.DateTimeFormat(this.lang, opts({ day: "numeric", month: "short", year: "numeric" }));
    this._gbp = new Intl.NumberFormat(this.lang, { style: "currency", currency: "GBP" });
  }

  dayKey(date) { return this._key.format(date); }
  clock(date) { return this._clock.format(date); }

  day(date) {
    const thisYear = this.dayKey(new Date()).slice(0, 4);
    return this.dayKey(date).startsWith(thisYear) ? this._day.format(date) : this._dayYear.format(date);
  }

  date(date) { return this._dayYear.format(date); }

  /** "13:00 today", "13:00 yesterday", "13:00 on 4 Dec". */
  when(date) {
    const key = this.dayKey(date);
    const today = this.dayKey(new Date());
    const yesterday = this.dayKey(new Date(Date.now() - 864e5));
    const tomorrow = this.dayKey(new Date(Date.now() + 864e5));
    const label = key === today ? "today" : key === yesterday ? "yesterday" : key === tomorrow ? "tomorrow" : `on ${this.day(date)}`;
    return `${this.clock(date)} ${label}`;
  }

  /** "just now", "4 min ago", "6 h ago", "3 days ago", "in 26 min". */
  ago(date) {
    const diff = Date.now() - date.getTime();
    const future = diff < 0;
    const minutes = Math.round(Math.abs(diff) / 60000);
    let text;
    if (minutes < 1) return future ? "in under a minute" : "just now";
    if (minutes < 60) text = `${minutes} min`;
    else if (minutes < 48 * 60) text = `${Math.round(minutes / 60)} h`;
    else text = `${Math.round(minutes / 1440)} days`;
    return future ? `in ${text}` : `${text} ago`;
  }

  kwh(value) {
    if (value === null || value === undefined) return "—";
    const size = Math.abs(value);
    const digits = size < 10 ? 2 : size < 100 ? 1 : 0;
    return `${value.toLocaleString(this.lang, { minimumFractionDigits: digits, maximumFractionDigits: digits })} kWh`;
  }

  gbp(value) { return value === null || value === undefined ? "—" : this._gbp.format(value); }

  pence(value) {
    if (value === null || value === undefined) return "—";
    return `${value.toLocaleString(this.lang, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}p`;
  }
}

// -------------------------------------------------------------------- panel

class GlowStatisticsPanel extends HTMLElement {
  constructor() {
    super();
    this._tab = "overview";
    this._overview = null;
    this._settings = null;
    this._flash = null; // the outcome of the last save, shown in the card that saved
    this._logOpen = false;
    this._logAll = false;
    this._signature = "";
    this._narrow = false;
    this.attachShadow({ mode: "open" }).innerHTML = `<style>${STYLE}</style>
      <header class="toolbar"><ha-menu-button></ha-menu-button><h1>Glow Statistics</h1></header>
      <nav class="tabs" role="tablist" aria-label="Glow Statistics"></nav>
      <main class="content"><p class="message">Loading…</p></main>`;
  }

  set hass(hass) {
    const first = !this._hass;
    this._hass = hass;
    const menu = this.shadowRoot.querySelector("ha-menu-button");
    if (menu) { menu.hass = hass; menu.narrow = this._narrow; }
    if (first) {
      this._fmt = new Fmt(hass);
      this._renderTabs();
      this._loadOverview();
      this._schedule();
      return;
    }
    // Today's figures and prices are sensors: redraw when one of them changes.
    if (this._tab === "overview" && this._overview && this._overview.loaded) {
      const signature = this._entitySignature();
      if (signature !== this._signature) this._renderOverview();
    }
  }

  set narrow(narrow) {
    this._narrow = narrow;
    const menu = this.shadowRoot.querySelector("ha-menu-button");
    if (menu) menu.narrow = narrow;
  }

  set panel(_panel) {}

  connectedCallback() { if (this._hass) this._schedule(); }

  disconnectedCallback() { clearTimeout(this._timer); }

  _schedule() {
    clearTimeout(this._timer);
    const busy = this._overview && (!this._overview.loaded || (this._overview.connection && this._overview.connection.busy));
    this._timer = setTimeout(async () => {
      if (this._tab === "overview" && document.visibilityState !== "hidden") await this._loadOverview();
      this._schedule();
    }, busy ? BUSY_REFRESH_MS : REFRESH_MS);
  }

  get _isAdmin() { return Boolean(this._hass.user && this._hass.user.is_admin); }

  _renderTabs() {
    const tabs = [["overview", "Overview"]];
    if (this._isAdmin) tabs.push(["settings", "Settings"]);
    const nav = this.shadowRoot.querySelector(".tabs");
    nav.replaceChildren(...tabs.map(([id, label]) => el("button", {
      type: "button", role: "tab", "aria-selected": String(id === this._tab),
      onclick: () => this._select(id),
    }, label)));
  }

  _select(tab) {
    this._tab = tab;
    this._renderTabs();
    if (tab === "overview") this._loadOverview();
    else this._loadSettings();
  }

  _content(...children) {
    this.shadowRoot.querySelector(".content").replaceChildren(...children);
  }

  _message(text, ...extra) {
    this._content(el("div", { class: "message" }, el("p", {}, text), ...extra));
  }

  // ------------------------------------------------------------- overview

  async _loadOverview() {
    try {
      this._overview = await this._hass.callWS({ type: `${DOMAIN}/overview` });
    } catch (err) {
      if (this._tab === "overview") this._message(`The Glow Statistics page could not load its data: ${err && err.message ? err.message : err}`);
      return;
    }
    if (this._tab === "overview") this._renderOverview();
  }

  _entitySignature() {
    const states = this._hass.states;
    return (this._overview.meters || [])
      .flatMap((m) => Object.values(m.entities || {}))
      .map((id) => `${id}=${states[id] ? states[id].state : ""}`)
      .join("|");
  }

  _state(meter, kind) {
    const id = meter.entities && meter.entities[kind];
    return id ? this._hass.states[id] : undefined;
  }

  _renderOverview() {
    const data = this._overview;
    if (!data.loaded) {
      this._signature = "";
      this._message(this._notLoadedText(data), this._isAdmin && data.state ? el("button", {
        type: "button", class: "secondary", onclick: () => this._select("settings"),
      }, "Open Settings") : null);
      return;
    }
    this._signature = this._entitySignature();
    const view = el("div", { class: "stack" });
    const hero = this._hero(data.meters);
    if (hero) view.append(hero);
    if (!data.meters.length) {
      view.append(el("p", { class: "message" }, "This Glow account has no electricity or gas meters to show."));
    } else {
      view.append(el("div", { class: "meters" }, data.meters.map((meter) => this._meterCard(meter))));
    }
    view.append(this._connection(data));
    this._content(view);
  }

  _notLoadedText(data) {
    const reason = data.reason ? ` (${data.reason})` : "";
    switch (data.state) {
      case null:
      case undefined:
        return "Glow Statistics is not set up. Add it under Settings → Devices & services.";
      case "setup_retry":
        return `Glow Statistics can't reach Glow right now${reason}. Home Assistant keeps trying by itself.`;
      case "setup_error":
        return this._isAdmin
          ? `Glow Statistics couldn't start${reason}. If Bright rejected the login, enter it again under Bright login in Settings.`
          : `Glow Statistics couldn't start${reason}. An administrator can fix it in Settings on this page.`;
      case "not_loaded":
        return "Glow Statistics is restarting or turned off. This page updates by itself.";
      default:
        return "Glow Statistics is starting…";
    }
  }

  /**
   * The energy cost of the last 30 full UK days (to yesterday), then each meter's share. Export is
   * money earned once an export override prices it, and only kWh sold until then.
   */
  _hero(meters) {
    const f = this._fmt;
    if (!meters.length) return null;
    const label = el("span", { class: "label" }, "Energy cost, last 30 days");
    const withData = meters
      .filter((m) => m.last_30_days && m.last_30_days.days > 0)
      .sort((a, b) => (ORDER[a.kind] ?? 9) - (ORDER[b.kind] ?? 9));
    if (!withData.length) {
      return el("section", { class: "hero" }, label, el("span", { class: "figure" }, "—"),
        el("span", { class: "sub" }, "Waiting for readings from Glow."));
    }
    const period = withData[0].last_30_days;
    const bought = withData.filter((m) => m.kind !== "export");
    const costs = bought.map((m) => m.last_30_days.cost).filter((c) => c !== null);
    const notes = [`${f.day(dayDate(period.first))} to ${f.day(dayDate(period.last))}, including standing charges`];
    for (const m of meters) {
      const days = m.last_30_days ? m.last_30_days.days : 0;
      if (!days) notes.push(`no ${m.title.toLowerCase()} readings`);
      else if (days < PERIOD_DAYS) notes.push(`${m.title.toLowerCase()} has readings on ${days} of the ${PERIOD_DAYS} days`);
    }
    const complete = withData.every((m) => m.yesterday.complete);
    const parts = withData.map((m) => {
      const p = m.last_30_days;
      const style = METERS[m.kind] || METERS.electricity;
      const exported = m.kind === "export";
      const earned = exported && p.cost !== null;
      return el("div", { class: "part", style: `--accent:${style.color}` },
        el("span", { class: "name" }, m.title),
        el("span", { class: "amount" }, exported && !earned ? this._kwh(p.kwh) : f.gbp(p.cost)),
        el("span", { class: "small" }, exported ? (earned ? `earned · ${f.kwh(p.kwh)}` : "sold, not priced") : f.kwh(p.kwh)));
    });
    const total = costs.reduce((a, b) => a + b, 0);
    const earnings = withData.filter((m) => m.kind === "export" && m.last_30_days.cost !== null)
      .reduce((sum, m) => sum + m.last_30_days.cost, 0);
    return el("section", { class: "hero" },
      label,
      el("span", { class: "figure" }, costs.length ? f.gbp(total) : "—"),
      el("div", { class: "row" },
        complete ? chip("good", "Complete") : chip("info", "Yesterday still arriving"),
        el("span", { class: "sub" }, notes.join("; "))),
      el("div", { class: "split" }, parts),
      costs.length && earnings > 0
        ? el("span", { class: "sub" }, `${f.gbp(total - earnings)} after ${f.gbp(earnings)} of export earnings`)
        : null);
  }

  /** A kWh figure with a small unit, so three fit side by side in a meter card. */
  _kwh(value) {
    const text = this._fmt.kwh(value);
    if (!text.endsWith(" kWh")) return text;
    return el("span", {}, text.slice(0, -4), el("span", { class: "unit" }, " kWh"));
  }

  _meterCard(meter) {
    const f = this._fmt;
    const style = METERS[meter.kind] || METERS.electricity;
    const latest = parseDate(meter.latest);
    const head = el("div", { class: "card-head" },
      el("span", { class: "badge", style: `background:${style.color}` },
        customElements.get("ha-icon") ? el("ha-icon", { icon: style.icon }) : style.glyph),
      el("h3", {}, meter.title, meter.subtitle ? el("span", { class: "sub" }, ` · ${meter.subtitle}`) : null));
    const card = el("article", { class: "card meter", style: `--accent:${style.color}` }, head);

    let status;
    if (meter.state === "waiting") status = chip("info", "Waiting for the first import");
    else if (meter.state === "quiet") status = chip("warning", `No new data since ${f.when(latest)}`);
    else if (meter.state === "failed") status = chip("warning", `Last check failed · data up to ${f.when(latest)}`);
    else status = chip("good", `Data up to ${f.when(latest)}`);
    card.append(el("div", { class: "row" }, status));

    if (meter.state === "quiet") {
      card.append(el("div", { class: "note" },
        el("p", {}, `No ${meter.title.toLowerCase()} readings since ${f.when(latest)}. `,
          "Glow hasn't received any from this meter; check that the Bright app shows them. ",
          el("button", { type: "button", class: "link", onclick: () => this._toConnection() }, "See the connection to Hildebrand Glow"))));
      return card;
    }

    const y = meter.yesterday;
    const p = meter.last_30_days;
    const exported = meter.kind === "export";
    const stats = el("div", { class: "stats" });
    let trend = null;
    if (y.kwh !== null && meter.week_before_kwh) {
      const pct = Math.round(((y.kwh - meter.week_before_kwh) / meter.week_before_kwh) * 100);
      const up = pct > 0;
      // More use costs more; more export earns more.
      const good = exported ? up : !up;
      trend = pct === 0
        ? el("span", { class: "trend" }, "same as the 7 days before")
        : el("span", { class: `trend ${good ? "better" : "worse"}` }, `${up ? "▲" : "▼"} ${Math.abs(pct)}% vs the 7 days before`);
    }
    // First row: the last 30 days, yesterday and today. Export has no cost.
    stats.append(this._stat(exported ? "Exported in the last 30 days" : "Used in the last 30 days", this._kwh(p.kwh),
      p.cost === null ? null : exported ? `${f.gbp(p.cost)} earned` : `${f.gbp(p.cost)} incl. standing charges`,
      p.days && p.days < PERIOD_DAYS ? `Readings on ${p.days} of the ${PERIOD_DAYS} days` : null));
    stats.append(this._stat(exported ? "Exported yesterday" : "Used yesterday", this._kwh(y.kwh),
      y.cost === null ? null : exported ? `${f.gbp(y.cost)} earned` : `${f.gbp(y.cost)} incl. standing charge`,
      trend, y.kwh === null ? null : (y.complete ? "Complete" : "Still arriving")));

    const today = num(this._state(meter, "consumption_today"));
    const costToday = num(this._state(meter, "cost_today"));
    stats.append(this._stat(exported ? "Exported today" : "Today so far", this._kwh(today),
      costToday === null ? null : `${f.gbp(costToday)} ${exported ? "earned " : ""}so far`, "Readings arrive hours late"));

    const rate = num(this._state(meter, "unit_rate"));
    const standing = num(this._state(meter, "standing_charge"));
    if (meter.entities && meter.entities.unit_rate) {
      const source = meter.octopus
        ? `Octopus Agile, ${meter.octopus.region_name}`
        : meter.price_source === "override" ? "your override" : "from Glow";
      const bands = meter.time_rates && meter.time_rates.length ? timeRatesText(f, meter.time_rates) : null;
      stats.append(this._stat(exported ? "Export rate now" : "Rate now", rate === null ? "—" : `${f.pence(rate * 100)}/kWh`,
        standing === null ? null : `Standing ${f.pence(standing * 100)}/day`, rate === null ? null : source, bands));
    }
    card.append(stats);
    return card;
  }

  /** Label, figure and notes; the three line up across a row of the card (see .stat in the CSS). */
  _stat(label, figure, ...notes) {
    return el("div", { class: "stat" },
      el("span", { class: "label" }, label),
      el("span", { class: "value" }, figure),
      el("div", { class: "notes" }, notes.filter(Boolean).map((n) => (n instanceof Node ? n : el("span", { class: "small" }, n)))));
  }

  _toConnection() {
    const target = this.shadowRoot.querySelector("#connection");
    if (target) target.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  // ------------------------------------------- connection to Hildebrand Glow

  _connection(data) {
    const section = el("section", { class: "stack", id: "connection" }, el("h2", {}, "Connection to Hildebrand Glow"));
    section.append(this._connectionCard(data.connection), this._metersCard(data.meters), this._activityCard(data.activity));
    return section;
  }

  _connectionChip(c) {
    const f = this._fmt;
    const success = parseDate(c.last_success);
    const error = c.last_error ? parseDate(c.last_error.when) : null;
    if (c.auth_failed) return chip("error", "Sign-in rejected");
    if (c.busy) return chip("info", "Checking now…");
    if (error && (!success || error >= success)) return chip("warning", "Last check failed");
    if (success) return chip("good", `Connected · last check ${f.ago(success)}`);
    return chip("info", "Not checked yet");
  }

  _connectionCard(c) {
    const f = this._fmt;
    const rows = [];
    const success = parseDate(c.last_success);
    rows.push(["Last successful check", success ? `${f.when(success)} (${f.ago(success)})` : "none yet"]);
    if (c.last_error) {
      const when = parseDate(c.last_error.when);
      if (!success || when >= success || Date.now() - when.getTime() < 864e5) {
        rows.push(["Last problem", `${f.when(when)} · ${c.last_error.message}`]);
      }
    }
    const next = parseDate(c.next_check);
    const every = c.interval_minutes ? ` · every ${c.interval_minutes} min` : "";
    rows.push(["Next check", c.busy ? "a check is running now" : next ? `${f.when(next)} (${f.ago(next)})${every}` : `after the first check${every}`]);
    const signIn = parseDate(c.sign_in_until);
    rows.push(["Sign-in", signIn ? `valid until ${f.when(signIn)}, then renews by itself` : "not signed in yet"]);
    const labels = { electricity: "Permission to read electricity (MPAN)", gas: "Permission to read gas (MPRN)" };
    if (!c.permissions.length) {
      rows.push(["Permission to read your meters", c.permissions_checked ? "Glow didn't say" : "not checked yet"]);
    }
    for (const p of c.permissions) {
      const until = parseDate(p.valid_until);
      let value = until ? `valid until ${f.date(until)}` : "no end date given";
      let level = null;
      if (until && until.getTime() <= Date.now()) { value = `ended on ${f.date(until)}: renew it in the Bright app`; level = "error"; }
      else if (until && until.getTime() - Date.now() < PERMISSION_WARN_DAYS * 864e5) { value = `ends on ${f.date(until)}: renew it in the Bright app`; level = "warning"; }
      if (!p.verified) value += " (not verified)";
      rows.push([labels[p.fuel] || `Permission to read ${p.fuel}`, level ? chip(level, value) : value]);
    }
    return el("article", { class: "card" },
      el("div", { class: "card-head spread" }, el("h3", {}, "Connection"), this._connectionChip(c)),
      el("dl", { class: "facts" }, rows.flatMap(([k, v]) => [el("dt", {}, k), el("dd", {}, v)])));
  }

  _metersCard(meters) {
    const f = this._fmt;
    const body = meters.map((m) => {
      const latest = parseDate(m.latest);
      const [level, text] = STATE_CHIP[m.state] || ["info", m.state];
      return el("tr", {},
        el("th", { scope: "row" }, m.title),
        el("td", { "data-label": "Newest reading" }, latest ? `${f.when(latest)} · ${f.ago(latest)}` : "—"),
        el("td", { class: "num", "data-label": "Missing half hours" }, m.missing_half_hours === null || m.missing_half_hours === undefined ? "—" : String(m.missing_half_hours)),
        el("td", {}, chip(level, text)));
    });
    return el("article", { class: "card" },
      el("h3", {}, "Meters"),
      el("p", { class: "sub" }, "Smart meter readings reach Glow hours late, often in batches. Missing half hours counts the gaps in the 24 hours up to each meter's newest reading."),
      el("div", { class: "table-wrap" }, el("table", { class: "stacked" },
        el("thead", {}, el("tr", {}, el("th", { scope: "col" }, "Meter"), el("th", { scope: "col" }, "Newest reading"),
          el("th", { scope: "col", class: "num" }, "Missing half hours"), el("th", { scope: "col" }, "State"))),
        el("tbody", {}, body))));
  }

  _activityCard(activity) {
    const f = this._fmt;
    const problems = activity.filter((a) => a.level !== "info").length;
    const shown = this._logAll ? activity : activity.slice(0, LOG_ROWS);
    const rows = shown.map((a) => {
      const first = parseDate(a.when);
      const last = a.count > 1 ? parseDate(a.last) : null;
      return el("li", { class: `log ${a.level}` },
        el("span", { class: "when" }, f.when(last || first)),
        el("span", { class: "what" },
          a.level === "info" ? null : chip(a.level === "error" ? "error" : "warning", a.level === "error" ? "Error" : "Warning"),
          ` ${a.message}`,
          a.count > 1 ? el("span", { class: "sub" }, ` · ${a.count} times since ${f.when(first)}`) : null));
    });
    const details = el("details", { open: this._logOpen, ontoggle: (e) => { this._logOpen = e.target.open; } },
      el("summary", {}, el("h3", {}, "Activity"),
        el("span", { class: "sub" }, ` ${activity.length} ${activity.length === 1 ? "entry" : "entries"}` +
          (problems ? `, ${problems} ${problems === 1 ? "warning or error" : "warnings or errors"}` : ""))),
      activity.length ? el("ul", { class: "log-list" }, rows) : el("p", { class: "sub" }, "Nothing yet."),
      activity.length > LOG_ROWS ? el("button", {
        type: "button", class: "link", onclick: () => { this._logAll = !this._logAll; this._renderOverview(); },
      }, this._logAll ? `Show the newest ${LOG_ROWS}` : `Show all ${activity.length}`) : null);
    return el("article", { class: "card" }, details);
  }

  // ------------------------------------------------------------- settings

  async _loadSettings() {
    this._message("Loading…");
    try {
      this._settings = await this._hass.callWS({ type: `${DOMAIN}/settings` });
    } catch (err) {
      this._message(`The settings could not be loaded: ${err && err.message ? err.message : err}`);
      return;
    }
    if (this._tab === "settings") this._renderSettings();
  }

  _status(card) {
    const node = el("div", { class: "status", role: "status" });
    if (this._flash && this._flash.card === card) node.append(this._flash.chip);
    return node;
  }

  /** Save the options; on success redraw from what the server kept, else say what is wrong. */
  async _save(options, card, statusNode) {
    statusNode.replaceChildren(chip("info", "Saving…"));
    try {
      const result = await this._hass.callWS({ type: `${DOMAIN}/save_settings`, options });
      this._settings.options = result.options;
      this._flash = {
        card,
        chip: result.reloading
          ? chip("good", "Saved. Glow Statistics is restarting with the new settings.")
          : chip("good", "Nothing changed."),
      };
      if (this._tab === "settings") this._renderSettings();
      this._flash = null;
    } catch (err) {
      statusNode.replaceChildren(chip("error", err && err.message ? err.message : String(err)));
    }
  }

  _renderSettings() {
    const s = this._settings;
    const view = el("div", { class: "stack settings" });
    if (!s.loaded) {
      view.append(el("p", { class: "message" }, "Glow Statistics isn't running at the moment. You can still change its settings."));
    }
    const cards = [this._generalCard(s), this._overridesCard(s), this._reimportCard(s)];
    // When it isn't running, the login is the likeliest thing to fix.
    if (s.loaded) cards.push(this._loginCard(s));
    else cards.unshift(this._loginCard(s));
    view.append(...cards);
    this._content(view);
  }

  _loginCard(s) {
    const status = this._status("login");
    const button = el("button", { type: "submit", class: "primary" }, "Save login");
    const form = el("form", {
      onsubmit: async (e) => {
        e.preventDefault();
        const username = form.querySelector("#login_email").value.trim();
        const password = form.querySelector("#login_password").value;
        button.disabled = true;
        status.replaceChildren(chip("info", "Checking the login with Glow…"));
        try {
          const result = await this._hass.callWS({ type: `${DOMAIN}/save_account`, username, password });
          this._settings.username = result.username;
          this._flash = { card: "login", chip: chip("good", "Saved. Glow Statistics is restarting with the new login.") };
          if (this._tab === "settings") this._renderSettings();
          this._flash = null;
        } catch (err) {
          status.replaceChildren(chip("error", err && err.message ? err.message : String(err)));
        } finally {
          button.disabled = false;
        }
      },
    },
    el("div", { class: "fields" },
      el("div", { class: "field" }, el("label", { for: "login_email" }, "Email address"),
        el("input", { id: "login_email", type: "email", autocomplete: "username", required: true, value: s.username || "" })),
      el("div", { class: "field" }, el("label", { for: "login_password" }, "Password"),
        el("input", { id: "login_password", type: "password", autocomplete: "current-password", required: true }))),
    el("div", { class: "actions" }, button, status));
    return el("article", { class: "card", id: "login" },
      el("h3", {}, "Bright login"),
      el("p", { class: "sub" }, "The email address and password you use for the Bright app. Glow checks them before they are saved. The password stays in Home Assistant and is never shown here. To switch to a different Glow account, delete Glow Statistics and add it again."),
      form);
  }

  _numberField(id, label, value, [min, max], unit, help) {
    return el("div", { class: "field" },
      el("label", { for: id }, label),
      el("div", { class: "with-unit" },
        el("input", { id, type: "number", inputmode: "numeric", min, max, step: 1, value: String(value), required: true }),
        el("span", { class: "unit" }, unit)),
      el("span", { class: "small" }, `${help} ${min} to ${max}.`));
  }

  _generalCard(s) {
    const o = s.options;
    const status = this._status("general");
    const form = el("form", {
      onsubmit: async (e) => {
        e.preventDefault();
        const value = (id) => form.querySelector(`#${id}`).value;
        await this._save({
          ...this._settings.options,
          scan_interval: value("scan_interval"),
          lookback_days: value("lookback_days"),
          backfill_days: value("backfill_days"),
          show_panel: form.querySelector("#show_panel").checked,
        }, "general", status);
      },
    },
    el("div", { class: "fields" },
      this._numberField("scan_interval", "Refresh interval", o.scan_interval, s.limits.scan_interval, "min", "How often to ask Glow for new readings,"),
      this._numberField("lookback_days", "Look-back window", o.lookback_days, s.limits.lookback_days, "days",
        "Each check rewrites this many days, so late readings land in the hour they belong to,"),
      this._numberField("backfill_days", "Backfill limit", o.backfill_days, s.limits.backfill_days, "days",
        "How far back the first import looks (it stops earlier when Glow has no more data),")),
    el("label", { class: "check" },
      el("input", { id: "show_panel", type: "checkbox", checked: o.show_panel }),
      el("span", {}, "Show this page in the sidebar. ",
        el("span", { class: "small" }, "To bring it back after hiding it, use Configure on the integration."))),
    el("div", { class: "actions" }, el("button", { type: "submit", class: "primary" }, "Save"), status));
    return el("article", { class: "card" },
      el("h3", {}, "Checking Glow"),
      el("p", { class: "sub" }, "Saving restarts Glow Statistics; the page reloads its data by itself."),
      form);
  }

  _overridesCard(s) {
    const f = this._fmt;
    const overrides = s.options.tariff_overrides || [];
    const status = this._status("overrides");
    const saveOverrides = (list) => this._save({ ...this._settings.options, tariff_overrides: list }, "overrides", status);
    const dayText = (iso) => f.date(new Date(`${iso}T12:00:00Z`));
    const table = overrides.length ? el("div", { class: "table-wrap" }, el("table", { class: "stacked" },
      el("thead", {}, el("tr", {},
        ["Fuel", "From", "To", "Standing charge", "Unit rate", ""].map((h) => el("th", { scope: "col" }, h)))),
      el("tbody", {}, overrides.map((o, index) => el("tr", {},
        el("td", {}, FUEL_NAMES[o.fuel] || o.fuel),
        el("td", { "data-label": "From" }, dayText(o.start)),
        el("td", { "data-label": "To" }, o.end ? dayText(o.end) : "onwards"),
        el("td", { "data-label": "Standing charge" }, o.fuel === "export" ? "—" : `${f.pence(o.standing_charge)}/day`),
        el("td", { "data-label": "Unit rate" }, o.octopus
          ? `Octopus Agile Outgoing, ${regionName(s, o.octopus.region)}`
          : o.time_rates && o.time_rates.length
          ? [timeRatesText(f, o.time_rates), el("span", { class: "small" }, `${f.pence(o.unit_rate)}/kWh other times`)]
          : `${f.pence(o.unit_rate)}/kWh`),
        el("td", {}, el("button", {
          type: "button", class: "link danger", "aria-label": `Remove the ${o.fuel} override from ${o.start}`,
          onclick: () => saveOverrides(overrides.filter((_, i) => i !== index)),
        }, "Remove")))))))
      : el("p", { class: "sub" }, "None: every day uses Glow's tariff.");
    const [low, high] = s.limits.price;
    // Time-of-day rates (electricity): bands of UK clock time, each with its own unit rate.
    const bandList = el("div", { class: "bands" });
    const addBand = el("button", { type: "button", class: "secondary", onclick: () => { bandList.append(bandRow()); updateBands(); } }, "Add a time band");
    const bandRow = () => {
      const row = el("div", { class: "band" },
        el("div", { class: "field" }, el("label", {}, "From"), timeSelect("band-from", "00:00")),
        el("div", { class: "field" }, el("label", {}, "To"), timeSelect("band-to", "06:00")),
        el("div", { class: "field" }, el("label", {}, "Unit rate"),
          el("div", { class: "with-unit" }, el("input", { class: "band-rate", type: "number", min: low, max: high, step: "any", required: true }), el("span", { class: "unit" }, "p/kWh"))),
        el("button", { type: "button", class: "link danger", onclick: () => { row.remove(); updateBands(); } }, "Remove"));
      return row;
    };
    const bandSection = el("div", { class: "band-section" },
      el("h4", {}, "Time-of-day rates (optional)"),
      el("p", { class: "sub" }, "For tariffs whose rate changes during the day, such as cheaper overnight electricity or a better export rate in the evening. Times are UK time, on the hour or half hour; a band can run past midnight. The rate above covers the hours no band does."),
      bandList, el("div", { class: "actions" }, addBand));
    // Gas has no time bands; export (money earned per kWh sold) has no standing charge.
    const updateBands = () => {
      const fuel = form.querySelector("#ov_fuel").value;
      const exported = fuel === "export";
      const agile = exported && form.querySelector("#ov_kind").value === "agile";
      const banded = fuel !== "gas" && !agile;
      // Agile: Octopus prices every half hour for the region, so no rate or bands to enter.
      form.querySelector("#ov_kind").closest(".field").hidden = !exported;
      agileFields.forEach((field) => { field.hidden = !agile; field.querySelectorAll("select, input").forEach((i) => { i.disabled = !agile; }); });
      const rateInput = form.querySelector("#ov_rate");
      rateInput.closest(".field").hidden = agile;
      rateInput.disabled = agile;
      bandSection.hidden = !banded;
      bandList.querySelectorAll("input, select").forEach((input) => { input.disabled = !banded; });
      addBand.disabled = bandList.children.length >= MAX_TIME_RATES;
      const standing = form.querySelector("#ov_standing");
      standing.closest(".field").hidden = exported;
      standing.disabled = exported;
      const rate = exported ? "Export rate" : "Unit rate";
      form.querySelector("#ov_rate_label").textContent = banded && bandList.children.length ? `${rate} (other times)` : rate;
    };
    const octopus = s.octopus || { product: "", regions: {} };
    const agileFields = [
      el("div", { class: "field" }, el("label", { for: "ov_region" }, "Your Octopus region"),
        el("select", { id: "ov_region", required: true },
          el("option", { value: "" }, "Choose…"),
          Object.entries(octopus.regions).map(([letter, name]) => el("option", { value: letter }, `${letter}: ${name}`))),
        el("span", { class: "small" }, "The letter at the end of your tariff code on your Octopus bill or app, for example C for London.")),
      el("div", { class: "field" }, el("label", { for: "ov_product" }, "Octopus product"),
        el("input", { id: "ov_product", type: "text", value: octopus.product, required: true, autocomplete: "off", spellcheck: "false" }),
        el("span", { class: "small" }, "Leave it as it is unless Octopus moved you to a newer Agile Outgoing product.")),
    ];
    const form = el("form", {
      class: "add",
      onsubmit: (e) => {
        e.preventDefault();
        const value = (id) => form.querySelector(`#${id}`).value;
        const fuel = value("ov_fuel");
        const agile = fuel === "export" && value("ov_kind") === "agile";
        const timeRates = fuel !== "gas" && !agile
          ? [...bandList.children].map((row) => ({
            from: row.querySelector(".band-from").value, to: row.querySelector(".band-to").value,
            unit_rate: row.querySelector(".band-rate").value,
          }))
          : [];
        saveOverrides([...overrides, {
          fuel, start: value("ov_start"), end: value("ov_end") || null,
          standing_charge: fuel === "export" ? 0 : value("ov_standing"), unit_rate: agile ? 0 : value("ov_rate"),
          ...(timeRates.length ? { time_rates: timeRates } : {}),
          ...(agile ? { octopus: { product: value("ov_product").trim(), region: value("ov_region") } } : {}),
        }]);
      },
    },
    el("div", { class: "fields" },
      el("div", { class: "field" }, el("label", { for: "ov_fuel" }, "Fuel"),
        el("select", { id: "ov_fuel", onchange: () => updateBands() }, Object.entries(FUEL_NAMES).map(([value, name]) => el("option", { value }, name)))),
      el("div", { class: "field" }, el("label", { for: "ov_kind" }, "Export tariff"),
        el("select", { id: "ov_kind", onchange: () => updateBands() },
          el("option", { value: "fixed" }, "A fixed rate"), el("option", { value: "agile" }, "Octopus Agile Outgoing"))),
      el("div", { class: "field" }, el("label", { for: "ov_start" }, "First day"), el("input", { id: "ov_start", type: "date", required: true })),
      el("div", { class: "field" }, el("label", { for: "ov_end" }, "Last day (optional)"), el("input", { id: "ov_end", type: "date" })),
      el("div", { class: "field" }, el("label", { for: "ov_standing" }, "Standing charge"),
        el("div", { class: "with-unit" }, el("input", { id: "ov_standing", type: "number", min: low, max: high, step: "any", required: true }), el("span", { class: "unit" }, "p/day"))),
      el("div", { class: "field" }, el("label", { for: "ov_rate", id: "ov_rate_label" }, "Unit rate"),
        el("div", { class: "with-unit" }, el("input", { id: "ov_rate", type: "number", min: low, max: high, step: "any", required: true }), el("span", { class: "unit" }, "p/kWh")))),
    el("div", { class: "fields" }, agileFields),
    bandSection,
    el("div", { class: "actions" }, el("button", { type: "submit", class: "primary" }, "Add override")));
    updateBands();
    return el("article", { class: "card" },
      el("h3", {}, "Tariff overrides"),
      el("p", { class: "sub" }, "Prices including VAT, used instead of Glow's tariff for every UK day from the first day (to the last day, if set). An override without a last day lasts until the next one for the same fuel starts. Changing overrides recalculates the whole cost history. Glow has no export tariff, so export earnings are worked out only from an export override."),
      table, el("h4", {}, "Add an override"), form, status);
  }

  _reimportCard() {
    const status = el("div", { class: "status", role: "status" });
    const button = el("button", { type: "submit", class: "primary" }, "Re-import");
    const form = el("form", {
      onsubmit: async (e) => {
        e.preventDefault();
        const start = form.querySelector("#ri_start").value;
        const end = form.querySelector("#ri_end").value;
        button.disabled = true;
        status.replaceChildren(chip("info", "Re-importing… this can take a few minutes for a long range."));
        try {
          await this._hass.callService(DOMAIN, "reimport", end ? { start_date: start, end_date: end } : { start_date: start });
          status.replaceChildren(chip("good", "Done. The statistics are rewritten from that date."));
        } catch (err) {
          status.replaceChildren(chip("error", `${err && err.message ? err.message : err} Run it again with the same dates to continue where it stopped.`));
        } finally {
          button.disabled = false;
        }
      },
    },
    el("div", { class: "fields" },
      el("div", { class: "field" }, el("label", { for: "ri_start" }, "First day"), el("input", { id: "ri_start", type: "date", required: true })),
      el("div", { class: "field" }, el("label", { for: "ri_end" }, "Last day (optional)"), el("input", { id: "ri_end", type: "date" }))),
    el("div", { class: "actions" }, button, status));
    return el("article", { class: "card" },
      el("h3", {}, "Re-import"),
      el("p", { class: "sub" }, "Fetch the readings again and rewrite the statistics from the first day: to fill a gap older than the look-back window, or to go further back than the first import. Without a last day it fetches up to now."),
      form);
  }
}

const STYLE = `
:host {
  display: block; min-height: 100vh; background: var(--primary-background-color);
  color: var(--primary-text-color); font-family: var(--paper-font-body1_-_font-family, inherit);
  --good: var(--success-color, #43a047); --warning: var(--warning-color, #ffa600);
  --error: var(--error-color, #db4437); --info: var(--info-color, #039be5);
  --radius: var(--ha-card-border-radius, 12px);
}
.toolbar {
  display: flex; align-items: center; gap: 8px; height: var(--header-height, 56px); padding: 0 12px;
  background: var(--app-header-background-color, var(--primary-color)); color: var(--app-header-text-color, #fff);
  border-bottom: var(--app-header-border-bottom, none); box-sizing: border-box;
}
.toolbar h1 { font-size: 20px; font-weight: 400; margin: 0; }
.tabs {
  display: flex; gap: 4px; padding: 0 12px; background: var(--app-header-background-color, var(--primary-color));
  border-bottom: 1px solid var(--divider-color);
}
.tabs button {
  appearance: none; border: 0; background: none; color: var(--app-header-text-color, #fff); opacity: .75;
  font: inherit; font-weight: 500; padding: 12px 16px; cursor: pointer; border-bottom: 2px solid transparent;
}
.tabs button[aria-selected="true"] { opacity: 1; border-bottom-color: currentColor; }
.tabs button:focus-visible, button:focus-visible, input:focus-visible, select:focus-visible, summary:focus-visible {
  outline: 2px solid var(--primary-color); outline-offset: 2px;
}
.content { max-width: 1200px; margin: 0 auto; padding: 16px; box-sizing: border-box; }
.stack { display: flex; flex-direction: column; gap: 16px; }
.message { color: var(--secondary-text-color); padding: 24px 0; }
.message p { margin: 0 0 12px; }
h2 { font-size: 20px; font-weight: 500; margin: 16px 0 0; }
h3 { font-size: 16px; font-weight: 500; margin: 0; }
h4 { font-size: 14px; font-weight: 500; margin: 16px 0 8px; }
.sub, .small { color: var(--secondary-text-color); font-size: 13px; font-weight: 400; }
.small { display: block; margin-top: 2px; }
.row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.hero { display: flex; flex-direction: column; gap: 6px; }
.hero .label { color: var(--secondary-text-color); }
.hero .figure { font-size: 48px; font-weight: 500; line-height: 1.1; }
.split { display: flex; flex-wrap: wrap; gap: 12px 32px; margin-top: 8px; }
.part { display: flex; flex-direction: column; padding-left: 10px; border-left: 4px solid var(--accent); }
.part .name { color: var(--secondary-text-color); font-size: 13px; }
.part .amount { font-size: 22px; font-weight: 500; }
.part .small { margin-top: 0; }
.card {
  background: var(--card-background-color, var(--ha-card-background)); border: 1px solid var(--divider-color);
  border-radius: var(--radius); padding: 16px; box-shadow: var(--ha-card-box-shadow, none);
}
.card-head { display: flex; align-items: center; gap: 10px; margin-bottom: 12px; flex-wrap: wrap; }
.card-head.spread { justify-content: space-between; }
.meters { display: grid; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); gap: 16px; align-items: start; }
.meter { border-left: 4px solid var(--accent); }
.badge {
  display: inline-flex; align-items: center; justify-content: center; width: 32px; height: 32px; border-radius: 8px;
  color: #fff; flex: none; --mdc-icon-size: 20px; font-weight: 700;
}
.stats { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 16px 12px; margin-top: 14px; }
/* Each stat spans three rows of the card's grid, so labels, figures and notes line up across a row. */
.stat { display: grid; grid-template-rows: subgrid; grid-row: span 3; row-gap: 2px; min-width: 0; }
.stat .label { color: var(--secondary-text-color); font-size: 13px; align-self: end; }
.stat .value { font-size: 22px; font-weight: 500; white-space: nowrap; }
.stat .notes { display: flex; flex-direction: column; }
.stat .notes .small, .stat .notes .trend { margin-top: 0; }
.stat .unit, .part .unit { font-size: 13px; font-weight: 400; color: var(--secondary-text-color); }
.trend { font-size: 13px; }
.trend.better { color: var(--good); }
.trend.worse { color: var(--error); }
.note { margin-top: 12px; padding: 12px; border: 1px solid var(--divider-color); border-radius: 8px; }
.note p { margin: 0; }
.chip {
  display: inline-flex; align-items: center; gap: 6px; padding: 2px 10px 2px 3px; border-radius: 999px;
  border: 1px solid var(--divider-color); font-size: 13px; line-height: 20px; max-width: 100%;
}
.chip b {
  display: inline-flex; align-items: center; justify-content: center; width: 16px; height: 16px; border-radius: 50%;
  font-size: 11px; color: #fff; flex: none;
}
.chip.good b { background: var(--good); }
.chip.warning b { background: var(--warning); color: #000; }
.chip.error b { background: var(--error); }
.chip.info b { background: var(--info); }
.facts { display: grid; grid-template-columns: minmax(160px, max-content) 1fr; gap: 8px 24px; margin: 0; }
.facts dt { color: var(--secondary-text-color); }
.facts dd { margin: 0; }
.table-wrap { overflow-x: auto; }
table { width: 100%; border-collapse: collapse; margin-top: 12px; }
th, td { text-align: left; padding: 10px 8px; border-bottom: 1px solid var(--divider-color); vertical-align: middle; }
thead th { color: var(--secondary-text-color); font-weight: 500; font-size: 13px; }
tbody th { font-weight: 400; }
.num { text-align: right; }
td .chip { white-space: nowrap; }
details summary { display: flex; align-items: baseline; gap: 4px; cursor: pointer; list-style: none; }
details summary::-webkit-details-marker { display: none; }
details summary::before { content: "▸"; color: var(--secondary-text-color); width: 16px; }
details[open] summary::before { content: "▾"; }
.log-list { list-style: none; padding: 0; margin: 12px 0 0; }
.log { display: grid; grid-template-columns: 150px 1fr; gap: 12px; padding: 10px 0; border-bottom: 1px solid var(--divider-color); }
.log .when { color: var(--secondary-text-color); font-size: 13px; padding-top: 2px; }
button.link {
  appearance: none; border: 0; background: none; padding: 0; font: inherit; color: var(--primary-color);
  cursor: pointer; text-decoration: underline;
}
button.link.danger { color: var(--error); }
button.primary, button.secondary {
  appearance: none; font: inherit; font-weight: 500; border-radius: 8px; padding: 8px 16px; cursor: pointer;
}
button.primary { background: var(--primary-color); color: var(--text-primary-color, #fff); border: 1px solid var(--primary-color); }
button.secondary { background: none; color: var(--primary-color); border: 1px solid var(--divider-color); }
button[disabled] { opacity: .5; cursor: progress; }
.fields { display: grid; grid-template-columns: repeat(auto-fill, minmax(220px, 1fr)); gap: 16px; margin-top: 12px; }
.field { display: flex; flex-direction: column; gap: 4px; }
.field label { font-size: 13px; color: var(--secondary-text-color); }
input, select {
  font: inherit; color: var(--primary-text-color); background: var(--card-background-color);
  border: 1px solid var(--divider-color); border-radius: 8px; padding: 8px 10px; min-width: 0; color-scheme: light dark;
}
.with-unit { display: flex; align-items: center; gap: 8px; }
.with-unit input { flex: 1; }
.unit { color: var(--secondary-text-color); }
.check { display: flex; gap: 10px; align-items: flex-start; margin-top: 16px; }
.check input { margin-top: 3px; }
.actions { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; margin-top: 16px; }
.status:empty { display: none; }
.band-section { margin-top: 8px; }
.band-section[hidden], .field[hidden] { display: none; }
.band { display: grid; grid-template-columns: 1fr 1fr 2fr auto; gap: 8px 12px; align-items: end; margin-top: 8px; }
.band .link { padding-bottom: 10px; }
.settings .card p { margin: 8px 0 0; }
@media (max-width: 600px) {
  .content { padding: 12px; }
  .hero .figure { font-size: 40px; }
  .facts { grid-template-columns: 1fr; gap: 2px; }
  .facts dd { margin-bottom: 10px; }
  .log { grid-template-columns: 1fr; gap: 2px; }
  .band { grid-template-columns: 1fr 1fr; }
  .band .field:nth-child(3) { grid-column: 1 / -1; }
  .band .link { justify-self: start; padding: 0; }
  /* Tables become one block per row: name and state on top, the rest labelled below. */
  .stacked thead { display: none; }
  .stacked tr {
    display: grid; grid-template-columns: 1fr auto; gap: 4px 12px; align-items: center;
    padding: 10px 0; border-bottom: 1px solid var(--divider-color);
  }
  .stacked th, .stacked td { border: 0; padding: 0; text-align: left; }
  .stacked tr > :first-child { font-weight: 500; }
  .stacked tr > :last-child { grid-row: 1; grid-column: 2; }
  .stacked tr > :not(:first-child):not(:last-child) { grid-column: 1 / -1; }
  .stacked td[data-label]::before { content: attr(data-label) ": "; color: var(--secondary-text-color); }
}
`;

if (!customElements.get("glow-statistics-panel")) {
  customElements.define("glow-statistics-panel", GlowStatisticsPanel);
}
