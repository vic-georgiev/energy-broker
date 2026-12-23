// The house's energy in money, and what each appliance costs at which time of day.
const PERIODS = [
  ["off_peak", "Off-peak", "--eb-off"],
  ["mid_peak", "Mid-peak", "--eb-mid"],
  ["peak", "Peak", "--eb-peak"],
];
const SPANS = { day: "Day", month: "Month", year: "Year" };
const SHOWN = 12;
const REFRESH = 600000;

const STYLE = `
  :host { --eb-off: #257de0; --eb-mid: #00b894; --eb-peak: #f47230; }
  :host([dark]) { --eb-off: #338ced; --eb-mid: #00a888; --eb-peak: #e76624; }
  ha-card { padding: 16px; color: var(--primary-text-color); }
  nav, .legend, .row, .label { display: flex; align-items: center; }
  nav { gap: 8px; flex-wrap: wrap; justify-content: space-between; margin-bottom: 8px; }
  nav div { display: flex; align-items: center; gap: 4px; }
  nav strong { margin: 0 4px; min-width: 7.5em; text-align: center; font-weight: 500; }
  button { font: inherit; color: inherit; background: none; cursor: pointer; min-width: 40px;
    min-height: 40px; border: 1px solid var(--divider-color); border-radius: 20px; padding: 0 12px; }
  button[aria-pressed="true"] { background: var(--primary-color); color: var(--text-primary-color); }
  button:disabled { opacity: .4; cursor: default; }
  h3 { font-size: 1.1em; font-weight: 500; margin: 20px 0 4px; }
  table { width: 100%; border-collapse: collapse; }
  td { padding: 10px 0; border-top: 1px solid var(--divider-color); }
  td + td { text-align: right; padding-left: 8px; white-space: nowrap;
    font-variant-numeric: tabular-nums; }
  tr.total td { font-weight: 500; }
  small, .legend, p { color: var(--secondary-text-color); font-size: .85em; }
  td small { display: block; white-space: normal; }
  .legend { gap: 16px; margin: 4px 0 8px; }
  .legend i { display: inline-block; width: 10px; height: 10px; border-radius: 2px; margin-right: 6px; }
  .one { padding: 8px 0; border-top: 1px solid var(--divider-color); }
  .label { justify-content: space-between; gap: 8px; }
  .label b { font-weight: 500; font-variant-numeric: tabular-nums; }
  .bar { display: flex; gap: 2px; height: 10px; margin: 6px 0 4px; }
  .bar i { border-radius: 2px; min-width: 1px; }
  .bar i:last-child { border-radius: 2px 4px 4px 2px; }
`;

const escape = (text) =>
  String(text).replace(/[&<>"]/g, (one) => `&#${one.charCodeAt(0)};`);

class EnergyBrokerCosts extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._span = "month";
    this._back = 0;
    this._all = false;
    this.shadowRoot.addEventListener("click", (event) => this._click(event));
  }

  setConfig(config) {
    if (config.span && !SPANS[config.span]) throw new Error("span: day, month or year");
    this._span = config.span || "month";
  }

  getCardSize() {
    return 16;
  }

  getGridOptions() {
    return { columns: "full" };
  }

  set hass(hass) {
    const first = !this._hass;
    this._hass = hass;
    this.toggleAttribute("dark", Boolean(hass.themes?.darkMode));
    if (first) this._load();
  }

  connectedCallback() {
    this._timer = setInterval(() => this._load(), REFRESH);
    if (this._hass) this._load();
  }

  disconnectedCallback() {
    clearInterval(this._timer);
  }

  // The house's days, wherever the browser is.
  _dates() {
    const zone = this._hass.config.time_zone;
    const today = new Intl.DateTimeFormat("en-CA", { timeZone: zone }).format(new Date());
    const [year, month, day] = today.split("-").map(Number);
    const at = (step) =>
      new Date(
        this._span === "day"
          ? Date.UTC(year, month - 1, day - this._back + step)
          : this._span === "month"
            ? Date.UTC(year, month - 1 - this._back + step, 1)
            : Date.UTC(year - this._back + step, 0, 1),
      );
    return [at(0), at(1)];
  }

  // With the offset of that night: a change of the clocks comes after midnight.
  _midnight(date) {
    const zone = this._hass.config.time_zone;
    const name = new Intl.DateTimeFormat("en-US", { timeZone: zone, timeZoneName: "longOffset" })
      .formatToParts(new Date(date.getTime() + 8 * 3600000))
      .find((part) => part.type === "timeZoneName").value;
    return `${date.toISOString().slice(0, 10)}T00:00:00${name.slice(3) || "+00:00"}`;
  }

  _title(date) {
    const parts = {
      day: { weekday: "short", month: "short", day: "numeric" },
      month: { month: "long", year: "numeric" },
      year: { year: "numeric" },
    }[this._span];
    return new Intl.DateTimeFormat(this._hass.locale?.language, { ...parts, timeZone: "UTC" }).format(date);
  }

  async _load() {
    const asked = (this._asked = {});
    const [start, end] = this._dates();
    let data, error;
    try {
      data = await this._hass.callWS({
        type: "energy_broker/costs",
        start: this._midnight(start),
        end: this._midnight(end),
      });
    } catch (err) {
      error = err.message || "Not available";
    }
    // A slow answer to an earlier choice must not replace a later one.
    if (asked === this._asked) this._show(this._title(start), data, error);
  }

  _click(event) {
    const pressed = event.target.closest("button")?.dataset;
    if (!pressed) return;
    if (pressed.all) this._all = !this._all;
    if (pressed.span) [this._span, this._back] = [pressed.span, 0];
    if (pressed.step) this._back += Number(pressed.step);
    this._load();
  }

  _show(title, data, error) {
    const nav = `<nav><div>${Object.entries(SPANS)
      .map(([key, name]) => `<button data-span="${key}" aria-pressed="${key === this._span}">${name}</button>`)
      .join("")}</div><div><button data-step="1" aria-label="Earlier">‹</button><strong>${escape(title)}</strong>
      <button data-step="-1" aria-label="Later" ${this._back ? "" : "disabled"}>›</button></div></nav>`;
    this.shadowRoot.innerHTML = `<style>${STYLE}</style><ha-card>${nav}${
      error ? `<p>${escape(error)}</p>` : this._totals(data) + this._circuits(data.circuits)
    }</ha-card>`;
  }

  _number(value, digits) {
    return value.toLocaleString(this._hass.locale?.language, {
      minimumFractionDigits: digits,
      maximumFractionDigits: digits,
    });
  }

  _dollars(value) {
    if (value === null || value === undefined) return "–";
    const cents = Math.round(value * 100) / 100;
    return `${cents < 0 ? "−" : ""}$${this._number(Math.abs(cents), 2)}`;
  }

  _row(name, note, energy, money, total) {
    return `<tr class="${total ? "total" : ""}"><td>${name}${note ? `<small>${note}</small>` : ""}</td>
      <td>${energy}</td><td>${this._dollars(money)}</td></tr>`;
  }

  _totals({ house, gas }) {
    const kwh = (value) => (value === null ? "–" : `${this._number(value, 1)} kWh`);
    const less = (value) => (value === null ? null : -value);
    const each = house.bought_cost && house.bought ? "" : "no hourly prices for this time";
    const until = gas.until
      ? `up to ${new Intl.DateTimeFormat(this._hass.locale?.language, { month: "short", day: "numeric", timeZone: this._hass.config.time_zone }).format(gas.until)}`
      : "PG&E has not sent it yet";
    const price = gas.therms ? `$${this._number(gas.cost / gas.therms, 2)} a therm, ` : "";
    const paid = [house.bought_cost, less(house.sold_credit), gas.cost].filter((one) => one !== null);
    const saved = [house.solar_saved, house.battery_saved].filter((one) => one !== null);
    const sum = (values) => (values.length ? values.reduce((a, b) => a + b) : null);
    const missing = [
      house.unpriced_days ? `${house.unpriced_days} days have no hourly data, so their electricity has no cost.` : "",
      house.unknown_hours ? `House, solar and battery are not known for ${house.unknown_hours} hours.` : "",
    ].join(" ");
    return `<h3>What it costs</h3><table>
      ${this._row("Bought from the grid", each, kwh(house.bought), house.bought_cost)}
      ${this._row("Sold to the grid", "", kwh(house.sold), less(house.sold_credit))}
      ${this._row("Gas", price + until, gas.therms === null ? "–" : `${this._number(gas.therms, 1)} therms`, gas.cost)}
      ${this._row("Total", "without fixed charges and taxes", "", sum(paid), true)}</table>
      <h3>What solar and battery save</h3><table>
      ${this._row("House use", "if all of it came from the grid", kwh(house.load), house.load_cost)}
      ${this._row("Solar saved", "", kwh(house.solar), house.solar_saved)}
      ${this._row("Battery saved", house.charged === null ? "" : `${this._number(house.charged, 1)} kWh in, ${this._number(house.discharged, 1)} out`, "", house.battery_saved)}
      ${this._row("Total saved", "", "", sum(saved), true)}</table>
      ${missing.trim() ? `<p>${missing}</p>` : ""}`;
  }

  _circuits(circuits) {
    const total = (one) => Object.values(one.cost).reduce((a, b) => a + b, 0);
    const sorted = circuits
      .map((one) => ({ ...one, total: total(one) }))
      .filter((one) => one.total >= 0.005)
      .sort((a, b) => b.total - a.total);
    if (!sorted.length) return "";
    const used = PERIODS.filter(([key]) => sorted.some((one) => one.cost[key]));
    const legend = used
      .map(([, name, color]) => `<span><i style="background:var(${color})"></i>${name}</span>`)
      .join("");
    const rows = (this._all ? sorted : sorted.slice(0, SHOWN))
      .map((one) => {
        const parts = used.filter(([key]) => one.cost[key] > 0);
        const said = parts.map(([key, name]) => `${name} ${this._dollars(one.cost[key])}`).join(", ");
        const bar = parts
          .map(([key, , color]) => `<i style="width:${(100 * one.cost[key]) / sorted[0].total}%;background:var(${color})"></i>`)
          .join("");
        const grid = one.from_grid - one.total >= 0.005 ? ` · ${this._dollars(one.from_grid)} if all from the grid` : "";
        return `<div class="one" title="${said}"><div class="label"><span>${escape(one.name.trim())}</span>
          <b>${this._dollars(one.total)}</b></div><div class="bar" role="img" aria-label="${said}">${bar}</div>
          <small>${this._number(one.kwh, 1)} kWh at ${this._number((100 * one.total) / one.kwh, 1)} ¢${grid}</small></div>`;
      })
      .join("");
    const more =
      sorted.length > SHOWN ? `<button data-all="1">${this._all ? "Show fewer" : `Show all ${sorted.length}`}</button>` : "";
    return `<h3>Each appliance, with solar and battery counted</h3><div class="legend">${legend}</div>${rows}${more}`;
  }
}

if (!customElements.get("energy-broker-costs")) {
  customElements.define("energy-broker-costs", EnergyBrokerCosts);
  window.customCards = window.customCards || [];
  window.customCards.push({
    type: "energy-broker-costs",
    name: "Energy costs",
    description: "What the house's energy costs, what solar and battery save, and each appliance by rate period.",
  });
}
