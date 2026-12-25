import { h, icon, render } from "./dom.js";
import { duration, moment, size } from "./format.js";
import { t } from "./words.js";

const MOST_CALLS = 100;
const OUTCOME_ICONS = {
  ok: "check",
  denied: "refused",
  failed: "refused",
  confirmation_required: "person",
  declined: "cancelled",
};

const list = document.getElementById("calls-list");
const note = document.getElementById("calls-note");
const rows = new Map(); // what is in the list, by keyOf(call)
let calls = null; // newest first
let nameOf = (id) => id;
let asking = false;
let outdated = false;

/**
 * Asks for the newest calls. The page does this when the feed says that something changed, and only
 * while the list is open. Changes that come before the answer lead to one more question together.
 */
export async function refreshCalls(names) {
  nameOf = names;
  outdated = true;
  if (asking) return;
  asking = true;
  try {
    while (outdated) {
      outdated = false;
      const answer = await fetch(`api/pipeline?limit=${MOST_CALLS}`);
      if (!answer.ok) throw new Error(`api/pipeline answered with ${answer.status}`);
      show(await answer.json());
    }
  } catch (error) {
    console.error(error);
    render(note, h("p", { class: "problem" }, icon("refused"), t.callsNotRead));
  } finally {
    asking = false;
  }
}

/** Writes the list again in the language of now, with the same calls open. */
export function translateCalls() {
  if (!calls) return;
  const open = [...rows].filter(([, row]) => row.firstChild.open).map(([key]) => key);
  rows.clear();
  list.replaceChildren();
  show(calls);
  for (const key of open) rows.get(key).firstChild.open = true;
}

const keyOf = (call) => `${call.id} ${call.at}`; // after a reset the ids start again

/** A call never changes, so the rows that are there stay, with the focus and what is open. */
function show(next) {
  const isFirst = !rows.size;
  calls = next;
  const wanted = new Set(calls.map(keyOf));
  for (const [key, row] of rows) {
    if (wanted.has(key)) continue;
    row.remove();
    rows.delete(key);
  }
  const added = calls.filter((call) => !rows.has(keyOf(call)));
  for (const call of added) rows.set(keyOf(call), callRow(call, !isFirst));
  list.prepend(...added.map((call) => rows.get(keyOf(call))));
  render(note, calls.length ? null : h("p", {}, t.noCalls));
}

const isRefused = (call) => call.outcome === "denied" || call.outcome === "failed";

function callRow(call, isNew) {
  const { pipeline } = call;
  return h(
    "li",
    { class: isNew ? "fresh" : null },
    h(
      "details",
      { class: isRefused(call) ? "refused" : null },
      h(
        "summary",
        {},
        h("span", { class: "kind" }, t.callKinds[call.kind]),
        h("code", { class: "called" }, call.name),
        h("span", { class: "caller" }, nameOf(call.actor_id)),
        h("span", { class: "outcome" }, icon(OUTCOME_ICONS[call.outcome]), t.callOutcomes[call.outcome]),
        h("span", { class: "took" }, pipeline ? duration(pipeline.total_ms) : t.notMeasured),
        h("span", { class: "size" }, pipeline ? size(pipeline.result_bytes) : ""),
        h("time", { datetime: call.at }, moment(new Date(call.at))),
      ),
      h("div", { class: "opened" }, pipeline ? opened(call, pipeline) : h("p", {}, t.beforeStages)),
    ),
  );
}

function opened(call, pipeline) {
  return [
    h("ol", { class: "stages" }, pipeline.stages.map((stage) => stageBox(stage, call))),
    h("p", { class: "scale" }, t.scale(duration(pipeline.total_ms))),
    fingerprints(pipeline.stages),
    h(
      "dl",
      { class: "form" },
      fact(t.mcpAnswer, call.is_error ? t.mcpError : t.mcpNoError),
      call.kind === "prompt" ? fact(t.callKinds.resource, h("code", {}, call.resource)) : null,
      call.error_code ? fact(t.errorCode, h("code", {}, call.error_code)) : null,
      fact(t.client, pipeline.client_name === null ? t.unnamedClient : h("bdi", {}, pipeline.client_name)),
      fact(t.protocol, pipeline.protocol_version ?? t.unknown),
      fact(t.transport, t.transports[pipeline.transport]),
    ),
  ];
}

const fact = (label, value) => h("div", {}, h("dt", {}, label), h("dd", {}, value));

function stageBox({ name, status, conclusion, ms }, call) {
  const entered = ms !== null;
  const looks = status === "stopped" && isRefused(call) ? "stopped refused" : status;
  const sign = status === "stopped" ? OUTCOME_ICONS[call.outcome] : "check";
  // Only a call whose audit row had to wait stops there, and then the row was still written.
  const code = name === "audit" && status === "stopped" ? "written_late" : conclusion;
  const share = (100 * ms) / (call.pipeline.total_ms || 1);
  return h(
    "li",
    { class: `stage ${looks}` },
    h("p", { class: "name" }, entered ? icon(sign) : null, t.stageNames[name]),
    h("p", { class: "took" }, entered ? duration(ms) : t.unreached[status]),
    entered ? h("div", { class: "bar" }, h("div", { style: `width: ${share}%` })) : null,
    entered ? h("p", {}, t.conclusions[code] ?? code) : null,
  );
}

/** What the user was asked about, beside what was then done. */
function fingerprints(stages) {
  const [rehearsal, execution] = ["rehearsal", "execution"].map((name) =>
    stages.find((stage) => stage.name === name),
  );
  if (!rehearsal.fingerprint) return null;
  const matches = execution.conclusion === "write_matched";
  return h(
    "div",
    { class: "fingerprints" },
    h(
      "dl",
      { class: "form" },
      fact(t.rehearsed, h("code", {}, rehearsal.fingerprint)),
      fact(t.executed, execution.fingerprint ? h("code", {}, execution.fingerprint) : t.unreached.not_reached),
    ),
    execution.fingerprint
      ? h(
          "p",
          { class: matches ? "sign" : "sign problem" },
          icon(matches ? "check" : "refused"),
          matches ? t.fingerprintsMatch : t.fingerprintsDiffer,
        )
      : null,
  );
}
