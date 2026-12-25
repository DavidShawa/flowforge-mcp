const SVG = "http://www.w3.org/2000/svg";

/** An element. Text always goes in as text, because an agent wrote most of it. */
export function h(tag, attributes = {}, ...children) {
  return fill(document.createElement(tag), attributes, children);
}

export function s(tag, attributes = {}, ...children) {
  return fill(document.createElementNS(SVG, tag), attributes, children);
}

function fill(element, attributes, children) {
  for (const [name, value] of Object.entries(attributes)) {
    if (value !== null && value !== undefined && value !== false) {
      element.setAttribute(name, value === true ? "" : value);
    }
  }
  element.append(...children.flat().filter((child) => child !== null && child !== undefined));
  return element;
}

const ICONS = {
  check: ["m3.5 8.5 3 3 6-7"],
  person: ["M8 8.2a2.7 2.7 0 1 0 0-5.4 2.7 2.7 0 0 0 0 5.4Z", "M2.8 13.6c.6-2.4 2.6-3.6 5.2-3.6s4.6 1.2 5.2 3.6"],
  mail: ["M2 4h12v8.5H2z", "m2.3 4.5 5.7 4.5 5.7-4.5"],
  choice: ["m5 5 6 6", "m11 5-6 6"],
  cancelled: ["M3.5 8h9"],
  returned: ["M3 6h6.5a3.5 3.5 0 0 1 0 7H6", "m6 3-3 3 3 3"],
  arrow: ["M3 8h10", "m9.5 4.5 3.5 3.5-3.5 3.5"],
  play: ["M5 3.5v9l7.5-4.5z"],
  pause: ["M5.5 4v8", "M10.5 4v8"],
  back: ["m10 3.5-4.5 4.5 4.5 4.5"],
  on: ["m6 3.5 4.5 4.5-4.5 4.5"],
  parallel: ["M8 3.5v9", "M3.5 8h9"],
  refused: ["M8 14A6 6 0 1 0 8 2a6 6 0 0 0 0 12Z", "m3.9 3.9 8.2 8.2"],
};

export function icon(name) {
  const paths = ICONS[name].map((d) => s("path", { d }));
  return s("svg", { class: "icon", viewBox: "0 0 16 16", "aria-hidden": "true" }, paths);
}

/** Replaces what is inside, and gives the focus back to the element with the same address. */
export function render(container, ...children) {
  const focused = container.contains(document.activeElement) ? document.activeElement : null;
  const address = focused?.getAttribute("href");
  container.replaceChildren(...children.flat(2).filter(Boolean));
  if (address) {
    container.querySelector(`[href="${CSS.escape(address)}"]`)?.focus({ preventScroll: true });
  }
}
