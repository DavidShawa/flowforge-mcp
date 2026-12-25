import { t } from "./words.js";

const CALLS = "#calls";
const $ = (id) => document.getElementById(id);

let calls = location.hash === CALLS;

/** Whether the list of calls is open, and not the stage. */
export const onCalls = () => calls;

/** Shows the view that the address asks for. An address without a view of its own has the stage. */
export function openView() {
  calls = location.hash === CALLS;
  $("stage").hidden = calls;
  $("calls").hidden = !calls;
  $("view-board").setAttribute("aria-current", !calls);
  $("view-calls").setAttribute("aria-current", calls);
  if (calls) document.title = `${t.calls} · Flowforge`;
}

/** Whether the address leads somewhere without naming a process or a request. */
export const isView = () => location.hash === "" || location.hash === CALLS;

/** The list of calls keeps its own address while the stage behind it follows the news. */
export function writeAddress(text) {
  if (!calls) history.replaceState(null, "", text);
}
