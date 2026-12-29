import { type FormEvent, type ReactNode, useCallback, useEffect, useState } from "react";
import { Api, ApiError } from "./api";
import { CheckPage } from "./CheckPage";
import { ConnectionsPage } from "./ConnectionsPage";
import { DeliveriesPage } from "./DeliveriesPage";
import { Icon, type IconName } from "./icons";
import { LivePage } from "./LivePage";
import { Pill, Problem } from "./parts";
import { HookdrillContext, message, useHookdrill, useHookdrillStore } from "./store";

const KEY = "hookdrill-key";
const PAGES: { path: string; name: string; short?: string; icon: IconName }[] = [
  { path: "live", name: "Live", icon: "pulse" },
  { path: "deliveries", name: "Deliveries", icon: "list" },
  { path: "dead", name: "Dead letters", short: "Dead", icon: "dead" },
  { path: "connections", name: "Connections", icon: "plug" },
  { path: "check", name: "Receiver check", short: "Check", icon: "shield" },
];

function useRoute(): [string, string | undefined] {
  const [hash, setHash] = useState(location.hash);
  useEffect(() => {
    const f = () => setHash(location.hash);
    window.addEventListener("hashchange", f);
    return () => window.removeEventListener("hashchange", f);
  }, []);
  const [page = "", id] = hash.replace(/^#\//, "").split("/");
  return [PAGES.some((p) => p.path === page) ? page : "live", id];
}

export function App() {
  // sessionStorage: gone when the tab is closed, and never sent by itself like a cookie.
  const [key, setKey] = useState(() => sessionStorage.getItem(KEY) ?? "");
  const [refused, setRefused] = useState(false);
  const leave = useCallback((wasRefused: boolean) => {
    sessionStorage.removeItem(KEY);
    setKey("");
    setRefused(wasRefused);
  }, []);
  const onRefused = useCallback(() => leave(true), [leave]);
  if (!key)
    return (
      <Login
        refused={refused}
        enter={(k) => {
          sessionStorage.setItem(KEY, k);
          setKey(k);
        }}
      />
    );
  return <Shell apiKey={key} refused={onRefused} leave={() => leave(false)} />;
}

function Shell({ apiKey, refused, leave }: { apiKey: string; refused: () => void; leave: () => void }) {
  const hookdrill = useHookdrillStore(apiKey, refused);
  const [page, id] = useRoute();
  const dead = hookdrill.stats?.open?.dead ?? 0;
  useEffect(() => {
    document.title = `${PAGES.find((p) => p.path === page)?.name} · Hookdrill`;
  }, [page]);
  return (
    <HookdrillContext value={hookdrill}>
      <header className="top">
        <a className="brand" href="#/live">
          <Logo />
          Hookdrill
        </a>
        <nav aria-label="Pages">
          {PAGES.map((p) => (
            <a key={p.path} href={`#/${p.path}`} aria-current={p.path === page ? "page" : undefined}>
              <Icon name={p.icon} />
              <span className={p.short && "long"}>{p.name}</span>
              {p.short && (
                <span className="short" aria-hidden="true">
                  {p.short}
                </span>
              )}
              {p.path === "dead" && dead > 0 && <b className="badge">{dead > 99 ? "99+" : dead}</b>}
            </a>
          ))}
        </nav>
        <div className="tools">
          <Connection />
          <Theme />
          <button type="button" className="quiet" aria-label="Log out" title="Log out" onClick={leave}>
            <Icon name="out" />
          </button>
        </div>
      </header>
      <main>
        {page === "live" && <LivePage />}
        {page === "deliveries" && <DeliveriesPage key="all" selected={id} />}
        {page === "dead" && <DeliveriesPage key="dead" dead selected={id} />}
        {page === "connections" && <ConnectionsPage />}
        {page === "check" && <CheckPage />}
      </main>
    </HookdrillContext>
  );
}

function Connection() {
  const { link, server } = useHookdrill();
  return (
    <span className="link" data-testid="link" data-state={link} data-server={server} role="status">
      {link === "live" ? (
        <Pill tone="good" icon="check">
          Live
        </Pill>
      ) : (
        <Pill tone="warn" icon="replay">
          {link === "connecting" ? "Connecting" : "Reconnecting"}
        </Pill>
      )}
    </span>
  );
}

function Theme() {
  const dark = () => document.documentElement.dataset.theme === "dark";
  const [isDark, setDark] = useState(dark);
  const flip = () => {
    document.documentElement.dataset.theme = isDark ? "light" : "dark";
    localStorage.setItem("hookdrill-theme", isDark ? "light" : "dark");
    setDark(!isDark);
  };
  const label = isDark ? "Light theme" : "Dark theme";
  return (
    <button type="button" className="quiet" aria-label={label} title={label} onClick={flip}>
      <Icon name={isDark ? "sun" : "moon"} />
    </button>
  );
}

function Logo(): ReactNode {
  return <img src="/icon.svg" alt="" width="24" height="24" />;
}

function Login({ refused, enter }: { refused: boolean; enter: (key: string) => void }) {
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const go = async (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    const key = String(new FormData(e.currentTarget).get("key") ?? "").trim();
    setBusy(true);
    setError(null);
    try {
      await new Api(key).get("/stats");
      enter(key);
    } catch (x) {
      setError(x instanceof ApiError && x.status === 401 ? "This key is not valid." : message(x));
      setBusy(false);
    }
  };
  return (
    <div className="login">
      <form className="panel" onSubmit={go}>
        <h1>
          <Logo />
          Hookdrill
        </h1>
        <p>Webhooks in, checked and stored. Then delivered, and tried again until they arrive.</p>
        {refused && !error && <Problem>Your key is no longer valid. Enter another one.</Problem>}
        <label className="field">
          API key
          <input name="key" type="password" required autoComplete="off" placeholder="hkd_…" />
          <small>
            The first key is in the file .env, as HOOKDRILL_BOOTSTRAP_API_KEY. It stays in this tab and is forgotten
            when you close it.
          </small>
        </label>
        {error && <Problem>{error}</Problem>}
        <button type="submit" className="primary" disabled={busy}>
          <Icon name={busy ? "replay" : "key"} spin={busy} />
          Open
        </button>
      </form>
      <Theme />
    </div>
  );
}
