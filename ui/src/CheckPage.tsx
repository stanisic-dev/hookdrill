/** Attacks a receiver with everything that goes wrong in real life, and says what to fix. */
import { useCallback, useEffect, useState } from "react";
import type { Simulation } from "./api";
import type { IconName } from "./icons";
import { Action, day, Empty, Loading, Panel, Pill, Problem } from "./parts";
import { message, useHookdrill } from "./store";

type Result = { scenario: string; status: "passed" | "failed" | "unverified" | "skipped"; why: string; fix: string };
type Report = { results: Result[]; requests: number; seconds: number };

const RESULT: Record<Result["status"], { icon: IconName; tone: string; label: string }> = {
  passed: { icon: "check", tone: "good", label: "Passed" },
  failed: { icon: "cross", tone: "bad", label: "Failed" },
  unverified: { icon: "warn", tone: "warn", label: "Not provable" },
  skipped: { icon: "skip", tone: "idle", label: "Skipped" },
};
const NAME: Record<string, string> = {
  valid: "A correct webhook",
  burst: "A burst",
  duplicates: "The same event many times",
  out_of_order: "Old news after new news",
  impatient: "Sender hangs up early",
  broken_upload: "Upload breaks off",
  slow_upload: "Very slow upload",
  bad_signature: "Wrong signature",
  bad_content: "Broken content",
  mass_replies: "Mass replies",
  calls: "Phone calls",
  receiver_500: "Receiver answers 500",
  receiver_slow: "Receiver is slow",
  receiver_drops: "Receiver drops connections",
};

export function CheckPage() {
  const { api, destinations, lab } = useHookdrill();
  const [runs, setRuns] = useState<Simulation[] | null>(null);
  const [chosen, setChosen] = useState("");
  const [shown, setShown] = useState("");
  const [error, setError] = useState<string | null>(null);
  const read = useCallback(
    () =>
      api.get<{ items: Simulation[] }>("/simulations?limit=10").then(
        (p) => {
          setRuns(p.items);
          setError(null);
        },
        (e) => setError(message(e)),
      ),
    [api],
  );
  const running = runs?.some((r) => r.status === "running") ?? false;
  useEffect(() => {
    void read();
    if (!running) return;
    const t = setInterval(read, 1500);
    return () => clearInterval(t);
  }, [read, running]);

  const targets = destinations?.filter((d) => d.url) ?? [];
  const target = targets.find((d) => d.id === chosen) ?? targets[0];
  const run = runs?.find((r) => r.id === shown) ?? runs?.[0];
  const start = async () => {
    const base = lab?.receiver?.url.replace(/hook$/, "");
    const isTest = !!base && target?.url?.startsWith(base);
    // The test receiver tells how often it did the work and can break on purpose, so nothing stays unproven.
    const inside = isTest ? { probe_url: `${base}effects`, control_url: `${base}fail` } : {};
    const s = await api.post<Simulation>("/simulations", { destination_id: target?.id, ...inside });
    setShown(s.id);
    await read();
  };
  return (
    <Panel icon="shield" title="Receiver check">
      <p className="hint">
        Sends duplicates, bursts, wrong signatures and broken uploads to a destination and tells you what your receiver
        does wrong. Takes about a minute. Use a test environment: the events are invented, but the requests are real.
      </p>
      {destinations && !targets.length ? (
        <Empty icon="target" title="There is no destination to check">
          <a className="button primary" href="#/connections">
            Set up a connection
          </a>
        </Empty>
      ) : (
        lab && (
          <div className="filters">
            <label className="field">
              Destination
              <select value={target?.id} onChange={(e) => setChosen(e.target.value)}>
                {targets.map((d) => (
                  <option key={d.id} value={d.id}>
                    {d.name}
                  </option>
                ))}
              </select>
            </label>
            <Action icon="shield" className="primary" disabled={running || !target} run={start}>
              {running ? "Running" : "Start the check"}
            </Action>
          </div>
        )
      )}
      {error && <Problem retry={read}>{error}</Problem>}
      {!runs && !error && <Loading />}
      {!!runs?.length && runs.length > 1 && (
        <label className="field narrow">
          Report
          <select value={run?.id} onChange={(e) => setShown(e.target.value)}>
            {runs.map((r) => (
              <option key={r.id} value={r.id}>
                {day(r.created_at)} · {r.status === "unverified" ? "not everything provable" : r.status}
              </option>
            ))}
          </select>
        </label>
      )}
      {run && <ReportView run={run} />}
    </Panel>
  );
}

function ReportView({ run }: { run: Simulation }) {
  if (run.status === "running") return <Loading />;
  if (!run.report) return <Problem>{run.error ?? "The check stopped"}</Problem>;
  const report = run.report as unknown as Report;
  const failed = report.results.filter((r) => r.status === "failed").length;
  const open = !failed && run.status === "unverified";
  return (
    <div data-testid="report">
      <div className="summary">
        <Pill tone={failed ? "bad" : open ? "warn" : "good"} icon={failed ? "cross" : open ? "warn" : "check"}>
          {failed
            ? `${failed} of ${report.results.length} failed`
            : open
              ? "No mistake found, but not everything could be checked"
              : "No mistake found"}
        </Pill>
        <span className="dim">
          {report.requests} requests in {Math.round(report.seconds)} s to {run.url}
        </span>
      </div>
      <ul className="results">
        {report.results.map((r) => (
          <li key={r.scenario}>
            <Pill tone={RESULT[r.status].tone} icon={RESULT[r.status].icon}>
              {RESULT[r.status].label}
            </Pill>
            <div>
              <strong>{NAME[r.scenario] ?? r.scenario}</strong>
              <p>{r.why}</p>
              {r.fix && r.status !== "passed" && <p className="fix">{r.fix}</p>}
            </div>
          </li>
        ))}
      </ul>
    </div>
  );
}
