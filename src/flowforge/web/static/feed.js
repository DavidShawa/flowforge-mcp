import { applied } from "./board.js";
import { t } from "./words.js";

const MOST_WAITING = 2; // when an agent is faster than the diagram, catch up instead of playing

/**
 * Gives every new board to `receive`, one after the other. The second argument tells whether so many
 * are waiting that this one should be drawn at once.
 */
export function follow(receive) {
  let waiting = 0;
  let changes = Promise.resolve();
  let board = null; // the newest one, which may still be waiting

  function show(next) {
    board = next;
    waiting += 1;
    changes = changes
      .then(() => receive(next, () => waiting > MOST_WAITING))
      .catch(console.error)
      .finally(() => (waiting -= 1));
  }

  function connect() {
    // After a lost connection, the browser tells the server the id of the last frame.
    const source = new EventSource("events");
    source.onopen = () => showConnection("live");
    source.onerror = () => showConnection("lost");
    source.addEventListener("snapshot", ({ data }) => show(JSON.parse(data)));
    source.addEventListener("delta", ({ data }) => {
      const delta = JSON.parse(data);
      const next = applied(board, delta);
      if (next) {
        if (delta.activity.length) show(next);
        return;
      }
      source.close();
      connect(); // without an id, so it starts with a snapshot
    });
  }

  connect();
}

/** Without a state, the same one in the language of now. */
export function showConnection(state) {
  const sign = document.getElementById("connection");
  sign.dataset.state = state ?? sign.dataset.state;
  sign.textContent = t[sign.dataset.state];
}
