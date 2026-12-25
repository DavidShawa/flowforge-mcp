const answers = new WeakMap();

/**
 * What the server says at `url` about a request or a version of the board. It is asked once, and
 * again after a change, because then the board has a new object for it.
 */
export function answerAbout(subject, url) {
  if (!answers.has(subject)) {
    const answer = fetch(url).then((response) => {
      if (!response.ok) throw new Error(`${url} answered with ${response.status}`);
      return response.json();
    });
    answer.catch(() => answers.delete(subject));
    answers.set(subject, answer);
  }
  return answers.get(subject);
}
