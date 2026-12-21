import { h, icon, render, s } from "./dom.js";
import { t } from "./words.js";

const SIZES = {
  task: { width: 160, height: 76, column: 160 },
  gateway: { width: 40, height: 40, column: 104 },
  event: { width: 34, height: 34, column: 84 },
};
const LANE_ACROSS = 116; // between lanes when the process runs across
const LANE_DOWN = 188; // and when it runs down
const GAP = { least: 30, most: 76, down: 46 };
const LABEL_LINE = 16;
const TAG = { line: 18, overlap: 7 }; // tags hang from the lower edge of a step, and overlap it a little
const SLIP_HEIGHT = 20;
const BEND = 14;
const RADIUS = 8;
const MARGIN = 28;
const LARGEST = 1.3; // how far a small process grows to fill the canvas
const TRAVEL_MS = 520;

const calm = matchMedia("(prefers-reduced-motion: reduce)");
const ruler = document.createElement("canvas").getContext("2d");

const kindOf = (node) =>
  node.type.endsWith("Task") ? "task" : node.type.endsWith("Gateway") ? "gateway" : "event";

const labelOf = (flow) => flow.condition ?? (flow.is_default ? t.otherwise : null);

/**
 * Draws a version of a process. With a request, its route lies on top.
 *
 * `people` turns candidates into a department and a line of text, and `assignee` does the rule of a
 * step. `route` lists the flows that the request has only just taken: they are played, and the
 * promise is done when they have been.
 * `refusal` puts a mark on the step where somebody was refused.
 * Steps that are not among the `known` signatures are marked as new.
 */
export async function drawDiagram(canvas, { version, request, people, assignee, refusal, route = [], known, legend, stopped }) {
  const map = place(version, canvas.clientWidth - 2 * MARGIN, tagRoom(version, request, refusal));
  const flows = new Map(version.flows.map((flow) => [flow.id, flow]));
  const played = calm.matches || document.hidden ? [] : route.map((id) => flows.get(id)).filter(Boolean);
  const ahead = new Set(played.map((flow) => flow.target));

  const track = (flow, marks) =>
    s("path", { d: map.paths.get(flow), class: `flow ${marks}`, "data-id": flow.id });
  const drawing = s(
    "svg",
    { width: map.width, height: map.height, "aria-hidden": "true" },
    s("defs", {}, ["arrow", "arrow-taken", "arrow-wrong"].map(arrow)),
    version.flows.map((flow) => track(flow, "")),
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
      .filter((node) => node.type === "endEvent" && reached(request, version, node.id))
      .map((node) => node.id),
  ];
  const put = (id) => {
    const { ply, department } = holder(request, id, people);
    const copy = department ? h("span", { class: "copy" }, department) : null;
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
  const rejected = request.tasks.find((task) => task.task_id === request.returned_by);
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
    const transfers = request ? standings(request, node.id).transfers : [];
    const note = transfers.length === 1 && transfers[0].comment;
    return [node.completion === "all", transfers.length, note, refusal?.nodeId === node.id].filter(Boolean).length;
  };
  return new Map(version.nodes.map((node) => [node.id, Math.max(0, lines(node) * TAG.line - TAG.overlap)]));
}

/** What identifies a drawn step, so that a changed one can be told from an old one. */
export const signature = (node) =>
  JSON.stringify([node.id, node.type, node.name, node.assignee, node.completion]);

/**
 * The people at a step, by how their tasks stand, and the last transfer of each task. A rejected or
 * cancelled task counts only until the request is resubmitted, because then there is a new task in
 * its place.
 */
export function standings(request, nodeId) {
  const back = request.returned_by;
  const over = (task) => task.status === "rejected" || task.status === "cancelled";
  const stopped = (task) => back && (task.task_id === back || task.cancelled_by === back);
  const tasks = request.tasks.filter((task) => task.node_id === nodeId && (!over(task) || stopped(task)));
  const asked = (some) => [...new Set(some.flatMap((task) => task.candidates))];
  return {
    approved: tasks.filter((task) => task.status === "approved").map((task) => task.acted_by),
    pending: asked(tasks.filter((task) => task.status === "pending")),
    rejected: tasks.filter((task) => task.status === "rejected").map((task) => task.acted_by),
    cancelled: asked(tasks.filter((task) => task.status === "cancelled")),
    transfers: tasks.flatMap((task) => [...task.inherited_transfers, ...task.transfers].slice(-1)),
  };
}

/** Who has the request at a node now, and the ply of their department. */
export function holder(request, nodeId, people) {
  const { pending, rejected, cancelled } = standings(request, nodeId);
  if (pending.length) return people(pending);
  if (rejected.length || cancelled.length) return people([request.applicant_id]);
  return { text: null, ply: null, department: null };
}

const reached = (request, version, nodeId) =>
  version.flows.some((flow) => flow.target === nodeId && request.taken.includes(flow.id));

function arrow(id) {
  return s(
    "marker",
    { id, viewBox: "0 0 8 8", refX: 7, refY: 4, markerWidth: 8, markerHeight: 8, orient: "auto", markerUnits: "userSpaceOnUse" },
    s("path", { d: "M0 .5 7.5 4 0 7.5z" }),
  );
}

const MARKS = { approved: "check", pending: "person", rejected: "choice", cancelled: "cancelled" };
export const decisionMark = (status) => icon(MARKS[status]);

/** Who handed the step to whom, below it. There is room for the names of one transfer. */
function transferTag(transfers, people) {
  if (transfers.length > 1) return h("span", { class: "transfer" }, t.transferredTasks(transfers.length));
  const [{ from_user_id, to_user_id, comment }] = transfers;
  const name = (id) => people([id]).text;
  return h(
    "span",
    { class: "transfer", title: comment },
    h("span", {}, name(from_user_id), icon("arrow"), h("span", { class: "unseen" }, ` ${t.to} `), name(to_user_id)),
    comment ? h("span", { class: "note" }, t.quote(comment)) : null,
  );
}

function paint(element, node, request, people, assignee) {
  const passed = request?.passed.has(node.id);
  const everyone = node.completion === "all";
  const at = request ? standings(request, node.id) : {};
  // The state of the step is the first of these that somebody's task has.
  const found = ["rejected", "pending", "cancelled", "approved"].filter((one) => at[one]?.length);
  let lines = [{ mark: { userTask: "person", sendTask: "mail" }[node.type], text: assignee(node.assignee) }];
  let state = "idle";
  element.classList.remove("pending", "passed", "rejected", "cancelled", "ply-0", "ply-1", "ply-2", "ply-3", "ply-mixed");
  if (found.length) {
    [state] = found;
    // Only a countersigned step has more than one kind. There is room for two of them.
    const kinds = found.length > 1 && at.approved.length ? ["approved", state] : [state];
    lines = kinds.map((kind) => {
      const { text } = people(at[kind], everyone);
      const said = { rejected: t.rejectedBy(text), cancelled: t.decisions.cancelled }[kind] ?? text;
      const many = kinds.length > 1 && at[kind].length > 1;
      return { mark: MARKS[kind], text: many ? t.manyPeople(at[kind].length) : said, title: text, kind };
    });
    element.classList.add(state === "approved" ? "passed" : state);
    if (state === "pending") element.classList.add(people(at.pending).ply);
  } else if (request?.at.includes(node.id)) {
    state = "joining";
    element.classList.add("passed");
  } else if (passed) {
    state = "passed";
    element.classList.add("passed");
    const told = request.notified[node.id];
    if (told) {
      lines = [{ mark: "check", text: t.told(people(told).text) }];
    }
  }
  const spoken = request ? h("span", { class: "unseen" }, `, ${t.states[state]}`) : null;
  const tags = h(
    "span",
    { class: "tags" },
    everyone ? h("span", { class: "everyone" }, t.everyone) : null,
    at.transfers?.length ? transferTag(at.transfers, people) : null,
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

// --- Geometry. `main` runs along the process and `cross` runs across it. ---

function place(version, room, tags) {
  const nodes = new Map(version.nodes.map((node) => [node.id, node]));
  const size = (id) => SIZES[kindOf(nodes.get(id))];
  const ranks = 1 + Math.max(0, ...version.nodes.map((node) => node.place.rank));
  const lanes = 1 + Math.max(0, ...version.nodes.map((n) => n.place.lane), ...version.flows.flatMap((f) => f.via.map((p) => p.lane)));
  const fanOut = Map.groupBy(version.flows, (flow) => flow.source);

  // Flows that share their whole way are drawn as one line, so their labels go below each other.
  const wayOf = (flow) => JSON.stringify([flow.source, flow.target, flow.via]);
  const together = Map.groupBy(version.flows.filter(labelOf), wayOf);

  ruler.font = `12px ${getComputedStyle(document.body).fontFamily}`;
  const labelRoom = Array(ranks).fill(0); // the widest label in the gap after each rank
  for (const flow of version.flows.filter(labelOf)) {
    const rank = Math.min(nodes.get(flow.source).place.rank, nodes.get(flow.target).place.rank);
    const width = Math.min(150, Math.ceil(ruler.measureText(labelOf(flow)).width));
    labelRoom[rank] = Math.max(labelRoom[rank], width);
  }

  const columns = Array(ranks).fill(0);
  for (const node of version.nodes) {
    columns[node.place.rank] = Math.max(columns[node.place.rank], size(node.id).column);
  }
  // First everything grows, then the gaps take what is left.
  const least = labelRoom.slice(0, -1).map((w) => (w ? w + BEND + 22 : GAP.least));
  const sum = (numbers) => numbers.reduce((a, b) => a + b, 0);
  const needed = sum(columns) + sum(least);
  // Lanes move apart when the tags of a step would reach the slip of the one below it.
  const apart = version.nodes.flatMap((above) =>
    version.nodes
      .filter(({ place }) => place.rank === above.place.rank && place.lane > above.place.lane)
      .map(({ place }) => (SIZES.task.height + tags.get(above.id) + SLIP_HEIGHT / 2 + 4) / (place.lane - above.place.lane)),
  );
  const laneAcross = Math.max(LANE_ACROSS, ...apart);
  const tallest = (innerHeight * 0.56 - 90) / (48 + (lanes - 1) * laneAcross + 62);
  const scale = Math.max(1, Math.min(LARGEST, room / needed, tallest));
  const slack = room / scale - needed;
  const downWidth = (lanes - 1) * LANE_DOWN + SIZES.task.width;
  const across = slack >= 0 || downWidth > room + MARGIN;

  let extents = columns;
  let gaps = least;
  if (across) {
    const extra = Math.max(0, slack) / Math.max(1, least.length);
    gaps = least.map((gap) => Math.max(gap, Math.min(GAP.most, gap + extra)));
  } else {
    extents = Array(ranks).fill(0);
    for (const node of version.nodes) {
      extents[node.place.rank] = Math.max(extents[node.place.rank], size(node.id).height);
    }
    gaps = Array(Math.max(0, ranks - 1)).fill(GAP.down);
    for (const node of version.nodes) {
      const { rank } = node.place;
      if (rank < gaps.length) gaps[rank] = Math.max(gaps[rank], tags.get(node.id) + SLIP_HEIGHT);
    }
    for (const [flow, ...others] of together.values()) {
      const rank = nodes.get(flow.source).place.rank;
      if (rank < gaps.length) gaps[rank] = Math.max(gaps[rank], GAP.down + others.length * LABEL_LINE);
    }
  }

  const bands = []; // where each rank begins and ends along the process
  let edge = 0;
  extents.forEach((extent, rank) => {
    bands.push({ from: edge, to: edge + extent });
    edge += extent + (gaps[rank] ?? 0);
  });

  const pitch = across ? laneAcross : LANE_DOWN;
  const leadsBack = version.flows.some((f) => nodes.get(f.target).place.rank <= nodes.get(f.source).place.rank);
  // Half of the first lane, with room for a slip, and for a flow round the outside.
  const lead = (across ? 48 : SIZES.task.width / 2) + (leadsBack ? 40 : 0);
  const spot = ({ rank, lane }) => [(bands[rank].from + bands[rank].to) / 2, lead + lane * pitch];
  const point = ([main, cross]) => (across ? { x: main, y: cross } : { x: cross, y: main + 14 });
  const half = (id, crosswise = false) => (across !== crosswise ? size(id).width : size(id).height) / 2;

  function forwards(flow, source, target) {
    const [start, startLane] = spot(source);
    const [end, endLane] = spot(target);
    const corners = [[start + half(flow.source), startLane]];
    const stops = [source, ...flow.via, target];
    stops.slice(1).forEach((stop, index) => {
      const from = stops[index];
      const [, lane] = spot(stop);
      const [, before] = spot(from);
      if (lane === before) return;
      const early = index === 0 && fanOut.get(flow.source).length > 1;
      const bend = early ? bands[from.rank].to + BEND : bands[stop.rank].from - BEND - 4;
      corners.push([bend, before], [bend, lane]);
    });
    corners.push([end - half(flow.target) - 2, endLane]);
    return corners;
  }

  /** Only an invalid draft leads back. The flow goes round the outside, so that it shows. */
  function backwards(flow, source, target) {
    const [start, startLane] = spot(source);
    const [end, endLane] = spot(target);
    const [out, back] = [startLane - half(flow.source, true), endLane - half(flow.target, true)];
    const outside = Math.min(out, back) - 20;
    const leave = flow.source === flow.target ? start + 40 : start;
    return [[leave, out], [leave, outside], [end, outside], [end, back - 2]];
  }

  // Labels of events and gateways hang below them.
  const hangs = version.nodes.map((n) => spot(n.place)[1] + half(n.id, true) + (kindOf(n) === "task" ? tags.get(n.id) : 38));
  const breadth = across ? Math.max(0, ...hangs) : lead + (lanes - 1) * pitch + SIZES.task.width / 2;

  const paths = new Map();
  const trips = new Map();
  const labels = new Map();
  const centers = new Map(version.nodes.map((node) => [node.id, point(spot(node.place))]));
  const rests = new Map(
    version.nodes.map(({ id }) => {
      const { x, y } = centers.get(id);
      return [id, { x, y: y - size(id).height / 2 - (size(id) === SIZES.task ? 0 : 6) }];
    }),
  );
  for (const flow of version.flows) {
    const source = nodes.get(flow.source).place;
    const target = nodes.get(flow.target).place;
    const corners = target.rank > source.rank ? forwards(flow, source, target) : backwards(flow, source, target);
    const line = corners.map(point);
    paths.set(flow, rounded(line));
    trips.set(flow, trip(rests.get(flow.source), line, rests.get(flow.target), across));
    if (labelOf(flow)) {
      const [main, cross] = corners.length > 2 ? corners[2] : corners[0]; // after the first bend
      const { x, y } = point([main + (across ? 9 : 4), cross]);
      const lines = together.get(wayOf(flow));
      const line = lines.indexOf(flow);
      const first = line === 0;
      labels.set(
        flow,
        across
          ? { x, y: y - 20 - (lines.length - 1 - line) * LABEL_LINE, width: 156, first }
          : { x: x + 8, y: y + line * LABEL_LINE, width: Math.min(LANE_DOWN - 16, Math.max(100, breadth - x - 8)), first },
      );
    }
  }

  return {
    scale: across ? scale : 1,
    across,
    centers,
    rests,
    paths,
    trips,
    labels,
    width: Math.ceil(across ? edge : breadth),
    height: Math.ceil(across ? breadth : edge + 28),
  };
}

/**
 * The way of a slip: off the top of one step, along the line, and onto the top of the next, beside
 * the steps so that it does not cover their names. `lead` is how far it goes before the line.
 */
function trip(from, line, to, across) {
  const [start, end] = [line[0], line.at(-1)];
  const beside = (point, offset) => ({ x: point.x + offset, y: point.y });
  const leave = across ? [{ x: start.x + 12, y: from.y }, beside(start, 12)] : [start];
  const arrive = across ? [beside(end, -12), { x: end.x - 12, y: to.y }] : [end];
  const lead = Math.hypot(leave[0].x - from.x, leave[0].y - from.y) + (across ? Math.abs(start.y - from.y) - 12 : 0);
  return { path: rounded([from, ...leave, ...line.slice(1, -1), ...arrive, to]), lead };
}

function rounded(points) {
  const parts = [`M${points[0].x} ${points[0].y}`];
  for (let i = 1; i < points.length - 1; i++) {
    const [before, corner, after] = [points[i - 1], points[i], points[i + 1]];
    const a = towards(corner, before);
    const b = towards(corner, after);
    parts.push(`L${a.x} ${a.y}Q${corner.x} ${corner.y} ${b.x} ${b.y}`);
  }
  const last = points.at(-1);
  return `${parts.join("")}L${last.x} ${last.y}`;
}

function towards(from, to) {
  const length = Math.hypot(to.x - from.x, to.y - from.y) || 1;
  const step = Math.min(RADIUS, length / 2) / length;
  return { x: from.x + (to.x - from.x) * step, y: from.y + (to.y - from.y) * step };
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
