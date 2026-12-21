import { decisionMark, drawDiagram, holder, signature, standings } from "./diagram.js";
import { h, icon, render } from "./dom.js";
import { allOf, anyOf, sentence, switchLanguage, t } from "./words.js";

const $ = (id) => document.getElementById(id);
const clock = new Intl.DateTimeFormat("en-GB", { timeStyle: "medium" });

let board = null;
let selected = null; // {kind: "process", key, version} or {kind: "request", id}
let drawn = { key: null, nodes: new Set() };
let drawing = 0; // counts drawings, so that an older one can tell it has been replaced
const unseen = new Set();

// --- Changes from the server ---

const MOST_WAITING = 2; // when an agent is faster than the diagram, catch up instead of playing
let waiting = 0;
let changes = Promise.resolve();
const source = new EventSource("events");
source.onopen = () => connection("live");
source.onerror = () => connection("lost");
source.onmessage = ({ data }) => {
  const next = JSON.parse(data);
  waiting += 1;
  changes = changes
    .then(() => receive(next))
    .catch(console.error)
    .finally(() => (waiting -= 1));
};

function connection(state) {
  $("connection").dataset.state = state;
  $("connection").textContent = t[state];
}

/** The words that are always on the page. The rest is written when it is drawn. */
function writeShell() {
  document.documentElement.lang = t.language;
  for (const element of document.querySelectorAll("[data-text]")) {
    element.textContent = t[element.dataset.text];
  }
  $("nav").setAttribute("aria-label", t.lists);
  $("jump").setAttribute("aria-label", t.show);
  [$("language").textContent, $("language").lang] = t.other;
  connection($("connection").dataset.state);
}

writeShell();
$("language").addEventListener("click", () => {
  switchLanguage();
  writeShell();
  if (!board) return;
  drawLists();
  drawStage();
});

async function receive(next) {
  const previous = board;
  board = next;
  const news = previous ? newsSince(previous) : [];
  if (!news) {
    unseen.clear(); // the database was reset
    selected = null;
    history.replaceState(null, "", location.pathname);
  }
  const subjects = (news ?? []).map((entry) => [entry, subjectOf(entry)]);
  const shown = subjects.filter(([entry, subject]) => subject && !entry.lookup);
  if ($("follow").checked && shown.length) {
    select(shown.at(-1)[1], { quietly: true });
  }
  if (!selected || !exists(selected)) selected = fromAddress() ?? latest();
  for (const [entry, subject] of shown) {
    if (!t.nothingCreated[deedOf(entry)] && address(subject) !== address(selected)) unseen.add(address(subject));
  }
  const route = shown
    .filter(([entry]) => selected?.kind === "request" && entry.request_id === selected.id)
    .flatMap(([entry]) => entry.route);

  drawLists(news ?? []);
  await drawStage(waiting > MOST_WAITING ? [] : route);
}

/** Entries that were not there before, oldest first. Null when the history is not the same one. */
function newsSince(previous) {
  const last = previous.activity[0];
  if (!last) return board.activity.toReversed();
  const kept = board.activity.find((entry) => entry.id === last.id);
  if (kept ? kept.at !== last.at : (board.activity[0]?.id ?? 0) < last.id) return null;
  return board.activity.filter((entry) => entry.id > last.id).toReversed();
}

// --- What is on the stage ---

const processOf = (key) => board.processes.find((process) => process.key === key);
const requestOf = (id) => board.requests.find((request) => request.id === id);
const versionOf = (process, no) => process?.versions.find((version) => version.version_no === no);

function address(subject) {
  if (!subject) return "#";
  return subject.kind === "request"
    ? `#request/${subject.id}`
    : `#process/${subject.key}/${subject.version}`;
}

function fromAddress() {
  const [kind, id, version] = location.hash.slice(1).split("/");
  const subject =
    kind === "request" ? { kind, id } : { kind: "process", key: id, version: Number(version) };
  return id && exists(subject) ? subject : null;
}

const exists = (subject) =>
  subject.kind === "request"
    ? Boolean(requestOf(subject.id))
    : Boolean(versionOf(processOf(subject.key), subject.version));

function processSubject(process, version) {
  const wanted = version ?? process.current_version ?? process.versions[0].version_no;
  return { kind: "process", key: process.key, version: wanted };
}

function subjectOf(entry) {
  if (entry.request_id) {
    const subject = { kind: "request", id: entry.request_id };
    return exists(subject) ? subject : null;
  }
  const process = processOf(entry.process_key);
  if (!process) return null;
  const known = versionOf(process, entry.version_no) ? entry.version_no : null;
  return processSubject(process, known ?? process.versions[0].version_no);
}

function latest() {
  const subjects = board.activity.map(subjectOf);
  const [request] = board.requests;
  const [process] = board.processes;
  return (
    subjects.find(Boolean) ??
    (request ? { kind: "request", id: request.id } : process ? processSubject(process) : null)
  );
}

function select(subject, { quietly = false } = {}) {
  selected = subject;
  unseen.delete(address(subject));
  if (quietly) history.replaceState(null, "", address(subject));
}

/** A link was followed, so stop moving the page away from what was asked for. */
addEventListener("hashchange", () => {
  const subject = board && fromAddress();
  if (!subject) return;
  $("follow").checked = false;
  select(subject);
  drawLists();
  drawStage();
});

$("follow").addEventListener("change", ({ target }) => {
  if (!target.checked || !board) return;
  const subject = latest();
  if (subject) select(subject, { quietly: true });
  drawLists();
  drawStage();
});
$("lookups").addEventListener("change", () => board && drawActivity());
$("jump").addEventListener("change", ({ target }) => (location.hash = target.value));

let width = 0;
new ResizeObserver(([entry]) => {
  if (entry.contentRect.width === width) return;
  width = entry.contentRect.width;
  if (board) drawStage();
}).observe($("canvas"));

// --- People ---

const plyOf = (departmentId) => {
  const index = Object.keys(board.departments).indexOf(departmentId);
  return index >= 0 && index < 4 ? `ply-${index}` : "ply-mixed";
};
const nameOf = (id) => board.people[id]?.name ?? id;

/** Who acts at a step, as the definition puts it. */
function assignee(rule) {
  switch (rule?.kind) {
    case "applicant":
      return t.applicant;
    case "applicant_manager":
      return t.applicantsManager;
    case "role":
      return t.role(rule.role);
    case "user":
      return nameOf(rule.user_id);
  }
  return null;
}

/** Names of the people, and their department and its ply when they share one. */
function people(ids, everyone = false) {
  const plies = new Set(ids.map((id) => plyOf(board.people[id]?.department_id)));
  const whole = (name) => name.replaceAll(" ", "\u00a0"); // lines break between names, not in them
  return {
    text:
      ids.length > 3
        ? t.manyPeople(ids.length)
        : (everyone ? allOf : anyOf)(ids.map((id) => whole(nameOf(id)))),
    ply: plies.size === 1 ? [...plies][0] : "ply-mixed",
    department: plies.size === 1 ? board.departments[board.people[ids[0]]?.department_id] : null,
  };
}

// --- Rail ---

function drawLists(news = []) {
  drawNavigation();
  drawActivity();
  drawNotice();
  const said = news.filter((entry) => !entry.lookup).at(-1);
  if (said) $("announce").textContent = describe(said).map((part) => part.textContent ?? part).join("");
}

function drawNavigation() {
  const open = board.requests.filter((request) => request.status !== "completed");
  const done = board.requests.filter((request) => request.status === "completed");
  const groups = [
    [t.processes, board.processes.map(processLink), t.noProcesses],
    [t.inProgress, open.map(requestLink), t.noRequests],
    [t.completed, done.map(requestLink), null],
  ];
  render(
    $("nav"),
    groups.map(([title, links, none]) =>
      links.length || none
        ? h(
            "section",
            {},
            h("h2", {}, title),
            links.length ? h("ul", {}, links) : h("p", { class: "none" }, none),
          )
        : null,
    ),
    board.older_requests
      ? h("p", { class: "none" }, t.olderRequests(number(board.older_requests)))
      : null,
  );

  const option = (subject, text) =>
    h("option", { value: address(subject), selected: address(subject) === address(selected) }, text);
  $("jump").replaceChildren(
    h("optgroup", { label: t.processes }, board.processes.map((p) => option(shownVersion(p), p.name))),
    h("optgroup", { label: t.requests }, board.requests.map((r) => option({ kind: "request", id: r.id }, `${r.id} ${subjectLine(r)}`))),
  );
  $("jump").disabled = !board.processes.length;
}

/** The version that is open, so that its process stays marked in the lists. */
function shownVersion(process) {
  const open = selected?.kind === "process" && selected.key === process.key;
  return open ? selected : processSubject(process);
}

function railLink(subject, isNew, ...content) {
  const here = address(subject) === address(selected);
  return h(
    "li",
    {},
    h(
      "a",
      { href: address(subject), "aria-current": here ? "true" : null },
      ...content,
      isNew ? h("span", { class: "new" }, h("span", { class: "unseen" }, t.changed)) : null,
    ),
  );
}

function processLink(process) {
  const isNew = process.versions.some((v) =>
    unseen.has(address({ kind: "process", key: process.key, version: v.version_no })),
  );
  const draft = process.versions.find((version) => version.status === "draft");
  const state = [
    process.current_version ? t.version(process.current_version) : null,
    draft ? (process.current_version ? t.newDraft : t.draft) : null,
  ];
  return railLink(
    shownVersion(process),
    isNew,
    h("span", { class: "name" }, process.name),
    h("span", { class: "sub" }, state.filter(Boolean).join(t.comma)),
  );
}

function requestLink(request) {
  const subject = { kind: "request", id: request.id };
  const having = request.status === "returned" ? [people([request.applicant_id])] : holders(request);
  const plies = having.map(({ ply }) => h("span", { class: `swatch ${ply}` }));
  return railLink(
    subject,
    unseen.has(address(subject)),
    h("span", { class: "name" }, h("span", { class: "id" }, request.id), ` ${subjectLine(request)}`),
    h("span", { class: "sub" }, plies, standing(request)),
  );
}

/** The first thing on the form says best what a request is about. */
const subjectLine = (request) => text(Object.values(request.form)[0] ?? "");

/** Every step that waits, with who has the request there. */
function holders(request) {
  const nodes = new Set(request.tasks.filter((t) => t.status === "pending").map((t) => t.node_id));
  return [...nodes].map((id) => ({ id, ...holder(request, id, people) }));
}

function standing(request) {
  if (request.status === "completed") return t.completed;
  if (request.status === "returned") return t.returnedTo(nameOf(request.applicant_id));
  const departments = holders(request).map(({ ply }) => {
    const index = Number(ply.at(-1));
    return Number.isNaN(index) ? t.severalDepartments : Object.values(board.departments)[index];
  });
  return t.holder(allOf([...new Set(departments)]));
}

// --- Stage ---

async function drawStage(route = []) {
  const mine = ++drawing;
  const canvas = $("canvas");
  canvas.removeAttribute("aria-busy");
  $("stage").classList.toggle("empty", !selected);
  if (!selected) return drawEmpty(canvas);

  const request = selected.kind === "request" ? requestOf(selected.id) : null;
  const process = processOf(request?.process_key ?? selected.key);
  const version = versionOf(process, request?.version_no ?? selected.version);
  document.title = `${request?.id ?? process.name} · Flowforge`;
  if (request) {
    drawRequest(request, process, version);
    const ends = version.flows.filter((flow) => request.taken.includes(flow.id));
    request.passed = new Set(ends.flatMap((flow) => [flow.source, flow.target]));
  } else {
    drawProcess(process, version);
  }

  const known = !request && drawn.key === process.key ? drawn.nodes : null;
  drawn = { key: request ? null : process.key, nodes: new Set(version.nodes.map(signature)) };
  canvas.classList.toggle("draft", version.status === "draft");
  const stopped = () => mine !== drawing;
  const played = drawDiagram(canvas, {
    version,
    request,
    people,
    assignee,
    refusal: request && refusalOn(request),
    route,
    known,
    legend: legend(),
    stopped,
  });
  markProblems(canvas, version);
  if (!version.nodes.length) render(canvas, h("p", { class: "start" }, t.noSteps));
  await played;
}

function legend() {
  const entries = Object.entries(board.departments).map(([id, name]) =>
    h("li", {}, h("span", { class: `swatch ${plyOf(id)}` }), name),
  );
  return h("div", { class: "legend" }, h("p", {}, t.departmentColours), h("ul", {}, entries));
}

function drawEmpty(canvas) {
  document.title = "Flowforge";
  render($("heading"), h("h1", {}, t.emptyTitle));
  const copy = h("button", { type: "button" }, t.copy);
  copy.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(t.prompt);
      copy.textContent = t.copied;
    } catch {
      copy.textContent = t.copyFailed;
    }
  });
  render(
    canvas,
    h(
      "div",
      { class: "start" },
      h("p", {}, t.emptyLead),
      h("blockquote", {}, t.prompt),
      copy,
    ),
  );
  render($("details"));
}

function drawRequest(request, process, version) {
  const applicant = board.people[request.applicant_id];
  const stepName = (id) => version.nodes.find((node) => node.id === id).name;
  const chips = {
    running: () =>
      holders(request).map(({ id, ply }) => h("span", { class: `chip ${ply}` }, t.waitingFor(stepName(id)))),
    returned: () =>
      h("span", { class: `chip ${plyOf(applicant.department_id)}` }, icon("returned"), standing(request)),
    completed: () => h("span", { class: "chip" }, icon("check"), t.completed),
  }[request.status]();
  const round = request.round > 1 ? h("span", { class: "chip" }, t.round(request.round)) : null;
  const rejected = request.tasks.find((task) => task.id === request.returned_by);
  render(
    $("heading"),
    h("h1", {}, request.id, h("span", { class: "chips" }, chips, round)),
    h(
      "p",
      {},
      sentence(t.origin, {
        applicant: applicant.name,
        department: board.departments[applicant.department_id],
        process: h("a", { href: address(processSubject(process, version.version_no)) }, process.name),
        version: String(version.version_no),
      }),
    ),
    rejected
      ? h(
          "div",
          { class: "rejection" },
          h(
            "p",
            {},
            sentence(t.rejection, {
              who: h("strong", {}, nameOf(rejected.acted_by)),
              step: stepName(rejected.node_id),
              applicant: applicant.name,
            }),
          ),
          h("p", {}, t.quote(rejected.comment)),
        )
      : null,
    h(
      "dl",
      { class: "form" },
      Object.entries(request.form).map(([name, value]) =>
        h("div", {}, h("dt", {}, words(name)), h("dd", {}, text(value))),
      ),
    ),
  );

  /** The transfers of a task, without those that an earlier round already lists. */
  const handovers = (task) =>
    task.transfers.filter((transfer, index) => {
      const same = (other) => JSON.stringify(other.transfers[index]) === JSON.stringify(transfer);
      return !request.tasks.some((other) => other.round < task.round && other.node_id === task.node_id && same(other));
    });
  const row = (task) => {
    const { text: names, ply } = people(task.acted_by ? [task.acted_by] : task.candidates);
    const decision = h(
      "tr",
      {},
      h("th", { scope: "row" }, stepName(task.node_id)),
      h("td", {}, h("span", { class: "person" }, h("span", { class: `swatch ${ply}` }), names)),
      h("td", {}, h("span", { class: `decision ${task.status}` }, decisionMark(task.status), t.decisions[task.status])),
      h("td", {}, task.comment ?? ""),
    );
    return [decision, ...handovers(task).map(transferRow)];
  };
  const rounds = [...Map.groupBy(request.tasks, (task) => task.round)].map(([no, tasks]) => [
    request.round > 1 ? h("tr", { class: "round" }, h("th", { colspan: 4, scope: "rowgroup" }, t.round(no))) : null,
    ...tasks.flatMap(row),
  ]);
  render($("details"), h("h2", {}, t.approvals), countersigns(request, version), reminded(request), table(t.approvalColumns, ...rounds));
}

function transferRow({ from_user_id, to_user_id, comment }) {
  const names = { from: nameOf(from_user_id), to: h("strong", {}, nameOf(to_user_id)) };
  const note = comment ? [t.colon, t.quote(comment)] : [];
  return h("tr", { class: "transferred" }, h("td", { colspan: 4 }, sentence(t.transferred, names), note));
}

/** How often the applicant has reminded the approvers, when last, and whom. */
function reminded({ applicant_id, reminders }) {
  if (!reminders.length) return null;
  const { reminded_at, recipients } = reminders.at(-1);
  const places = {
    applicant: nameOf(applicant_id),
    people: people(recipients, true).text,
    time: h("time", { datetime: reminded_at }, moment(new Date(reminded_at))),
  };
  return h("p", { class: "standing" }, sentence(t.reminded(reminders.length), places));
}

/** Who has approved each countersigned step that is open now, and who still has to. */
function countersigns(request, version) {
  return version.nodes
    .filter((node) => node.completion === "all")
    .map((node) => ({ name: node.name, ...standings(request, node.id) }))
    .filter(({ pending }) => pending.length)
    .map(({ name, approved, pending }) =>
      h(
        "p",
        { class: "standing" },
        sentence(t.countersign, {
          step: h("strong", {}, name),
          approved: approved.length ? allOf(approved.map(nameOf)) : t.nobodyYet,
          awaited: allOf(pending.map(nameOf)),
        }),
      ),
    );
}

function drawProcess(process, version) {
  const name = (v) =>
    v.status === "draft"
      ? t.draftOf(v.version_no)
      : v.version_no === process.current_version
        ? t.versionInUse(v.version_no)
        : t.version(v.version_no);
  render(
    $("heading"),
    h("h1", {}, process.name),
    process.versions.length === 1
      ? h("p", {}, name(version))
      : h(
      "nav",
      { class: "versions", "aria-label": t.versions },
      process.versions.map((v) =>
        h(
          "a",
          {
            href: address(processSubject(process, v.version_no)),
            "aria-current": v === version ? "true" : null,
          },
          name(v),
        ),
      ),
    ),
  );

  const type = (field) =>
    field.options
      ? t.oneOf(anyOf(field.options))
      : typeof field.min === "number"
        ? t.atLeast(t.types[field.type], number(field.min))
        : t.types[field.type];
  const rows = version.form.map((field) =>
    h(
      "tr",
      {},
      h("th", { scope: "row" }, words(field.name)),
      h("td", {}, type(field)),
      h("td", {}, field.required ? t.yes : t.no),
    ),
  );
  render(
    $("details"),
    version.issues.length
      ? [
          h("h2", {}, t.problems(version.issues.length)),
          h(
            "ul",
            { class: "problems" },
            version.issues.map((issue) =>
              h("li", {}, icon("refused"), h("span", {}, t.issue(issue, whereIs(issue, version)), " ", h("code", {}, issue.code))),
            ),
          ),
        ]
      : null,
    h("h2", {}, t.form),
    rows.length ? table(t.formColumns, rows) : h("p", {}, t.noFields),
  );
}

/** What an issue is about, in words that can be found on the diagram. Null when it is not there. */
function whereIs(issue, version) {
  const nameAt = (id) => version.nodes.find((node) => node.id === id)?.name;
  const flow = version.flows.find((one) => one.id === issue.element_id);
  if (!flow) {
    const name = nameAt(issue.element_id);
    return name ? t.step(name) : null;
  }
  return t.branch(flow.condition ?? (flow.is_default ? t.otherwise : null), nameAt(flow.source), nameAt(flow.target));
}

function markProblems(canvas, version) {
  const ids = new Set(version.issues.map((issue) => issue.element_id));
  for (const element of canvas.querySelectorAll("[data-id]")) {
    element.classList.toggle("wrong", ids.has(element.dataset.id));
  }
}

function table(heads, ...groups) {
  const head = h("tr", {}, heads.map((text) => h("th", { scope: "col" }, text)));
  return h("div", { class: "scroll" }, h("table", {}, h("thead", {}, head), groups.map((rows) => h("tbody", {}, rows))));
}

// --- Activity ---

const refused = (entry) => entry?.outcome === "denied" || entry?.outcome === "failed";
const latestCall = (matches = () => true) =>
  board.activity.find((entry) => !entry.lookup && matches(entry));

/** The newest call, for as long as it is one that was refused. */
function drawNotice() {
  const entry = latestCall();
  render($("notice"), refused(entry) ? [icon("refused"), h("span", {}, describe(entry))] : null);
}

/** Who was refused at which step, when that is the last thing that happened to the request. */
function refusalOn(request) {
  const entry = latestCall((one) => one.request_id === request.id);
  if (!refused(entry)) return null;
  const nodeId = request.tasks.find((task) => task.id === entry.task_id)?.node_id;
  return { nodeId, text: t.refusedHere(nameOf(entry.actor_id)) };
}

/** Which words tell what a call did. Two tools do something different in one case. */
function deedOf(entry) {
  if (entry.is_replay) return "repeated_start";
  if (entry.tool === "get_audit_log" && entry.request_id) return "get_request_audit_log";
  return entry.tool;
}

function describe(entry) {
  const subject = subjectOf(entry);
  const name =
    entry.request_id ?? processOf(entry.process_key)?.name ?? entry.process_key ?? t.unnamed;
  const places = {
    who: h("strong", {}, nameOf(entry.actor_id)),
    what: subject ? h("a", { href: address(subject) }, name) : name,
    version: String(entry.version_no),
    to: h("strong", {}, people(entry.to, true).text),
  };
  const [did, act] = t.deeds[deedOf(entry)];
  return sentence(entry.outcome === "ok" ? did : t.outcomes[entry.outcome].replace("{act}", act), places);
}

function drawActivity() {
  const entries = board.activity.filter((entry) => $("lookups").checked || !entry.lookup);
  render(
    $("activity"),
    entries.length
      ? entries.map((entry, index) => [dayBefore(entry, entries[index - 1]), activityRow(entry)])
      : h("li", { class: "none" }, t.noActivity),
  );
}

/** A heading for a day, unless it is today or the entry above already has it. */
function dayBefore(entry, above) {
  const day = new Date(entry.at).toDateString();
  if (day === (above ? new Date(above.at) : new Date()).toDateString()) return null;
  const date = new Intl.DateTimeFormat(t.language, { dateStyle: "full" }).format(new Date(entry.at));
  return h("li", { class: "day" }, date);
}

/** What a resubmission changed on the form: each field with its old and its new value. */
function formChanges(changes) {
  const value = (one) => (one === null ? h("span", { class: "empty" }, t.empty) : h("span", {}, text(one)));
  const lines = Object.entries(changes).map(([name, { before, after }]) =>
    h(
      "p",
      { class: "change" },
      `${words(name)}${t.colon}`,
      value(before),
      icon("arrow"),
      h("span", { class: "unseen" }, ` ${t.becomes} `),
      h("strong", {}, value(after)),
    ),
  );
  return lines.length ? lines : h("p", { class: "change" }, t.unchanged);
}

function activityRow(entry) {
  const wasRefused = refused(entry);
  const nothing = entry.outcome === "ok" && t.nothingCreated[deedOf(entry)];
  const initials = nameOf(entry.actor_id).split(" ").map((word) => word[0]).join("");
  const ply = plyOf(board.people[entry.actor_id]?.department_id);
  return h(
    "li",
    { class: wasRefused ? "refused" : null },
    h("span", { class: `badge ${ply}`, "aria-hidden": "true" }, initials),
    h(
      "div",
      {},
      h("p", {}, describe(entry)),
      entry.comment ? h("p", { class: "comment" }, t.quote(entry.comment)) : null,
      entry.changes ? formChanges(entry.changes) : null,
      nothing ? h("p", {}, nothing) : null,
      h("p", { class: "call" }, wasRefused ? icon("refused") : null, h("code", {}, entry.error_code ? `${entry.tool} ${entry.error_code}` : entry.tool)),
    ),
    h("time", { datetime: entry.at }, clock.format(new Date(entry.at))),
  );
}

// --- Words ---

/** The time, and the day as well unless it is today. */
const moment = (at) => {
  const day = new Intl.DateTimeFormat(t.language, { dateStyle: "medium" }).format(at);
  return at.toDateString() === new Date().toDateString() ? clock.format(at) : `${day} ${clock.format(at)}`;
};
const number = (value) => value.toLocaleString("en-US", { maximumFractionDigits: 20 });
const words = (name) => name.charAt(0).toUpperCase() + name.slice(1).replaceAll("_", " ");

function text(value) {
  if (typeof value === "number") return number(value);
  if (typeof value === "boolean") return value ? t.yes : t.no;
  return value;
}
