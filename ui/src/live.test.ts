import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { applyChanges, type Delivery, isNewer, mergeList, type Names } from "./deliveries";
import { type Change, type LinkState, LiveConnection, type Message, pause, type Second, SILENCE_MS } from "./live";

class FakeSocket {
  static all: FakeSocket[] = [];
  sent: string[] = [];
  closed = false;
  onopen: (() => void) | null = null;
  onmessage: ((e: { data: string }) => void) | null = null;
  onclose: ((e: { code: number }) => void) | null = null;
  constructor() {
    FakeSocket.all.push(this);
  }
  send(text: string) {
    this.sent.push(text);
  }
  close() {
    this.closed = true;
  }
  gives(m: Partial<Message>) {
    this.onmessage?.({ data: JSON.stringify(m) });
  }
}

const last = () => FakeSocket.all.at(-1) as FakeSocket;
const hello = { type: "hello", server: "a", missed: 0, seconds: [] as Second[] } satisfies Partial<Message>;

describe("LiveConnection", () => {
  let states: LinkState[];
  let reloads: number;
  let c: LiveConnection;

  beforeEach(() => {
    vi.useFakeTimers();
    FakeSocket.all = [];
    states = [];
    reloads = 0;
    c = new LiveConnection(
      "ws://x",
      "key",
      { message: () => {}, state: (s) => states.push(s), reload: () => reloads++ },
      () => new FakeSocket() as unknown as WebSocket,
    );
    c.start();
    last().onopen?.();
  });
  afterEach(() => {
    c.stop();
    vi.useRealTimers();
  });

  it("sends the key in the first message and reads the state once", () => {
    expect(last().sent).toEqual(['{"key":"key","last_id":null}']);
    last().gives({ ...hello, id: "5-0", resumed: false });
    expect([states.at(-1), reloads]).toEqual(["live", 1]);
  });

  it("continues after the last message it has seen", () => {
    last().gives({ ...hello, id: "5-0", resumed: false });
    last().gives({ type: "changes", id: "9-1", at: 1, counts: {}, items: [] });
    last().onclose?.({ code: 1012 });
    vi.advanceTimersByTime(1000);
    last().onopen?.();
    expect(last().sent).toEqual(['{"key":"key","last_id":"9-1"}']);
    last().gives({ ...hello, id: "9-1", resumed: true });
    expect(reloads).toBe(1); // nothing was missed, nothing to read again
  });

  it("reads the state again when the server could not resume", () => {
    last().gives({ ...hello, id: "5-0", resumed: false });
    last().onclose?.({ code: 1006 });
    vi.advanceTimersByTime(1000);
    last().gives({ ...hello, id: "99-0", resumed: false });
    expect(reloads).toBe(2);
  });

  it("notices a dead connection that never says goodbye", () => {
    last().gives({ ...hello, id: "5-0", resumed: false });
    const silent = last();
    vi.advanceTimersByTime(SILENCE_MS - 1);
    expect(silent.closed).toBe(false);
    vi.advanceTimersByTime(1);
    expect(silent.closed).toBe(true);
    expect(states.at(-1)).toBe("reconnecting");
    silent.onclose?.({ code: 1006 }); // the late event must not start a second connection
    vi.advanceTimersByTime(1000);
    expect(FakeSocket.all.length).toBe(2);
  });

  it("stays connected as long as the heartbeat comes", () => {
    for (let i = 0; i < 30; i++) {
      vi.advanceTimersByTime(1000);
      last().gives({ type: "stats", second: null, redis: true });
    }
    expect(FakeSocket.all.length).toBe(1);
  });

  it("does not try again with a refused key", () => {
    last().onclose?.({ code: 4401 });
    vi.advanceTimersByTime(60_000);
    expect([states.at(-1), FakeSocket.all.length]).toEqual(["refused", 1]);
  });

  it("waits longer after every failure, up to a limit, and never in step with the others", () => {
    expect([0, 1, 2, 3, 20].map((n) => pause(n, 1))).toEqual([500, 1000, 2000, 4000, 15_000]);
    expect(pause(3, 0)).toBe(2000);
  });
});

describe("deliveries", () => {
  const names: Names = { sources: new Map([["s", "shop"]]), destinations: new Map([["d", "app"]]) };
  const change = (status: Change["status"], attempts: number, round = 1): Change => ({
    id: "1",
    event_id: "e",
    event_type: "order.paid",
    source_id: "s",
    destination_id: "d",
    status,
    attempts,
    round,
  });

  it("puts the steps of a delivery in one order, whatever order they arrive in", () => {
    const steps = [
      change("queued", 0),
      change("delivering", 1),
      change("retrying", 1),
      change("delivering", 2),
      change("dead", 2),
      change("delivering", 1, 2),
      change("delivered", 1, 2),
    ];
    for (const [i, a] of steps.entries())
      for (const [j, b] of steps.entries()) expect(isNewer(a, b), `${i} ${j}`).toBe(i > j);
  });

  it("does not let old news overwrite new", () => {
    let rows = applyChanges([], [change("delivered", 1)], 10, names, 100);
    rows = applyChanges(rows, [change("queued", 0)], 11, names, 100);
    expect(rows.map((r) => [r.status, r.source, r.destination])).toEqual([["delivered", "shop", "app"]]);
  });

  it("keeps a limited number of rows, newest first", () => {
    const many = Array.from({ length: 50 }, (_, i) => ({ ...change("queued", 0), id: String(i) }));
    expect(applyChanges([], many, 10, names, 3).map((r) => r.id)).toEqual(["49", "48", "47"]);
  });

  it("a REST answer that was on its way does not undo what is on the screen", () => {
    const rows = applyChanges([], [change("delivered", 1)], 10, names, 100);
    const late = [{ ...(rows[0] as Delivery), status: "delivering" as const }];
    expect(mergeList(rows, late)[0]?.status).toBe("delivered");
  });
});
