import { type ReactNode, useCallback, useEffect, useState } from "react";
import type { Attempt, DeliveryDetail, EventDetail } from "./api";
import { Icon, type IconName } from "./icons";
import { Action, Copy, clock, Dialog, day, Loading, ms, Problem, StatusPill } from "./parts";
import { message, useFresh, useHookdrill } from "./store";

const OUTCOME: Record<Attempt["outcome"], { icon: IconName; tone: string; text: string }> = {
  started: { icon: "send", tone: "busy", text: "Running now" },
  success: { icon: "check", tone: "good", text: "Delivered" },
  failed: { icon: "cross", tone: "bad", text: "Failed" },
  abandoned: { icon: "worker", tone: "bad", text: "Worker died during this try. The request may have arrived." },
  late: { icon: "slow", tone: "warn", text: "Finished after another worker had taken over" },
  skipped: { icon: "skip", tone: "idle", text: "Nothing was sent" },
};

export function DeliveryDrawer({ id, close }: { id: string; close: () => void }) {
  const { api, lab } = useHookdrill();
  const read = useCallback((signal: AbortSignal) => api.get<DeliveryDetail>(`/deliveries/${id}`, signal), [api, id]);
  const { data: d, error, again } = useFresh(read, (c) => c.id === id, 300);
  const finished = d?.status === "delivered" || d?.status === "dead";
  return (
    <Dialog title={d?.event_type ?? "Delivery"} icon="send" close={close} side>
      {error && <Problem retry={again}>{error}</Problem>}
      {!d ? (
        !error && <Loading />
      ) : (
        <>
          <div className="summary">
            <StatusPill status={d.status} />
            <span>
              {d.source} <Icon name="arrow" /> {d.destination}
            </span>
            {finished && lab && (
              <Action icon="replay" run={() => api.post(`/deliveries/${id}/replay`).then(again)}>
                Replay
              </Action>
            )}
          </div>
          <Timeline d={d} />
          <Payload eventId={d.event_id} />
        </>
      )}
    </Dialog>
  );
}

function Step(p: { icon: IconName; tone: string; at?: string; title: ReactNode; children?: ReactNode }) {
  return (
    <li className={p.tone}>
      <span className="dot">
        <Icon name={p.icon} />
      </span>
      <div>
        <div className="head">
          <strong>{p.title}</strong>
          {p.at && (
            <time dateTime={p.at} title={day(p.at)}>
              {clock(p.at)}
            </time>
          )}
        </div>
        {p.children}
      </div>
    </li>
  );
}

function Timeline({ d }: { d: DeliveryDetail }) {
  const steps: ReactNode[] = [
    <Step key="in" icon="inbox" tone="idle" at={d.created_at} title={`Received from ${d.source}`}>
      <p className="dim">Stored in Postgres before the sender got its answer.</p>
    </Step>,
  ];
  let before: Attempt | undefined;
  for (const a of d.history) {
    if (a.round > (before?.round ?? 1))
      steps.push(<Step key={`r${a.round}`} icon="replay" tone="idle" title={`Replayed, round ${a.round}`} />);
    else if (before) {
      const end = Date.parse(before.started_at) + (before.duration_ms ?? 0);
      const wait = Math.max(0, Date.parse(a.started_at) - end);
      steps.push(
        <li key={`w${a.round}.${a.attempt}`} className="gap">
          {before.outcome === "abandoned" ? "taken over after" : "waited"} {ms(wait)}
        </li>,
      );
    }
    const o = OUTCOME[a.outcome];
    steps.push(
      <Step key={`${a.round}.${a.attempt}`} icon={o.icon} tone={o.tone} at={a.started_at} title={`Try ${a.attempt}`}>
        <p>
          {[o.text, a.status_code && `HTTP ${a.status_code}`, a.duration_ms !== null && ms(a.duration_ms)]
            .filter(Boolean)
            .join(" · ")}
        </p>
        {a.error && a.error !== `HTTP ${a.status_code}` && <p>{a.error}</p>}
        {a.response_body && (
          <details>
            <summary>Answer of the receiver</summary>
            <pre>{a.response_body}</pre>
          </details>
        )}
        <p className="dim">
          by <code>{a.worker}</code>
        </p>
      </Step>,
    );
    before = a;
  }
  if (d.round > (before?.round ?? 1))
    steps.push(<Step key={`r${d.round}`} icon="replay" tone="idle" title={`Replayed, round ${d.round}`} />);
  if (d.status === "retrying" && d.next_attempt_at) steps.push(<NextTry key="next" at={d.next_attempt_at} />);
  if (d.status === "queued" || d.status === "pending")
    steps.push(<Step key="next" icon="queue" tone="idle" title="Waiting for a free worker" />);
  if (d.status === "dead")
    steps.push(
      <Step key="end" icon="dead" tone="bad" at={d.finished_at ?? undefined} title="Dead letter">
        <p>No more tries. Kept here until you replay it.</p>
      </Step>,
    );
  return <ol className="timeline">{steps}</ol>;
}

function NextTry({ at }: { at: string }) {
  const [now, setNow] = useState(Date.now());
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), 250);
    return () => clearInterval(t);
  }, []);
  const left = Math.ceil((Date.parse(at) - now) / 1000);
  return <Step icon="clock" tone="warn" at={at} title={left > 0 ? `Next try in ${left} s` : "Next try any moment"} />;
}

function Payload({ eventId }: { eventId: string }) {
  const { api } = useHookdrill();
  const [ev, setEv] = useState<EventDetail | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    api.get<EventDetail>(`/events/${eventId}`).then(setEv, (e) => setError(message(e)));
  }, [api, eventId]);
  if (error) return <Problem>{error}</Problem>;
  if (!ev) return <Loading />;
  let body = ev.body;
  try {
    if (ev.body_encoding !== "base64") body = JSON.stringify(JSON.parse(ev.body), null, 2);
  } catch {
    // Not JSON: shown as it came.
  }
  return (
    <div className="payload">
      <h3>
        <Icon name="inbox" />
        What the sender sent
      </h3>
      <dl className="facts">
        <dt>Event id</dt>
        <dd>
          <Copy text={ev.external_id} label="event id" />
        </dd>
        <dt>Received</dt>
        <dd>{day(ev.received_at)}</dd>
        <dt>Size</dt>
        <dd>{ev.size_bytes} bytes</dd>
      </dl>
      <pre>{body}</pre>
      <details>
        <summary>Headers</summary>
        <pre>
          {Object.entries(ev.headers)
            .map(([k, v]) => `${k}: ${v}`)
            .join("\n")}
        </pre>
      </details>
    </div>
  );
}
