import { t } from "./words.js";

const MOST_WAITING = 2; // when an agent is faster than the diagram, catch up instead of playing

/**
 * Gives every new board to `receive`, one after the other. The second argument tells whether so many
 * are waiting that this one should be drawn at once.
 */
export function follow(receive) {
  let waiting = 0;
  let changes = Promise.resolve();
  const source = new EventSource("events");
  source.onopen = () => showConnection("live");
  source.onerror = () => showConnection("lost");
  source.onmessage = ({ data }) => {
    const next = JSON.parse(data);
    waiting += 1;
    changes = changes
      .then(() => receive(next, () => waiting > MOST_WAITING))
      .catch(console.error)
      .finally(() => (waiting -= 1));
  };
}

/** Without a state, the same one in the language of now. */
export function showConnection(state) {
  const sign = document.getElementById("connection");
  sign.dataset.state = state ?? sign.dataset.state;
  sign.textContent = t[sign.dataset.state];
}
