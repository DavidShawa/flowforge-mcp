// What the page holds of the board, as large as the snapshot of the server.
const MOST_REQUESTS = 100;
const MOST_ACTIVITY = 200;

/**
 * The board with the changes of a delta, or null when the delta belongs to another history, because
 * the database was reset while the connection was lost. Neither argument is changed.
 */
export function applied(board, delta) {
  if (board.activity[0]?.at !== delta.after) return null;
  return {
    ...board,
    processes: delta.processes.reduce(withProcess, board.processes),
    requests: merged(delta.requests, board.requests, (request) => request.id, isNewer).slice(0, MOST_REQUESTS),
    older_requests: delta.older_requests,
    activity: newest([...delta.activity, ...board.activity]),
  };
}

/** The calls to list, newest first. */
export const listed = (activity, withLookups) =>
  activity.filter((entry) => withLookups || !entry.lookup).slice(0, MOST_ACTIVITY);

/** What either list needs, so that look-ups never push out a call that did something. */
function newest(activity) {
  const kept = new Set([...listed(activity, true), ...listed(activity, false)]);
  return activity.filter((entry) => kept.has(entry));
}

/** The changed ones in place of the old ones with the same key, in order. */
function merged(changed, old, keyOf, isBefore) {
  const replaced = new Set(changed.map(keyOf));
  const kept = old.filter((one) => !replaced.has(keyOf(one)));
  return [...changed, ...kept].sort((a, b) => (isBefore(a, b) ? -1 : 1));
}

/** REQ-10000 is newer than REQ-9999. */
const isNewer = (a, b) => (a.id.length === b.id.length ? a.id > b.id : a.id.length > b.id.length);

function withProcess(processes, changed) {
  const old = processes.find((process) => process.key === changed.key);
  const versions = merged(
    changed.versions,
    old?.versions ?? [],
    (version) => version.version_no,
    (a, b) => a.version_no > b.version_no,
  );
  return merged([{ ...changed, versions }], processes, (process) => process.key, (a, b) => a.key < b.key);
}
