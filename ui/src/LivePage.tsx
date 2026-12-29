import { useEffect, useState } from "react";
import type { Lab } from "./api";
import { Chart } from "./Chart";
import { Icon, type IconName } from "./icons";
import type { LabRun, Worker } from "./live";
import { Action, count, DeliveryTable, Empty, Loading, Panel, Pill, Problem } from "./parts";
import { useHookdrill } from "./store";

const SCENARIO_ICON: Record<string, IconName> = {
  burst: "burst",
  duplicates: "copy",
  receiver_down: "plug",
  receiver_slow: "slow",
  rejected: "dead",
  worker_crash: "worker",
};

export function LivePage() {
  const { stats, seconds, live, unlisted, link, lab, error, reload } = useHookdrill();
  const now = seconds.at(-1);
  const alive = stats?.workers?.filter((w) => w.state === "alive").length ?? null;
  return (
    <>
      {link === "live" && stats?.redis === false && (
        <Problem>
          Redis does not answer. Webhooks are still accepted and stored; delivery and this live view continue when it is
          back.
        </Problem>
      )}
      {error && <Problem retry={reload}>{error}</Problem>}
      <dl className="numbers">
        <Figure icon="inbox" name="Received" value={now?.received} unit="/s" />
        <Figure icon="send" name="Delivered" value={now?.delivered} unit="/s" />
        <Figure icon="queue" name="In queue" value={stats?.queue?.lag} />
        <Figure icon="replay" name="Will retry" value={stats?.queue?.retry} />
        <Figure icon="dead" name="Dead letters" value={stats?.open ? (stats.open.dead ?? 0) : null} href="#/dead" bad />
        <Figure icon="worker" name="Workers" value={alive} zeroIsBad />
      </dl>
      <div className="columns">
        <div className="stack">
          <Panel icon="chart" title="Per second">
            <Chart seconds={seconds} />
          </Panel>
          <Panel
            icon="pulse"
            title="Deliveries, as they happen"
            extra={
              unlisted > 0 && (
                <span
                  className="dim"
                  title="In a burst only some deliveries are listed here. The Deliveries page has all."
                >
                  {count(unlisted)} more not listed
                </span>
              )
            }
          >
            {!live ? (
              <Loading />
            ) : live.length ? (
              <DeliveryTable rows={live.slice(0, 25)} open={(id) => (location.hash = `#/deliveries/${id}`)} />
            ) : (
              <Empty icon="inbox" title="No webhook has arrived yet">
                <p>Add a destination and a source, then send a test webhook.</p>
                <a className="button primary" href="#/connections">
                  <Icon name="plus" />
                  Set up a connection
                </a>
              </Empty>
            )}
          </Panel>
        </div>
        <div className="stack">
          {lab?.enabled && <Practice lab={lab} run={stats?.lab ?? null} />}
          <Panel icon="worker" title="Workers">
            <Workers workers={stats?.workers} />
          </Panel>
        </div>
      </div>
    </>
  );
}

function Figure(p: {
  icon: IconName;
  name: string;
  value: number | null | undefined;
  unit?: string;
  href?: string;
  bad?: boolean;
  zeroIsBad?: boolean;
}) {
  const alarm = (p.bad && !!p.value) || (p.zeroIsBad && p.value === 0);
  const name = (
    <>
      <Icon name={p.icon} />
      {p.name}
    </>
  );
  return (
    <div className={alarm ? "alarm" : ""}>
      <dt>{p.href ? <a href={p.href}>{name}</a> : name}</dt>
      <dd>
        {p.value === null || p.value === undefined ? <span className="dim">…</span> : count(p.value)}
        {p.unit && <small>{p.unit}</small>}
      </dd>
    </div>
  );
}

function Workers({ workers }: { workers: Worker[] | undefined }) {
  if (!workers) return <Loading />;
  if (!workers.length)
    return (
      <Empty icon="warn" title="No worker is running">
        <p>Webhooks are stored and wait. Start one with “make up”.</p>
      </Empty>
    );
  return (
    <ul className="rows">
      {workers.map((w) => (
        <li key={w.name}>
          <code>{w.name}</code>
          {w.state === "alive" ? (
            <Pill tone={w.busy ? "busy" : "good"} icon={w.busy ? "send" : "check"}>
              {w.busy ? `${w.busy} in progress` : "Idle"}
            </Pill>
          ) : (
            <Pill tone="bad" icon="warn">
              Silent for {w.seen_s_ago} s
            </Pill>
          )}
        </li>
      ))}
    </ul>
  );
}

function Practice({ lab, run }: { lab: Lab; run: LabRun | null }) {
  const { api, sources, destinations } = useHookdrill();
  const [chosen, setChosen] = useState("");
  const prefix = lab.receiver?.url.replace(/hook$/, "") ?? "";
  const isTest = (id: string) => destinations?.find((d) => d.id === id)?.url?.startsWith(prefix) ?? false;
  const usable = sources?.filter((s) => s.destination_ids.length > 0 && s.destination_ids.every(isTest)) ?? [];
  const source = usable.find((s) => s.id === chosen) ?? usable[0];
  const busy = run?.phase === "sending" || run?.phase === "recovering";
  return (
    <Panel icon="burst" title="Break something">
      {sources && destinations && !source ? (
        <Empty icon="plug" title="Needs a source that sends to the test receiver">
          <a className="button primary" href="#/connections">
            <Icon name="plus" />
            Set up a connection
          </a>
        </Empty>
      ) : (
        <>
          <p className="hint">Practice faults for the built-in test receiver. Each one ends by itself.</p>
          {usable.length > 1 && (
            <label className="field">
              Send from source
              <select value={source?.id} onChange={(e) => setChosen(e.target.value)}>
                {usable.map((s) => (
                  <option key={s.id} value={s.id}>
                    {s.name}
                  </option>
                ))}
              </select>
            </label>
          )}
          {run && <Run run={run} title={lab.scenarios.find((s) => s.id === run.scenario)?.title ?? run.scenario} />}
          <ul className="scenarios">
            {lab.scenarios.map((s) => (
              <li key={s.id}>
                <div>
                  <strong>
                    <Icon name={SCENARIO_ICON[s.id] ?? "burst"} />
                    {s.title}
                  </strong>
                  <p>{s.what}</p>
                  <p className="dim">{s.watch}</p>
                </div>
                <Action
                  icon="arrow"
                  className="small"
                  disabled={busy || !source}
                  title={busy ? "Another scenario is running" : `Start: ${s.title}`}
                  run={() => api.post("/lab/runs", { scenario: s.id, source_id: source?.id })}
                >
                  Start
                </Action>
              </li>
            ))}
          </ul>
        </>
      )}
    </Panel>
  );
}

function Run({ run, title }: { run: LabRun; title: string }) {
  const [now, setNow] = useState(Date.now() / 1000);
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now() / 1000), 500);
    return () => clearInterval(t);
  }, []);
  const left = run.fault_ends_at ? Math.ceil(run.fault_ends_at - now) : 0;
  const total = (run.delivered ?? 0) + (run.dead ?? 0) + (run.open ?? 0);
  const done = (run.delivered ?? 0) + (run.dead ?? 0);
  const over = run.phase === "finished" || run.phase === "failed";
  return (
    <div className={`run ${run.phase}`} data-testid="run" data-phase={run.phase} aria-live="polite">
      <div className="head">
        <strong>{title}</strong>
        {run.phase === "finished" ? (
          <Pill tone="good" icon="check">
            Recovered
          </Pill>
        ) : run.phase === "failed" ? (
          <Pill tone="bad" icon="warn">
            Stopped
          </Pill>
        ) : left > 0 ? (
          <Pill tone="warn" icon="warn">
            Fault for {left} s more
          </Pill>
        ) : (
          <Pill tone="busy" icon="replay">
            {run.phase === "sending" ? "Sending" : "Recovering"}
          </Pill>
        )}
      </div>
      {!over && <progress max={Math.max(1, total)} value={done} aria-label="Finished deliveries" />}
      {run.phase === "failed" ? (
        <p>{run.error}</p>
      ) : (
        <p>
          {count(run.accepted ?? 0)} accepted
          {!!run.duplicate && `, ${run.duplicate} recognised as duplicates`}
          {!!run.refused && `, ${run.refused} refused`}
          {total > 0 && `. ${count(run.delivered ?? 0)} delivered`}
          {!!run.dead && `, ${run.dead} dead`}
          {!!run.open && `, ${run.open} still open`}
          {!!run.tries && `, ${count(run.tries)} tries`}
          {!!run.taken_over && `, ${run.taken_over} taken over from the dead worker`}.
          {run.phase === "finished" &&
            ` Everything was finished ${run.took_s} s after ${run.fault_ends_at ? "the fault ended" : "the start"}.`}
        </p>
      )}
      {run.phase === "finished" && !!run.dead && (
        <a href="#/dead">
          <Icon name="replay" />
          Replay the dead letters
        </a>
      )}
    </div>
  );
}
