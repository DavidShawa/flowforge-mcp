/** A request step by step: what the engine was told, what it did, and where the request then was. */
import { answerAbout } from "./answers.js";
import { labelOf } from "./geometry.js";
import { h, icon, render } from "./dom.js";
import { moment } from "./format.js";
import { placeIn } from "./place.js";
import { hidePlayer, showPlayer } from "./player.js";
import { allOf, anyOf, sentence, t } from "./words.js";

/** `page` is what app.js lends to a view of the inside. */
export async function drawSteps(page) {
  const { request, version, stopped } = page;
  const replay = await answerAbout(request, `api/requests/${request.id}/steps`);
  if (stopped()) return;
  const badge = verdictBadge(replay);
  if (!replay.steps.length) {
    hidePlayer();
    page.drawHeading(request, badge);
    render(page.details, verdict(replay));
    render(page.choices, h("h2", {}, t.allSteps), h("p", { class: "none" }, t.noStepsToShow));
    return page.draw({ request });
  }

  const first = replay.steps[0].no;
  const last = replay.steps.at(-1).no;
  const place = placeIn(page.place, first, last) ?? last;
  const step = replay.steps[place - first];
  const then = { ...request, ...step.after, at: step.after.tokens.map((token) => token.node_id) };
  const told = teller(page);

  page.drawHeading({ ...then, returned_by: null }, badge);
  showPlayer({
    first,
    last,
    place,
    name: t.stepName,
    text: t.stepOf(place, replay.total_steps),
    said: [
      h("span", {}, told.command(step), rerouted(step) ? `${t.fullStop}${t.startedAgain}` : null),
      h("time", { datetime: step.command.at }, moment(new Date(step.command.at))),
    ],
    play: t.playSteps,
    runsOn: true,
    go: page.go,
  });
  render(page.details, happened(step, told, page), paths(step, version), verdict(replay));
  drawList(page, replay, place, told);
  await page.draw({
    request: then,
    route: page.moving ? step.events.filter(isMove).map((event) => event.flow_id) : [],
  });
}

const isMove = (event) => event.type === "FlowTaken";
const rerouted = (step) => step.events.some((event) => event.type === "InstanceRerouted");

function verdictBadge({ result }) {
  const sign = { matched: "check", mismatched: "refused", unverifiable: "cancelled" }[result];
  return h("span", { class: result === "mismatched" ? "chip problem" : "chip" }, icon(sign), t.verdicts[result]);
}

/** Whether the audit log leads to what is stored, in full. */
function verdict({ result, cause, reasons, total_steps, form_from_log }) {
  return [
    h("h2", {}, t.verdictTitle),
    h("p", {}, result === "matched" ? t.matched(total_steps) : t[result]),
    cause ? h("p", {}, t.causes[cause]) : null,
    result === "mismatched"
      ? h("ul", { class: "problems" }, reasons.map((reason) => h("li", { lang: "en" }, icon("refused"), reason)))
      : null,
    form_from_log ? null : h("p", {}, t.formNotInLog),
  ];
}

/** Tells in words what the engine was told and did. */
function teller({ version, request, nameOf, words }) {
  const nodes = new Map(version.nodes.map((node) => [node.id, node]));
  const flows = new Map(version.flows.map((flow) => [flow.id, flow]));
  const leaving = (id) => version.flows.filter((flow) => flow.source === id).length;
  const stepName = (id) => nodes.get(id)?.name;
  const who = (id) => h("strong", {}, nameOf(id));

  function move({ flow_id, source, target }) {
    const places = { step: stepName(source), to: stepName(target), branch: labelOf(flows.get(flow_id)) };
    const { type } = nodes.get(source);
    if (type === "exclusiveGateway") {
      return sentence(flows.get(flow_id).is_default ? t.did.defaultBranch : t.did.branch, places);
    }
    return sentence(type === "parallelGateway" && leaving(source) > 1 ? t.did.copy : t.did.move, places);
  }

  return {
    command: ({ command }) =>
      sentence(t.commands[command.kind], {
        who: who(command.actor_id),
        step: stepName(command.node_id),
        to: command.receiver && who(command.receiver),
      }),
    event(event) {
      if (isMove(event)) return move(event);
      return sentence(t.did[event.type], {
        step: stepName(event.node_id),
        who: nameOf(event.actor),
        to: nameOf(event.receiver),
        candidates: anyOf((event.candidates ?? []).map(nameOf)),
        recipients: allOf((event.recipients ?? []).map(nameOf)),
        applicant: nameOf(request.applicant_id),
        round: String(event.round),
        fields: allOf((event.changed_fields ?? []).map(words)),
      });
    },
    /** Where each copy of the request is. */
    tokens(tokens, none) {
      if (!tokens.length) return none;
      const lines = tokens.map(({ id, node_id }) => {
        const pattern = nodes.get(node_id).type === "parallelGateway" ? t.waitsAt : t.isAt;
        return h("li", {}, h("code", {}, id), " ", sentence(pattern, { step: stepName(node_id) }));
      });
      return h("ul", {}, lines);
    },
  };
}

function happened(step, told, { formChanges }) {
  const { command, before, events, after } = step;
  const row = (name, ...content) => [h("dt", {}, name), h("dd", {}, ...content)];
  return [
    h("h2", {}, t.insideStep(step.no)),
    h(
      "dl",
      { class: "happened" },
      row(t.before, told.tokens(before, t.notStarted)),
      row(
        t.decision,
        told.command(step),
        command.comment ? h("p", { class: "comment" }, t.quote(command.comment)) : null,
        command.changes ? formChanges(command.changes) : null,
      ),
      row(t.engineDid, h("ol", {}, events.map((event) => h("li", {}, told.event(event))))),
      row(t.after, told.tokens(after.tokens, t.finished)),
    ),
    before.length + after.tokens.length ? h("p", { class: "aside-note" }, t.copiesNote) : null,
  ];
}

/** The path before the request started again beside the one since then. */
function paths({ after }, version) {
  if (!after.taken_before.length) return null;
  const line = (ids) => {
    const flows = ids.map((id) => version.flows.find((flow) => flow.id === id));
    const passed = [flows[0]?.source, ...flows.map((flow) => flow.target)];
    const names = [...new Set(passed)].map((id) => version.nodes.find((node) => node.id === id)?.name);
    return names.flatMap((name, index) => (index ? [icon("arrow"), name] : [name]));
  };
  return [
    h("h2", {}, t.twoPaths),
    h(
      "dl",
      { class: "happened" },
      h("dt", {}, h("span", { class: "line before" }), t.oldPath),
      h("dd", { class: "way" }, line(after.taken_before)),
      h("dt", {}, h("span", { class: "line taken" }), t.newPath),
      h("dd", { class: "way" }, line(after.taken)),
    ),
  ];
}

function drawList(page, replay, place, told) {
  const omitted = replay.steps[0].no - 1;
  const rounds = Map.groupBy(replay.steps, (step) => step.after.round);
  const heading = (no, [{ after }]) =>
    no > 1 && after.path_from_round === no ? t.roundFromTheStart(no) : t.round(no);
  render(
    page.choices,
    h("h2", {}, t.allSteps),
    omitted ? h("p", { class: "none" }, t.stepsOmitted(omitted)) : null,
    h(
      "ol",
      { class: "choices" },
      [...rounds].flatMap(([no, steps]) => [
        rounds.size > 1 ? h("li", { class: "round" }, heading(no, steps)) : null,
        ...steps.map((step) =>
          h(
            "li",
            {},
            h(
              "a",
              { href: page.addressOf(step.no), "aria-current": step.no === place ? "step" : null },
              h("span", { class: "no" }, String(step.no)),
              h("span", {}, told.command(step)),
            ),
          ),
        ),
      ]),
    ),
  );
}
