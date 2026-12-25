import { h, icon, render, s } from "./dom.js";
import { MARGIN, kindOf, labelOf, place } from "./geometry.js";
import { t } from "./words.js";

const TAG = { line: 18, overlap: 7 }; // tags hang from the lower edge of a step, and overlap it a little
const TRAVEL_MS = 520;

const calm = matchMedia("(prefers-reduced-motion: reduce)");

/**
 * Draws a version of a process. With a request, its route lies on top.
 *
 * `people` turns candidates into a department and a line of text, and `assignee` does the rule of a
 * step. `route` lists the flows that the request has only just taken: they are played, and the
 * promise is done when they have been.
 * After a request started again, `taken_before` are the flows of its path before that.
 * `refusal` puts a mark on the step where somebody was refused.
 * Steps that are not among the `known` signatures are marked as new.
 */
export async function drawDiagram(
  canvas,
  { version, request, people, assignee, refusal, route = [], known, legend, stopped },
) {
  const map = place(version, canvas.clientWidth - 2 * MARGIN, tagRoom(version, request, refusal));
  const flows = new Map(version.flows.map((flow) => [flow.id, flow]));
  const played = calm.matches || document.hidden ? [] : route.map((id) => flows.get(id)).filter(Boolean);
  const ahead = new Set(played.map((flow) => flow.target));

  const before = ({ id }) => request?.taken_before?.includes(id) && !request.taken.includes(id);
  const track = (flow, marks) =>
    s("path", { d: map.paths.get(flow), class: `flow ${marks}`, "data-id": flow.id });
  const drawing = s(
    "svg",
    { width: map.width, height: map.height, "aria-hidden": "true" },
    s("defs", {}, ["arrow", "arrow-taken", "arrow-wrong"].map(arrow)),
    version.flows.map((flow) => track(flow, before(flow) ? "before" : "")),
    version.flows
      .filter((flow) => request?.taken.includes(flow.id) && !played.includes(flow))
      .map((flow) => track(flow, "taken")),
  );

  const labels = version.flows.filter(labelOf).map((flow) => {
    const { x, y, width, first } = map.labels.get(flow);
    const text = first ? labelOf(flow) : `${t.or} ${labelOf(flow)}`;
    const label = h("span", { class: "flow-label", title: labelOf(flow), "data-id": flow.id }, text);
    Object.assign(label.style, { left: `${x}px`, top: `${y}px`, maxWidth: `${width}px` });
    return label;
  });

  const nodes = new Map();
  for (const node of version.nodes) {
    const element = h("li", { class: `node ${kindOf(node)}`, "data-type": node.type, "data-id": node.id });
    const { x, y } = map.centers.get(node.id);
    Object.assign(element.style, { left: `${x}px`, top: `${y}px` });
    paint(element, node, ahead.has(node.id) ? null : request, people, assignee);
    if (known && !known.has(signature(node))) element.classList.add("fresh");
    nodes.set(node.id, element);
  }

  const slips = h("div", { class: "slips", "aria-hidden": "true" });
  const sheet = h(
    "div",
    { class: `sheet ${map.across ? "across" : "down"}` },
    drawing,
    h("ol", { class: "nodes", "aria-label": t.steps }, [...nodes.values()]),
    labels,
    slips,
  );
  Object.assign(sheet.style, { width: `${map.width}px`, height: `${map.height}px` });
  sheet.style.scale = map.scale;
  const frame = h("div", { class: "frame" }, sheet);
  Object.assign(frame.style, {
    width: `${map.width * map.scale}px`,
    height: `${map.height * map.scale}px`,
  });
  render(canvas, frame, legend);
  if (!request) return;

  const byId = new Map(version.nodes.map((node) => [node.id, node]));
  const resting = [
    ...request.at,
    ...version.nodes
      .filter((node) => node.type === "endEvent" && stepOf(request, node.id).status === "passed")
      .map((node) => node.id),
  ];
  const put = (id) => {
    const { held_by, status } = stepOf(request, id);
    const { ply, department } = held_by.length ? people(held_by) : {};
    const names = (request.tokens ?? []).filter((token) => token.node_id === id).map((token) => token.id);
    const arriving = version.flows.filter((flow) => flow.target === id);
    const arrived = arriving.filter((flow) => request.taken.includes(flow.id));
    const waits = status === "joining" ? t.arrived(arrived.length, arriving.length) : null;
    const notes = [names.join(" "), department, waits].filter(Boolean);
    const copy = notes.map((note) => h("span", { class: "copy" }, note));
    const slip = h("span", { class: `slip ${ply ?? "blank"}` }, request.id, copy);
    const { x, y } = map.rests.get(id);
    slip.style.translate = `calc(${x}px - 50%) calc(${y}px - 50%)`;
    slips.append(slip);
    return slip;
  };

  const at = new Map();
  const sources = played.map((flow) => flow.source);
  for (const id of new Set([...sources, ...resting])) {
    if (!ahead.has(id)) at.set(id, put(id));
  }
  const rejected = request.steps.find((step) => step.status === "rejected");
  const current = rejected?.node_id ?? resting[0];
  if (refusal) {
    const tags = nodes.get(refusal.nodeId ?? current)?.querySelector(".tags");
    tags?.append(h("span", { class: "refusal" }, icon("refused"), refusal.text));
  }
  reveal(canvas, nodes.get(played[0]?.source ?? current));

  for (const wave of waves(played)) {
    const leaving = new Set(wave.map((flow) => flow.source));
    for (const id of leaving) {
      at.get(id)?.remove();
      at.delete(id);
    }
    await Promise.all(
      wave.map((flow) => {
        const line = track(flow, "taken unfinished");
        drawing.append(line);
        return travel(slips, request.id, map.trips.get(flow), line);
      }),
    );
    if (stopped()) return;
    for (const { target } of wave) {
      paint(nodes.get(target), byId.get(target), request, people, assignee);
      if (!at.has(target)) at.set(target, put(target)); // copies become one again at a join
    }
    reveal(canvas, nodes.get(wave[0].target));
  }
}

/** How far the tags of each step reach below it. */
function tagRoom(version, request, refusal) {
  const lines = (node) => {
    const transfers = request ? stepOf(request, node.id).transfers : [];
    const note = transfers.length === 1 && transfers[0].comment;
    const tags = [node.completion === "all", transfers.length, note, refusal?.nodeId === node.id];
    return tags.filter(Boolean).length;
  };
  return new Map(version.nodes.map((node) => [node.id, Math.max(0, lines(node) * TAG.line - TAG.overlap)]));
}

/** What identifies a drawn step, so that a changed one can be told from an old one. */
export const signature = (node) =>
  JSON.stringify([node.id, node.type, node.name, node.assignee, node.completion]);

/** How a step of the request stands, as the server says. */
export const stepOf = (request, nodeId) => request.steps.find((step) => step.node_id === nodeId);

function arrow(id) {
  return s(
    "marker",
    {
      id,
      viewBox: "0 0 8 8",
      refX: 7,
      refY: 4,
      markerWidth: 8,
      markerHeight: 8,
      orient: "auto",
      markerUnits: "userSpaceOnUse",
    },
    s("path", { d: "M0 .5 7.5 4 0 7.5z" }),
  );
}

const MARKS = { approved: "check", pending: "person", rejected: "choice", cancelled: "cancelled" };
export const decisionMark = (status) => icon(MARKS[status]);

/** Who is named on a step, by its status. The server lists them under these names. */
const NAMED = {
  approved: "approved_by",
  pending: "waiting_for",
  rejected: "rejected_by",
  cancelled: "cancelled_for",
};

/** Who handed the step to whom, below it. There is room for the names of one transfer. */
function transferTag(transfers, people) {
  if (transfers.length > 1) return h("span", { class: "transfer" }, t.transferredTasks(transfers.length));
  const [{ from_user_id, to_user_id, comment }] = transfers;
  const name = (id) => people([id]).text;
  return h(
    "span",
    { class: "transfer", title: comment },
    h(
      "span",
      {},
      name(from_user_id),
      icon("arrow"),
      h("span", { class: "unseen" }, ` ${t.to} `),
      name(to_user_id),
    ),
    comment ? h("span", { class: "note" }, t.quote(comment)) : null,
  );
}

function paint(element, node, request, people, assignee) {
  const everyone = node.completion === "all";
  const step = request && stepOf(request, node.id);
  let lines = [{ mark: { userTask: "person", sendTask: "mail" }[node.type], text: assignee(node.assignee) }];
  element.classList.remove("pending", "passed", "rejected", "cancelled");
  element.classList.remove("ply-0", "ply-1", "ply-2", "ply-3", "ply-mixed");
  if (step && NAMED[step.status]) {
    const { status } = step;
    // Only a countersigned step has approvals beside something else.
    const kinds = step.approved_by.length && status !== "approved" ? ["approved", status] : [status];
    lines = kinds.map((kind) => {
      const ids = [step[NAMED[kind]]].flat();
      const { text } = people(ids, everyone);
      const said = { rejected: t.rejectedBy(text), cancelled: t.decisions.cancelled }[kind] ?? text;
      const many = kinds.length > 1 && ids.length > 1;
      return { mark: MARKS[kind], text: many ? t.manyPeople(ids.length) : said, title: text, kind };
    });
    element.classList.add(status === "approved" ? "passed" : status);
    if (status === "pending") element.classList.add(people(step.waiting_for).ply);
  } else if (step && step.status !== "not_reached") {
    element.classList.add("passed");
    const told = request.notified[node.id];
    if (told) {
      lines = [{ mark: "check", text: t.told(people(told).text) }];
    }
  }
  const spoken = step ? h("span", { class: "unseen" }, `, ${t.states[step.status]}`) : null;
  const tags = h(
    "span",
    { class: "tags" },
    everyone ? h("span", { class: "everyone" }, t.everyone) : null,
    step?.transfers.length ? transferTag(step.transfers, people) : null,
  );
  if (kindOf(node) === "task") {
    element.replaceChildren(
      h("span", { class: "name", title: node.name }, node.name),
      ...lines.map(({ mark, text, title = text, kind }) =>
        h(
          "span",
          { class: `who ${lines.length > 1 ? "short" : ""}`, title },
          icon(mark),
          lines.length > 1 ? h("span", { class: "unseen" }, `${t.decisions[kind]}${t.colon}`) : null,
          h("span", { class: "text" }, text),
        ),
      ),
      tags,
      ...(spoken ? [spoken] : []),
    );
    return;
  }
  const glyph = h("span", { class: "glyph" });
  if (kindOf(node) === "gateway") {
    glyph.append(icon(node.type === "parallelGateway" ? "parallel" : "choice"));
  }
  element.replaceChildren(
    glyph,
    h("span", { class: "name", title: node.name }, node.name),
    tags,
    ...(spoken ? [spoken] : []),
  );
}

// --- Playing a route ---

/** Flows that can move at the same time: a flow waits for the one that leads to it. */
function waves(flows) {
  const result = [];
  let arrivals = new Set();
  for (const flow of flows) {
    if (!result.length || arrivals.has(flow.source)) {
      result.push([]);
      arrivals = new Set();
    }
    result.at(-1).push(flow);
    arrivals.add(flow.target);
  }
  return result;
}

async function travel(slips, text, { path, lead }, line) {
  const slip = h("span", { class: "slip blank moving" }, text);
  slip.style.offsetPath = `path("${path}")`;
  slips.append(slip);
  const timing = { duration: TRAVEL_MS, easing: "cubic-bezier(.45, 0, .15, 1)" };
  const whole = s("path", { d: path }).getTotalLength();
  const length = line.getTotalLength();
  // The line is drawn where the slip has been, and gets its arrowhead when the slip arrives.
  const drawn = (offset, part) => ({ offset, strokeDasharray: `${part} ${length + 1}` });
  const [begins, ends] = [lead / whole, Math.min(1, (lead + length) / whole)];
  line.animate([drawn(0, 0), drawn(begins, 0), drawn(ends, length), drawn(1, length)], timing);
  const moving = slip.animate([{ offsetDistance: "0%" }, { offsetDistance: "100%" }], timing);
  await moving.finished.catch(() => {});
  line.classList.remove("unfinished");
  slip.remove();
}

/** Scrolls the diagram, and never the page, until the step and its tags are in view. */
function reveal(canvas, element) {
  if (!element) return;
  const box = element.getBoundingClientRect();
  const { bottom } = element.querySelector(".tags").getBoundingClientRect();
  const view = canvas.getBoundingClientRect();
  canvas.scrollBy({
    left: box.left < view.left || box.right > view.right ? box.left - view.left - view.width / 3 : 0,
    top: box.top < view.top || Math.max(box.bottom, bottom) > view.bottom ? box.top - view.top - view.height / 3 : 0,
    behavior: calm.matches ? "auto" : "smooth",
  });
}
