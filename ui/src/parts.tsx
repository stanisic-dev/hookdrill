/** Small pieces used on several pages. */
import { type ReactNode, useEffect, useId, useRef, useState } from "react";
import type { Delivery } from "./deliveries";
import { Icon, type IconName } from "./icons";
import type { Status } from "./live";
import { message } from "./store";

const STATUS: Record<Status, { icon: IconName; label: string; tone: string }> = {
  pending: { icon: "clock", label: "Waiting", tone: "idle" },
  queued: { icon: "queue", label: "Queued", tone: "idle" },
  delivering: { icon: "send", label: "Sending", tone: "busy" },
  retrying: { icon: "replay", label: "Will retry", tone: "warn" },
  delivered: { icon: "check", label: "Delivered", tone: "good" },
  dead: { icon: "dead", label: "Dead letter", tone: "bad" },
};
export const statusLabel = (s: Status) => STATUS[s].label;

export function Pill({ tone, icon, children }: { tone: string; icon: IconName; children: ReactNode }) {
  return (
    <span className={`pill ${tone}`}>
      <Icon name={icon} />
      {children}
    </span>
  );
}

export function StatusPill({ status }: { status: Status }) {
  const s = STATUS[status];
  return (
    <Pill tone={s.tone} icon={s.icon}>
      {s.label}
    </Pill>
  );
}

export const clock = (iso: string) => new Date(iso).toLocaleTimeString("en-GB");
export const day = (iso: string) => new Date(iso).toLocaleString("en-GB", { dateStyle: "medium", timeStyle: "medium" });
export const ms = (n: number) => (n < 1000 ? `${n} ms` : `${(n / 1000).toFixed(1)} s`);
export const count = (n: number) => n.toLocaleString("en-US");

export function Panel(p: {
  icon: IconName;
  title: string;
  extra?: ReactNode;
  children: ReactNode;
  className?: string;
}) {
  const id = useId();
  return (
    <section className={`panel ${p.className ?? ""}`} aria-labelledby={id}>
      <header>
        <h2 id={id}>
          <Icon name={p.icon} />
          {p.title}
        </h2>
        {p.extra}
      </header>
      {p.children}
    </section>
  );
}

export function Empty({ icon, title, children }: { icon: IconName; title: string; children?: ReactNode }) {
  return (
    <div className="empty">
      <Icon name={icon} />
      <strong>{title}</strong>
      {children}
    </div>
  );
}

export function Problem({ children, retry }: { children: ReactNode; retry?: () => void }) {
  return (
    <div className="problem" role="alert">
      <Icon name="warn" />
      <span>{children}</span>
      {retry && (
        <button type="button" className="small" onClick={retry}>
          <Icon name="replay" />
          Try again
        </button>
      )}
    </div>
  );
}

export function Loading() {
  return (
    <div className="loading" role="status">
      <Icon name="replay" spin />
      Loading
    </div>
  );
}

/** A button for something that takes a moment: it cannot be pressed twice, and an error appears next to it. */
export function Action(p: {
  icon: IconName;
  children: ReactNode;
  run: () => Promise<unknown>;
  className?: string;
  disabled?: boolean;
  title?: string;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const go = async () => {
    setBusy(true);
    setError(null);
    try {
      await p.run();
    } catch (e) {
      setError(message(e));
    }
    setBusy(false);
  };
  return (
    <>
      <button type="button" className={p.className} title={p.title} disabled={busy || p.disabled} onClick={go}>
        <Icon name={busy ? "replay" : p.icon} spin={busy} />
        {p.children}
      </button>
      {error && <Problem>{error}</Problem>}
    </>
  );
}

/** The browser's own <dialog>: focus stays inside, Escape closes it, the page behind it is out of reach. */
export function Dialog(p: { title: string; icon: IconName; close: () => void; children: ReactNode; side?: boolean }) {
  const ref = useRef<HTMLDialogElement>(null);
  const id = useId();
  useEffect(() => {
    const d = ref.current;
    d?.showModal();
    return () => d?.close();
  }, []);
  return (
    <dialog
      ref={ref}
      className={p.side ? "side" : ""}
      aria-labelledby={id}
      onCancel={(e) => {
        e.preventDefault();
        p.close();
      }}
      onMouseDown={(e) => e.target === ref.current && p.close()}
    >
      <div className="dialog">
        <header>
          <h2 id={id}>
            <Icon name={p.icon} />
            {p.title}
          </h2>
          <button type="button" className="quiet" aria-label="Close" onClick={p.close}>
            <Icon name="cross" />
          </button>
        </header>
        {p.children}
      </div>
    </dialog>
  );
}

export function Confirm(p: {
  title: string;
  icon: IconName;
  text: ReactNode;
  yes: string;
  danger?: boolean;
  run: () => Promise<unknown>;
  close: () => void;
}) {
  return (
    <Dialog title={p.title} icon={p.icon} close={p.close}>
      <p>{p.text}</p>
      <footer>
        <button type="button" onClick={p.close}>
          <Icon name="cross" />
          Cancel
        </button>
        <Action
          icon={p.icon}
          className={p.danger ? "danger" : "primary"}
          run={async () => {
            await p.run();
            p.close();
          }}
        >
          {p.yes}
        </Action>
      </footer>
    </Dialog>
  );
}

export function Copy({ text, label }: { text: string; label: string }) {
  const [done, setDone] = useState(false);
  const ref = useRef<HTMLElement>(null);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text);
      setDone(true);
      setTimeout(() => setDone(false), 1500);
    } catch {
      // Not allowed (plain http on another host): select it, so that Ctrl+C works.
      if (ref.current) getSelection()?.selectAllChildren(ref.current);
    }
  };
  return (
    <span className="copy">
      <code ref={ref}>{text}</code>
      <button type="button" className="quiet" aria-label={`Copy ${label}`} onClick={copy}>
        <Icon name={done ? "check" : "copy"} />
      </button>
    </span>
  );
}

export function DeliveryTable({ rows, open }: { rows: Delivery[]; open: (id: string) => void }) {
  return (
    <div className="scroll">
      <table className="deliveries">
        <thead>
          <tr>
            <th>Received</th>
            <th>Event</th>
            <th>From</th>
            <th>To</th>
            <th>State</th>
            <th className="num">Tries</th>
            <th>Last answer</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((d) => (
            <tr key={d.id} onClick={() => open(d.id)}>
              <td className="time" title={day(d.created_at)}>
                {clock(d.created_at)}
              </td>
              <td className="event">
                <a href={`#/deliveries/${d.id}`} onClick={(e) => e.stopPropagation()}>
                  {d.event_type}
                </a>
              </td>
              <td className="from">{d.source}</td>
              <td className="to">{d.destination}</td>
              <td className="state">
                <StatusPill status={d.status} />
              </td>
              <td className="num">
                {d.attempts}
                {d.round > 1 && <span className="dim"> · round {d.round}</span>}
              </td>
              <td className="cut" title={d.last_error ?? ""}>
                {d.last_error ?? (d.last_status ? `HTTP ${d.last_status}` : <span className="dim">none yet</span>)}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
