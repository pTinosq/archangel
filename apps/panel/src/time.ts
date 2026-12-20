/** A time (seconds since the epoch) in words from now, the same both ways: "just now", "12 min ago", "in 5 h",
 * "3 days ago". Hours up to two days, so a day and a half is 36 h, not "1 day". */
export function fromNow(time: number): string {
  const seconds = time - Date.now() / 1000;
  const minutes = Math.floor(Math.abs(seconds) / 60);
  if (minutes < 1) return "just now";
  const span = minutes < 60 ? `${minutes} min` : minutes < 48 * 60 ? `${Math.floor(minutes / 60)} h` : `${Math.floor(minutes / 1440)} days`;
  return seconds < 0 ? `${span} ago` : `in ${span}`;
}
