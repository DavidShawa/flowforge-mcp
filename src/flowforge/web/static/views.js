import { t } from "./words.js";

const NAMES = { "#calls": "calls", "#load": "load" }; // any other address belongs to the board
const $ = (id) => document.getElementById(id);

const named = () => NAMES[location.hash] ?? "board";
let view = named();

/** "board", which has the stage, "calls" or "load". */
export const openedView = () => view;

/** Shows the view that the address asks for. */
export function openView() {
  view = named();
  for (const [name, section] of [["board", "stage"], ["calls", "calls"], ["load", "load"]]) {
    $(section).hidden = name !== view;
    $(`view-${name}`).setAttribute("aria-current", name === view);
  }
  if (view !== "board") document.title = `${t[view]} · Flowforge`;
}

/** Whether the address leads somewhere without naming a process or a request. */
export const isView = () => location.hash === "" || location.hash in NAMES;

/** The other views keep their own address while the stage behind them follows the news. */
export function writeAddress(text) {
  if (view === "board") history.replaceState(null, "", text);
}
