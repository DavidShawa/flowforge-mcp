/** How a version is checked before it is published, and every path that the check walked. */
import { answerAbout } from "./answers.js";
import { h, icon, render } from "./dom.js";
import { duration, number } from "./format.js";
import { labelOf } from "./geometry.js";
import { filled, placeIn } from "./place.js";
import { hidePlayer, showPlayer } from "./player.js";
import { allOf, t } from "./words.js";

const SIGNS = { passed: "check", failed: "refused", skipped: "cancelled" };
const NOBODY = {
  approved_by: [],
  waiting_for: [],
  rejected_by: null,
  cancelled_for: [],
  transfers: [],
  held_by: [],
};

/** `page` is what app.js lends to a view of the inside. */
export async function drawChecks(page) {
  const { process, version, stopped } = page;
  const url = `api/processes/${process.key}/versions/${version.version_no}/paths`;
  const report = await answerAbout(version, url);
  if (stopped()) return;
  const failed = report.levels.filter((level) => level.outcome === "failed").length;
  page.drawHeading(
    h("span", { class: failed ? "chip problem" : "chip" }, icon(failed ? "refused" : "check"), t.checksBadge(failed)),
  );
  render(page.details, levels(report, page), effort(report));

  const { runs } = report;
  if (!runs.length) {
    hidePlayer();
    render(page.choices, h("h2", {}, t.allPaths), h("p", { class: "none" }, t.noPaths));
    return page.draw({});
  }
  // A path with a defect says more than one without.
  const faulty = 1 + runs.findIndex((run) => run.outcome !== "completed");
  const place = placeIn(page.place, 1, runs.length) ?? (faulty || 1);
  const run = runs[place - 1];
  showPlayer({
    first: 1,
    last: runs.length,
    place,
    name: t.pathName,
    text: t.pathOf(place, runs.length),
    said: h(
      "span",
      { class: run.outcome === "completed" ? "sign" : "sign problem" },
      outcomeIcon(run),
      h("span", {}, ending(run, version)),
    ),
    play: t.playPath,
    runsOn: false,
    go: page.go,
  });
  drawList(page, report, place);
  await page.draw({
    request: testSlip(run, version),
    route: page.moving ? run.route : [],
    wrong: missing(run, version).map((flow) => flow.id),
  });
}

/** A path in the shape of a request, so that the diagram can draw it as one. */
function testSlip(run, version) {
  const taken = version.flows.filter((flow) => run.route.includes(flow.id));
  const passed = new Set(taken.flatMap((flow) => [flow.source, flow.target]));
  const status = (id) =>
    run.waiting_at.includes(id) ? "joining" : passed.has(id) ? "passed" : "not_reached";
  return {
    id: t.testSlip,
    at: run.waiting_at,
    taken: run.route,
    notified: {},
    steps: version.nodes.map(({ id }) => ({ ...NOBODY, node_id: id, status: status(id) })),
  };
}

/** The lines on which nothing arrives at a join that waits for them. */
const missing = (run, version) =>
  version.flows.filter((flow) => run.waiting_at.includes(flow.target) && !run.route.includes(flow.id));

const outcomeIcon = (run) => icon(run.outcome === "completed" ? "check" : "refused");

function ending(run, version) {
  const name = (id) => version.nodes.find((node) => node.id === id)?.name;
  if (run.outcome === "completed") return t.endings.completed;
  if (run.outcome === "ended_twice") return t.endings.ended_twice(run.ends_reached);
  const lines = missing(run, version).map((flow) => t.missingLine(labelOf(flow), name(flow.source)));
  return t.endings.starved(allOf(run.waiting_at.map(name)), allOf(lines));
}

function levels(report, { version, whereIs }) {
  return [
    h("h2", {}, t.checksTitle),
    h("p", { class: "aside-note" }, version.status === "draft" ? t.checksOfDraft : t.checksOfPublished),
    h(
      "ol",
      { class: "levels" },
      report.levels.map((level) =>
        h(
          "li",
          { class: level.outcome },
          icon(SIGNS[level.outcome]),
          h(
            "div",
            {},
            h("p", { class: "name" }, t.levels[level.name][0]),
            h("p", {}, t.levels[level.name][1]),
            level.issues.map((issue) =>
              h("p", { class: "wrong-here" }, t.issue(issue, whereIs(issue, version)), " ", h("code", {}, issue.code)),
            ),
          ),
          h(
            "p",
            { class: "result" },
            t.levelOutcomes[level.outcome],
            level.outcome === "skipped" ? null : h("span", {}, duration(level.duration_ms)),
          ),
        ),
      ),
    ),
  ];
}

/** How much of what the search may use it did use. */
function effort({ moves_used, max_moves, branches_ruled_out, runs }) {
  if (!runs.length) return null;
  return [
    h("h2", {}, t.effortTitle),
    h("p", {}, t.effort(number(moves_used), number(max_moves))),
    h("div", { class: "bar", "aria-hidden": "true" }, h("div", { style: `width: ${filled(moves_used, max_moves)}%` })),
    branches_ruled_out ? h("p", {}, t.ruledOut(number(branches_ruled_out))) : null,
  ];
}

function drawList(page, report, place) {
  const { version } = page;
  const { runs, runs_explored, all_explored } = report;
  const name = (id) => version.nodes.find((node) => node.id === id)?.name;
  const choice = ({ gateway, flow }) =>
    h(
      "span",
      { class: "choice" },
      h("span", { class: "gate" }, name(gateway)),
      ` ${labelOf(version.flows.find((one) => one.id === flow))}`,
    );
  const count = !all_explored
    ? t.notAllPaths(runs.length)
    : runs.length < runs_explored
      ? t.somePaths(runs.length, number(runs_explored))
      : t.everyPath(runs.length);
  render(
    page.choices,
    h("h2", {}, t.allPaths),
    h("p", { class: "aside-note" }, count),
    h(
      "ol",
      { class: "choices" },
      runs.map((run, index) =>
        h(
          "li",
          {},
          h(
            "a",
            {
              href: page.addressOf(index + 1),
              "aria-current": index + 1 === place ? "true" : null,
              class: run.outcome === "completed" ? null : "wrong",
            },
            h("span", { class: "no" }, String(index + 1)),
            h(
              "span",
              {},
              run.choices.length ? run.choices.map(choice) : t.onlyPath,
            ),
            h("span", { class: "sign" }, outcomeIcon(run), t.shortEndings[run.outcome]),
          ),
        ),
      ),
    ),
  );
}
