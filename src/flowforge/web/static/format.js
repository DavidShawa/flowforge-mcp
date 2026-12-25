import { t } from "./words.js";

export const clock = new Intl.DateTimeFormat("en-GB", { timeStyle: "medium" });

/** The time, and the day as well unless it is today. */
export const moment = (at) => {
  const day = new Intl.DateTimeFormat(t.language, { dateStyle: "medium" }).format(at);
  return at.toDateString() === new Date().toDateString() ? clock.format(at) : `${day} ${clock.format(at)}`;
};

export const number = (value) => value.toLocaleString("en-US", { maximumFractionDigits: 20 });

export function duration(ms) {
  if (ms >= 1000) return `${(ms / 1000).toFixed(2)} s`;
  return `${ms.toFixed(ms < 0.1 ? 3 : ms < 10 ? 2 : 1)} ms`; // looking up a role takes 0.004 ms
}

export const size = (bytes) => (bytes < 1000 ? `${bytes} B` : `${(bytes / 1000).toFixed(1)} kB`);
