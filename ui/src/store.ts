/** Everything the pages share: configuration, live deliveries, live numbers. */
import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import { Api, ApiError, type Destination, type Lab, type Source } from "./api";
import { applyChanges, type Delivery, mergeList, type Names } from "./deliveries";
import { type Change, type LinkState, LiveConnection, type Second, type Stats } from "./live";

const ROWS = 60;
const SECONDS = 120;

export type Hookdrill = {
  api: Api;
  link: LinkState;
  server: string;
  stats: Stats | null;
  seconds: Second[];
  live: Delivery[] | null;
  /** Changes that were only counted, because there were too many to list. */
  unlisted: number;
  sources: Source[] | null;
  destinations: Destination[] | null;
  lab: Lab | null;
  error: string | null;
  reload: () => Promise<void>;
  /** Calls back with every live change, and with null when everything has to be read again. */
  subscribe: (f: (changes: Change[] | null) => void) => () => void;
};

export const HookdrillContext = createContext<Hookdrill | null>(null);

export function useHookdrill(): Hookdrill {
  const s = useContext(HookdrillContext);
  if (!s) throw new Error("used outside of HookdrillContext");
  return s;
}

export const message = (e: unknown): string => (e instanceof Error ? e.message : String(e));

export function useHookdrillStore(key: string, refused: () => void): Hookdrill {
  const api = useMemo(() => new Api(key, refused), [key, refused]);
  const [link, setLink] = useState<LinkState>("connecting");
  const [server, setServer] = useState("");
  const [stats, setStats] = useState<Stats | null>(null);
  const [seconds, setSeconds] = useState<Second[]>([]);
  const [live, setLive] = useState<Delivery[] | null>(null);
  const [unlisted, setUnlisted] = useState(0);
  const [sources, setSources] = useState<Source[] | null>(null);
  const [destinations, setDestinations] = useState<Destination[] | null>(null);
  const [lab, setLab] = useState<Lab | null>(null);
  const [error, setError] = useState<string | null>(null);
  const names = useRef<Names>({ sources: new Map(), destinations: new Map() });
  const listeners = useRef(new Set<(c: Change[] | null) => void>());

  const reload = useCallback(async () => {
    try {
      const [s, d, page] = await Promise.all([
        api.get<Source[]>("/sources"),
        api.get<Destination[]>("/destinations"),
        api.get<{ items: Delivery[] }>(`/deliveries?limit=${ROWS}`),
      ]);
      names.current = {
        sources: new Map(s.map((x) => [x.id, x.name])),
        destinations: new Map(d.map((x) => [x.id, x.name])),
      };
      setSources(s);
      setDestinations(d);
      setLive((rows) => mergeList(rows ?? [], page.items));
      setError(null);
    } catch (e) {
      setError(message(e));
    }
  }, [api]);

  useEffect(() => {
    // A key without the 'admin' permission may look, but gets no buttons that change something.
    api.get<Lab>("/lab").then(setLab, (e) => {
      if (!(e instanceof ApiError && e.status === 403)) setError(message(e));
    });
  }, [api]);

  useEffect(() => {
    const url = `${location.origin.replace(/^http/, "ws")}/v1/live`;
    const c = new LiveConnection(url, key, {
      state: (s) => (s === "refused" ? refused() : setLink(s)),
      reload: () => {
        void reload();
        for (const f of listeners.current) f(null);
      },
      message: (m) => {
        if (m.type === "hello") {
          setServer(m.server);
          setSeconds(m.seconds);
        } else if (m.type === "stats") {
          setStats((old) => ({ ...old, ...m }));
          if (m.second) setSeconds((old) => [...old, m.second as Second].slice(-SECONDS));
        } else if (m.type === "changes") {
          setLive((rows) => (rows ? applyChanges(rows, m.items, m.at, names.current, ROWS) : rows));
          const received = m.counts.received ?? 0;
          const listed = m.items.filter((i) => i.status === "queued").length;
          setUnlisted((n) => n + Math.max(0, received - listed));
          for (const f of listeners.current) f(m.items);
        }
      },
    });
    c.start();
    const hurry = () => document.visibilityState === "visible" && c.hurry();
    window.addEventListener("online", hurry);
    document.addEventListener("visibilitychange", hurry);
    return () => {
      window.removeEventListener("online", hurry);
      document.removeEventListener("visibilitychange", hurry);
      c.stop();
    };
  }, [key, refused, reload]);

  const subscribe = useCallback((f: (c: Change[] | null) => void) => {
    listeners.current.add(f);
    return () => {
      listeners.current.delete(f);
    };
  }, []);

  return {
    api,
    link,
    server,
    stats,
    seconds,
    live,
    unlisted,
    sources,
    destinations,
    lab,
    error,
    reload,
    subscribe,
  };
}

/** Reads something and reads it again when `wanted` says that a live change matters, but not more often than `everyMs`. */
export function useFresh<T>(read: (signal: AbortSignal) => Promise<T>, wanted: (c: Change) => boolean, everyMs = 1500) {
  const { subscribe } = useHookdrill();
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const wantedNow = useRef(wanted);
  wantedNow.current = wanted;
  const again = useRef(() => {});

  useEffect(() => {
    const stop = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    let last = 0;
    let running = false;
    let dirty = false;
    const go = async () => {
      timer = undefined;
      if (running) {
        dirty = true;
        return;
      }
      running = true;
      last = Date.now();
      try {
        const d = await read(stop.signal);
        if (!stop.signal.aborted) {
          setData(d);
          setError(null);
        }
      } catch (e) {
        if (!stop.signal.aborted) setError(message(e));
      }
      running = false;
      if (dirty && !stop.signal.aborted) {
        dirty = false;
        soon();
      }
    };
    const soon = () => {
      timer ??= setTimeout(go, Math.max(0, last + everyMs - Date.now()));
    };
    again.current = () => void go();
    setData(null);
    void go();
    const off = subscribe((c) => {
      if (c === null || c.some((x) => wantedNow.current(x))) soon();
    });
    return () => {
      stop.abort();
      clearTimeout(timer);
      off();
    };
  }, [read, subscribe, everyMs]);

  return { data, error, again: useCallback(() => again.current(), []) };
}
