import { h, icon, render, s } from "./dom.js";
import { clock, duration, moment, number } from "./format.js";
import { openedView } from "./views.js";
import { t } from "./words.js";

const SECOND = 1000;
const now = document.getElementById("load-now");
const tests = document.getElementById("load-tests");
let load = null;
let reports = null;
let askedForReports = false;
let pointed = null; // the place of the second under the pointer
let asking = false;
let timer = null;
let hasNews = false;

/**
 * Asks how the last minute went. The page does this when the view opens and when the feed says that
 * something changed. From then on it asks once a second, until a minute without calls has passed.
 */
export function refreshLoad() {
  hasNews = true;
  if (!asking && timer === null) ask();
  if (!askedForReports) askForReports();
}

async function ask() {
  timer = null;
  if (openedView() !== "load") return;
  // The answer ends with the last whole second, so a call from just now is only in the next one.
  const isEarly = hasNews;
  asking = true;
  hasNews = false;
  try {
    load = await fetched("api/telemetry");
    drawNow();
    if (isEarly || hasNews || load.calls) timer = setTimeout(ask, SECOND);
  } catch (error) {
    console.error(error);
    load = null;
    render(now, problem(t.loadNotRead));
  } finally {
    asking = false;
  }
}

async function askForReports() {
  askedForReports = true;
  try {
    reports = await fetched("api/telemetry/runs");
    drawTests();
  } catch (error) {
    console.error(error);
    render(tests, problem(t.testsNotRead));
  }
}

async function fetched(address) {
  const answer = await fetch(address);
  if (!answer.ok) throw new Error(`${address} answered with ${answer.status}`);
  return answer.json();
}

export function translateLoad() {
  if (load) drawNow();
  if (reports) drawTests();
}

const problem = (text) => h("p", { class: "problem" }, icon("refused"), text);
const percent = (share) => `${(100 * share).toFixed(3)}%`;

/** The end of a scale from zero: a round number whose half is round too. */
function roundedUp(most) {
  const power = 10 ** Math.floor(Math.log10(Math.max(most, 1)));
  return [2, 4, 6, 8, 10].map((step) => step * power).find((end) => end >= most);
}

// --- The last minute ---

function drawNow() {
  render(
    now,
    h(
      "dl",
      { class: "form plate" },
      printed(t.storedDatabase, load.database),
      printed(t.storedRequests, number(load.requests)),
      printed(t.storedRows, load.audit_rows_are_exact ? number(load.audit_rows) : t.atMost(number(load.audit_rows))),
    ),
    h("div", { class: "minute" }, throughput(), refusals()),
    latencies(),
  );
}

const printed = (label, value) => h("div", {}, h("dt", {}, label), h("dd", {}, value));

function throughput() {
  const counts = load.calls_of_each_second;
  const known = counts.filter((count) => count !== null);
  const most = Math.max(0, ...known);
  const end = roundedUp(most);
  const perSecond = load.calls_per_second === null ? "–" : number(load.calls_per_second);
  const bars = counts.map((count, place) =>
    count
      ? s("rect", {
          x: percent((place + 0.1) / counts.length),
          y: percent(1 - count / end),
          width: percent(0.8 / counts.length),
          height: percent(count / end),
        })
      : null,
  );
  const lines = [0, 0.5, 1].map((share) =>
    s("line", { x1: 0, x2: "100%", y1: percent(share), y2: percent(share) }),
  );
  const chart = s("svg", { role: "img", "aria-label": t.callsChart(perSecond, number(most)) }, lines, bars);
  const summary = load.calls ? t.inTheLast(known.length, number(load.calls), number(most)) : t.noLoad;
  const said = h("p", { class: "said" });
  const say = () => {
    const count = counts[pointed];
    const at = new Date(Date.parse(load.until) - (counts.length - pointed) * SECOND);
    said.textContent = Number.isInteger(count) ? t.secondAt(clock.format(at), number(count)) : summary;
  };
  say();
  chart.addEventListener("pointermove", ({ clientX }) => {
    const box = chart.getBoundingClientRect();
    pointed = Math.min(counts.length - 1, Math.floor(((clientX - box.left) / box.width) * counts.length));
    say();
  });
  chart.addEventListener("pointerleave", () => {
    pointed = null;
    say();
  });
  return h(
    "section",
    { class: "throughput" },
    h("h2", {}, t.callsPerSecond),
    h("p", { class: "figure" }, h("strong", {}, perSecond), " ", t.averageOf(5)),
    h(
      "div",
      { class: "chart" },
      h("div", { class: "scale" }, [end, end / 2, 0].map((value) => h("span", {}, number(value)))),
      chart,
      h("div", { class: "span" }, h("span", {}, t.minuteAgo), h("span", {}, t.now)),
    ),
    said,
    known.length < counts.length ? h("p", { class: "aside-note" }, t.notRead(known.length)) : null,
  );
}

function refusals() {
  const refusal = (count, name, code, meaning) =>
    h(
      "li",
      {},
      h("p", { class: "figure" }, h("strong", {}, number(count)), " ", name, " ", h("code", {}, code)),
      h("p", { class: "aside-note" }, meaning),
    );
  return h(
    "section",
    {},
    h("h2", {}, t.refusedCalls),
    h(
      "ul",
      {},
      refusal(load.invalid_state, t.invalidState, "INVALID_STATE", t.invalidStateMeans),
      refusal(load.busy, t.busy, "BUSY", t.busyMeans),
    ),
  );
}

function latencies() {
  if (!load.tools.length) return null;
  const end = roundedUp(Math.max(...load.tools.map((tool) => tool.p99_ms)));
  const [tool, calls, median, p99] = t.latencyColumns;
  const key = (mark, name) => h("span", { class: "key" }, s("svg", { "aria-hidden": "true" }, mark), name);
  const head = h(
    "tr",
    {},
    h("th", { scope: "col" }, tool),
    h("th", { scope: "col" }, calls),
    h("th", { scope: "col" }, key(medianMark("50%"), median)),
    h("th", { scope: "col" }, key(p99Mark("50%"), p99)),
    h("td", { class: "plot" }, t.latencyScale(`${number(end)} ms`)),
  );
  const row = ({ tool, calls, median_ms, p99_ms }) => {
    const [from, to] = [percent(median_ms / end), percent(p99_ms / end)];
    return h(
      "tr",
      {},
      h("th", { scope: "row" }, h("code", {}, tool)),
      h("td", {}, number(calls)),
      h("td", {}, duration(median_ms)),
      h("td", {}, duration(p99_ms)),
      h(
        "td",
        { class: "plot", "aria-hidden": "true" },
        s("svg", {}, s("line", { x1: from, x2: to, y1: "50%", y2: "50%" }), p99Mark(to), medianMark(from)),
      ),
    );
  };
  return h(
    "section",
    { class: "latency" },
    h("h2", {}, t.latency),
    h("p", { class: "aside-note" }, t.latencyMeans),
    h("table", {}, h("thead", {}, head), h("tbody", {}, load.tools.map(row))),
  );
}

const medianMark = (x) => s("circle", { cx: x, cy: "50%", r: 4 });
const p99Mark = (x) => s("line", { class: "p99", x1: x, x2: x, y1: "15%", y2: "85%" });

// --- The load tests ---

function drawTests() {
  render(tests, mixedLoad(reports.mixed), manyWrites(reports.writes), races(reports.races));
}

function mixedLoad(runs) {
  const metrics = [
    [
      "throughput",
      ({ successful_calls_per_second: rate }) => rate.median,
      ({ successful_calls_per_second: rate }) => [
        number(rate.median),
        t.range(number(rate.min), number(rate.max)),
      ],
    ],
    ["median", (test) => test.median_ms, (test) => [duration(test.median_ms)]],
    ["p99", (test) => test.p99_ms, (test) => [duration(test.p99_ms)]],
    [
      "busy",
      (test) => test.busy / test.calls,
      (test) => [
        `${number(Math.round((1000 * test.busy) / test.calls) / 10)}%`,
        t.shareOf(number(test.busy), number(test.calls)),
      ],
    ],
  ];
  const unequal = runs.find((test) => test.measured?.database.virtual_machine)?.measured;
  return h(
    "section",
    {},
    h("h2", {}, t.tests),
    h("p", { class: "aside-note" }, t.testsLead),
    h(
      "div",
      { class: "metrics" },
      metrics.map(([name, valueOf, textOf]) => metric(runs, name, valueOf, textOf)),
    ),
    unequal ? h("p", { class: "aside-note" }, t.notEqual(unequal.machine, unequal.database.virtual_machine)) : null,
    origins(runs),
  );
}

/** One bar for each run, on a scale of their own. */
function metric(runs, name, valueOf, textOf) {
  const most = Math.max(...runs.map((test) => (test.measured ? valueOf(test.measured) : 0))) || 1;
  const row = (test) => {
    if (!test.measured) return missing(t.testNames[test.name]);
    const [value, more] = textOf(test.measured);
    return bar(t.testNames[test.name], value, more, valueOf(test.measured) / most);
  };
  return h("section", {}, h("h3", {}, t.testMetrics[name]), h("ul", {}, runs.map(row)));
}

const missing = (name) => h("li", { class: "missing" }, h("span", {}, name), h("span", {}, t.notMeasuredYet));

/** The value stands above its bar. A line across the bar goes from the lowest run to the highest. */
function bar(name, value, more, share, range = null, kind = null) {
  return h(
    "li",
    { class: kind },
    h("span", {}, name),
    h("span", {}, h("strong", {}, value), more ? ` (${more})` : null),
    s(
      "svg",
      { "aria-hidden": "true", class: share === null ? "none" : null },
      s("rect", { width: percent(share ?? 0), height: "100%" }),
      range ? s("line", { x1: percent(range[0]), x2: percent(range[1]), y1: "50%", y2: "50%" }) : null,
    ),
  );
}

function manyWrites({ report, measured }) {
  const head = h("h2", {}, t.writes);
  if (!measured) return h("section", {}, head, h("ul", { class: "metrics" }, missing(report)));
  const { began, machine, sqlite, postgresql, clients, reads, results } = measured;
  const whole = (rate) => number(Math.round(rate));
  const spread = (name, write) => ({
    valueOf: (one) => one[name].median,
    rangeOf: (one) => [one[name].min, one[name].max],
    textOf: ({ [name]: { median, min, max } }) => [write(median), t.range(write(min), write(max))],
  });
  const metrics = {
    throughput: spread("successful_calls_per_second", whole),
    busy: {
      // Without a bar: next to the worst one, a tenth of a percent would fill the whole width.
      textOf: ({ busy, calls }) => [
        number(busy),
        t.shareOfCalls(`${((100 * busy) / calls).toFixed(2)}%`, number(calls)),
      ],
    },
    p99: spread("p99_ms", seconds),
  };
  const drawn = ([name, { valueOf, rangeOf, textOf }]) => {
    const all = results.flatMap((one) => [one.sqlite, one.postgresql]);
    const most = rangeOf ? Math.max(...all.flatMap(rangeOf)) : null;
    const row = (database, one, kind) => {
      const share = rangeOf ? valueOf(one) / most : null;
      const range = rangeOf?.(one).map((end) => end / most);
      return bar(database, ...textOf(one), share, range, kind);
    };
    return h(
      "section",
      {},
      h("h3", {}, t.testMetrics[name]),
      results.flatMap((one) => [
        h("h4", {}, t.servers(one.servers)),
        h("ul", {}, row("SQLite", one.sqlite, "other"), row("PostgreSQL", one.postgresql)),
      ]),
    );
  };
  const vm = postgresql.virtual_machine;
  const { runs } = results[0].sqlite;
  return h(
    "section",
    {},
    head,
    h("p", { class: "finding" }, t.writesFinding),
    h("p", { class: "aside-note" }, t.writesLead(clients, number(Math.round(100 * (1 - reads))), runs)),
    h("div", { class: "metrics three" }, Object.entries(metrics).map(drawn)),
    vm ? h("p", { class: "aside-note" }, t.notEqual(machine, vm)) : null,
    h("p", { class: "aside-note" }, t.notQuiet),
    h(
      "p",
      { class: "aside-note" },
      t.writesFrom(
        began.map((at) => moment(new Date(at))),
        t.machine(machine),
        [sqlite, postgresql].map(t.databaseOf),
        number(measured.seconds_of_each_run),
      ),
      " ",
      h("code", {}, report),
    ),
  );
}

const seconds = (ms) => `${(ms / 1000).toFixed(ms < 1000 ? 2 : 1)} s`;

function races({ report, measured }) {
  const head = h("h2", {}, t.races);
  if (!measured) return h("section", {}, head, h("ul", { class: "metrics" }, missing(report)));
  const counted = ({ min, max }) => (min === max ? number(min) : t.range(number(min), number(max)));
  const race = ({ database, callers, servers, runs, succeeded, invalid_state, busy }) =>
    h(
      "li",
      {},
      h("h3", {}, t.raceOf(number(callers), database.product.split(" ")[0], servers)),
      h("p", { class: "figure" }, h("strong", {}, counted(succeeded)), " ", t.succeeded(runs)),
      h("p", {}, t.invalidState, " ", h("strong", {}, counted(invalid_state)), " ", h("code", {}, "INVALID_STATE")),
      h("p", {}, t.busy, " ", h("strong", {}, counted(busy)), " ", h("code", {}, "BUSY")),
    );
  return h(
    "section",
    {},
    head,
    h("p", { class: "aside-note" }, t.racesLead),
    h("ul", { class: "metrics three races" }, measured.map(race)),
    h("p", { class: "aside-note" }, t.racesFrom, " ", h("code", {}, report)),
  );
}

/** Where the numbers come from. */
function origins(runs) {
  const row = ({ name, report, measured: test }) =>
    h(
      "tr",
      {},
      h("th", { scope: "row" }, t.testNames[name]),
      (test
        ? [
            moment(new Date(test.began)),
            t.databaseOf(test.database),
            t.machine(test.machine),
            t.datasetOf(number(test.dataset.requests), number(test.dataset.audit_rows)),
            t.runsOf(test.runs, number(test.seconds_of_each_run), test.clients, number(100 * test.reads)),
            h("code", {}, report),
          ]
        : [t.notMeasuredYet, "", "", "", "", ""]
      ).map((content) => h("td", {}, content)),
    );
  return h(
    "div",
    { class: "scroll origins" },
    h(
      "table",
      {},
      h("thead", {}, h("tr", {}, t.testColumns.map((name) => h("th", { scope: "col" }, name)))),
      h("tbody", {}, runs.map(row)),
    ),
  );
}
