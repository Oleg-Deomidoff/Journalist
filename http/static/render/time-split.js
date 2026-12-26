// SPDX-License-Identifier: AGPL-3.0-only
// time-split — a row time cut: the shared part goes to the corner once, each row
// keeps the rest. Cuts fall on whole units only, set by the server's area around
// the view (stable while it scrolls), never finer than the visible rows share.
//
// | rows share | corner           | row          |
// |------------|------------------|--------------|
// | nothing    | ""               | Oct 08 20:03:57.421 |
// | day        | Oct 08           | 20:03:57.421 |
// | hour       | Oct 08 20h       | 03:57.421    |
// | minute     | Oct 08 20:03     | 57.421       |
// | second     | Oct 08 20:03:57  | .421         |

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const pad = (n, w = 2) => String(n).padStart(w, "0");

// [day, hour, minute, second, millis] in the browser's zone, from µs since the epoch.
export function time_parts(ts_us) {
  const t = new Date(Number(ts_us) / 1000);
  return [`${MONTHS[t.getMonth()]} ${pad(t.getDate())}`, pad(t.getHours()), pad(t.getMinutes()),
          pad(t.getSeconds()), pad(t.getMilliseconds(), 3)];
}

// How many leading units every row shares: 0 none .. 4 down to the second. The day
// part has no year: rows a year apart to the day count as one day.
export function shared_units(rows) {
  if (rows.length === 0) return 0;
  let n = 0;
  while (n < 4 && rows.every((p) => p[n] === rows[0][n])) n++;
  return n;
}

export function corner(parts, n) {
  return ["", parts[0], `${parts[0]} ${parts[1]}h`, `${parts[0]} ${parts[1]}:${parts[2]}`,
          `${parts[0]} ${parts[1]}:${parts[2]}:${parts[3]}`][n];
}

export function remainder(parts, n) {
  const [day, h, m, s, ms] = parts;
  return [`${day} ${h}:${m}:${s}.${ms}`, `${h}:${m}:${s}.${ms}`, `${m}:${s}.${ms}`, `${s}.${ms}`, `.${ms}`][n];
}

// Units cut: what the area's two ends share, at most what the visible rows share.
export function cut_units(area_from_us, area_to_us, visible) {
  if (!area_from_us || !area_to_us) return 0;
  return Math.min(shared_units([time_parts(area_from_us), time_parts(area_to_us)]), shared_units(visible));
}
