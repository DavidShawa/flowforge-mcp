/** Where everything on a diagram goes. `main` runs along the process and `cross` runs across it. */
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
const SLIP_HEIGHT = 20;
const BEND = 14;
const RADIUS = 8;
export const MARGIN = 28; // on each side of the sheet
const LARGEST = 1.3; // how far a small process grows to fill the canvas

const ruler = document.createElement("canvas").getContext("2d");

export const kindOf = (node) =>
  node.type.endsWith("Task") ? "task" : node.type.endsWith("Gateway") ? "gateway" : "event";

export const labelOf = (flow) => flow.condition ?? (flow.is_default ? t.otherwise : null);

/**
 * Places a version in `room` pixels across. `tags` says how far the tags of each step reach below it.
 * Everything is in the pixels of the sheet, before `scale`.
 */
export function place(version, room, tags) {
  const nodes = new Map(version.nodes.map((node) => [node.id, node]));
  const size = (id) => SIZES[kindOf(nodes.get(id))];
  const ranks = 1 + Math.max(0, ...version.nodes.map((node) => node.place.rank));
  const via = version.flows.flatMap((flow) => flow.via);
  const lanes = 1 + Math.max(0, ...version.nodes.map((node) => node.place.lane), ...via.map((stop) => stop.lane));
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
      .map(({ place }) => {
        const room = SIZES.task.height + tags.get(above.id) + SLIP_HEIGHT / 2 + 4;
        return room / (place.lane - above.place.lane);
      }),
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
  const hangs = version.nodes.map(
    (node) => spot(node.place)[1] + half(node.id, true) + (kindOf(node) === "task" ? tags.get(node.id) : 38),
  );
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
          : {
              x: x + 8,
              y: y + line * LABEL_LINE,
              width: Math.min(LANE_DOWN - 16, Math.max(100, breadth - x - 8)),
              first,
            },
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
