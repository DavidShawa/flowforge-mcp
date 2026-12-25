/** `place` if it is one of the whole numbers from `first` to `last`. An address can say anything. */
export const placeIn = (place, first, last) =>
  Number.isInteger(place) && first <= place && place <= last ? place : null;

/** How far a bar goes, in percent. A search ends its last path, so it can use more than its most. */
export const filled = (used, most) => Math.min(100, (100 * used) / most);
