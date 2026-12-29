/** The live connection to the server: WebSocket with heartbeat, reconnect and resume. No React in here, so every rule
 *  can be tested with a fake socket and a fake clock (live.test.ts). The other half is app/live.py. */
import type { components } from "./api-types";

export type Status = components["schemas"]["DeliverySummary"]["status"];

/** One step of one delivery. Fields that did not change may be missing. */
export type Change = {
  id: string;
  event_id: string;
  event_type: string;
  status: Status;
  round: number;
  attempts: number;
  source?: string;
  source_id?: string;
  destination?: string;
  destination_id?: string;
  last_status?: number | null;
  last_error?: string | null;
  next_attempt_at?: string | null;
};
export type Counts = { received?: number; duplicate?: number; started?: number; delivered?: number; failed?: number };
export type Second = { t: number; received: number; delivered: number; failed: number };
export type Worker = { name: string; state: "alive" | "lost"; seen_s_ago: number; busy: number; limit: number };
export type LabRun = {
  id: string;
  scenario: string;
  source: string;
  phase: "sending" | "recovering" | "finished" | "failed";
  started_at: number;
  fault_ends_at: number | null;
  accepted?: number;
  duplicate?: number;
  refused?: number;
  delivered?: number;
  dead?: number;
  open?: number;
  tries?: number;
  taken_over?: number;
  took_s?: number;
  error?: string;
};
export type Stats = {
  type: "stats";
  second: Second | null;
  redis: boolean;
  queue?: { lag: number; pending: number; retry: number; total: number };
  workers?: Worker[];
  lab?: LabRun | null;
  open?: Partial<Record<Status, number>>;
};
export type Message =
  | { type: "hello"; id: string | null; server: string; resumed: boolean; missed: number; seconds: Second[] }
  | { type: "changes"; id: string; at: number; counts: Counts; items: Change[] }
  | { type: "gap"; reason: string }
  | Stats;

export type LinkState = "connecting" | "live" | "reconnecting" | "refused";

export type Handlers = {
  message: (m: Message) => void;
  state: (s: LinkState) => void;
  /** Something may have been missed: read the current state through the REST API. */
  reload: () => void;
};

/** The server sends something every second. Silence for this long means the connection is dead, even if the browser
 *  still calls it "open": after a laptop wakes up or a network changes, nobody tells us. */
export const SILENCE_MS = 6_000;
const FIRST_PAUSE_MS = 500;
const LONGEST_PAUSE_MS = 15_000;

/** Grows with every failure, and random: when a server restarts, its 1,000 browsers must not return in one moment. */
export function pause(failures: number, random = Math.random()): number {
  const most = Math.min(LONGEST_PAUSE_MS, FIRST_PAUSE_MS * 2 ** failures);
  return most / 2 + (most / 2) * random;
}

export class LiveConnection {
  private ws: WebSocket | null = null;
  private lastId: string | null = null;
  private failures = 0;
  private timer: ReturnType<typeof setTimeout> | undefined;
  private stopped = false;

  constructor(
    private readonly url: string,
    private readonly key: string,
    private readonly on: Handlers,
    private readonly open: (url: string) => WebSocket = (u) => new WebSocket(u),
  ) {}

  start(): void {
    this.on.state(this.failures ? "reconnecting" : "connecting");
    const ws = this.open(this.url);
    this.ws = ws;
    this.watch();
    ws.onopen = () => ws.send(JSON.stringify({ key: this.key, last_id: this.lastId }));
    ws.onmessage = (e) => {
      if (ws !== this.ws) return; // a late message from a connection we already gave up
      this.watch();
      this.receive(JSON.parse(e.data as string) as Message);
    };
    ws.onclose = (e) => {
      if (ws === this.ws) this.lost(e.code);
    };
  }

  stop(): void {
    this.stopped = true;
    clearTimeout(this.timer);
    this.ws?.close();
    this.ws = null;
  }

  /** The network is back, or the tab is visible again: do not wait for the rest of the pause. */
  hurry(): void {
    if (this.stopped || this.ws) return;
    clearTimeout(this.timer);
    this.start();
  }

  private receive(m: Message): void {
    if (m.type === "hello") {
      this.failures = 0;
      this.on.state("live");
      // Without `resumed` the server starts at "now", and what is on the screen can be old.
      const first = this.lastId === null;
      this.lastId = m.id;
      if (first || !m.resumed) this.on.reload();
    }
    if (m.type === "changes") this.lastId = m.id;
    if (m.type === "gap") this.on.reload();
    this.on.message(m);
  }

  private watch(): void {
    clearTimeout(this.timer);
    this.timer = setTimeout(() => this.lost(0), SILENCE_MS);
  }

  private lost(code: number): void {
    const dead = this.ws;
    this.ws = null; // first, so that the close event of `dead` is ignored
    dead?.close();
    clearTimeout(this.timer);
    if (this.stopped) return;
    if (code === 4401 || code === 4403) {
      this.on.state("refused"); // trying again with the same key would never work
      return;
    }
    this.on.state("reconnecting");
    this.timer = setTimeout(() => this.start(), pause(this.failures++));
  }
}
