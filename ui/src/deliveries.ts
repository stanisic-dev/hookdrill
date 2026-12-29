/** Merging live changes into rows. API and workers publish on their own, so messages about one delivery can arrive in
 *  the wrong order, and a REST answer can be older than what is already on the screen. */
import type { components } from "./api-types";
import type { Change, Status } from "./live";

export type Delivery = components["schemas"]["DeliverySummary"];

const STEP: Record<Status, number> = { pending: 0, queued: 0, delivering: 1, retrying: 2, delivered: 3, dead: 3 };

type Version = Pick<Delivery, "round" | "attempts" | "status">;

/** A delivery only moves forward: replay round, then try, then the step inside a try. */
export function isNewer(a: Version, b: Version): boolean {
  return (a.round - b.round || a.attempts - b.attempts || STEP[a.status] - STEP[b.status]) > 0;
}

export type Names = { sources: Map<string, string>; destinations: Map<string, string> };

export function applyChanges(rows: Delivery[], changes: Change[], at: number, names: Names, keep: number): Delivery[] {
  const known = new Map(rows.map((r) => [r.id, r]));
  const fresh: Delivery[] = [];
  for (const c of changes) {
    const old = known.get(c.id);
    if (old && !isNewer(c, old)) continue;
    const now = new Date(at * 1000).toISOString();
    const finished = c.status === "delivered" || c.status === "dead";
    const next: Delivery = {
      source: names.sources.get(c.source_id ?? "") ?? "…",
      destination: names.destinations.get(c.destination_id ?? "") ?? "…",
      destination_id: "",
      created_at: now,
      last_status: null,
      last_error: null,
      ...old,
      ...c,
      next_attempt_at: c.next_attempt_at ?? null,
      finished_at: finished ? now : null,
    };
    known.set(c.id, next);
    if (!old) fresh.push(next);
  }
  if (!changes.length) return rows;
  const updated = rows.map((r) => known.get(r.id) ?? r);
  return [...fresh.map((f) => known.get(f.id) ?? f).reverse(), ...updated].slice(0, keep);
}

/** A list from the REST API, without going back in time for rows that are already newer on the screen. */
export function mergeList(rows: Delivery[], list: Delivery[]): Delivery[] {
  const shown = new Map(rows.map((r) => [r.id, r]));
  return list.map((d) => {
    const s = shown.get(d.id);
    return s && isNewer(s, d) ? { ...s, created_at: d.created_at, source: d.source, destination: d.destination } : d;
  });
}
