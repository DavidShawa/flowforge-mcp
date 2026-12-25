/** The strip below the diagram: it goes through the steps of a request, or the paths of a process. */
import { h, icon, render } from "./dom.js";
import { t } from "./words.js";

const PAUSE_MS = 1100; // after a step, so that there is time to read what it was
const $ = (id) => document.getElementById(id);

let shown = null; // what showPlayer was last given
let run = 0; // counts the times that it was started or stopped
let playing = false;

/**
 * `place` is one of the numbers from `first` to `last`. `go` moves to another one, and its second
 * argument tells whether the slip should travel there. With `runsOn`, play goes on to the last.
 */
export function showPlayer(options) {
  shown = options;
  const { first, last, place, text, said, name } = options;
  $("player").hidden = false;
  Object.assign($("position"), { min: first, max: last, value: place, disabled: first === last });
  $("position").setAttribute("aria-label", name);
  $("position").setAttribute("aria-valuetext", text);
  $("position").style.setProperty("--done", last > first ? (place - first) / (last - first) : 1);
  $("place").textContent = text;
  render($("said"), said);
  for (const [id, sign, label, off] of [
    ["back", "back", t.back, place === first],
    ["on", "on", t.on, place === last],
  ]) {
    $(id).replaceChildren(icon(sign));
    $(id).setAttribute("aria-label", label);
    $(id).title = label;
    $(id).disabled = off;
  }
  label();
}

export function hidePlayer() {
  stop();
  shown = null;
  $("player").hidden = true;
}

export function stop() {
  run += 1;
  playing = false;
  if (shown) label();
}

function label() {
  $("play").replaceChildren(icon(playing ? "pause" : "play"), h("span", {}, playing ? t.pause : shown.play));
}

async function play() {
  if (playing) return stop();
  if (!shown.runsOn) return shown.go(shown.place, true);
  const mine = ++run;
  playing = true;
  let next = shown.place === shown.last ? shown.first : shown.place + 1;
  for (; next <= shown.last; next++) {
    await shown.go(next, true);
    if (next < shown.last) await new Promise((done) => setTimeout(done, PAUSE_MS));
    if (mine !== run) return;
  }
  stop();
}

function moveTo(place, moving) {
  stop();
  shown.go(place, moving);
}

$("play").addEventListener("click", play);
$("back").addEventListener("click", () => moveTo(shown.place - 1, false));
$("on").addEventListener("click", () => moveTo(shown.place + 1, true));
$("position").addEventListener("input", ({ target }) => moveTo(Number(target.value), false));
