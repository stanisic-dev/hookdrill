import { useCallback, useMemo, useState } from "react";
import { query } from "./api";
import { DeliveryDrawer } from "./DeliveryDrawer";
import type { Delivery } from "./deliveries";
import { Icon } from "./icons";
import { Action, Confirm, count, DeliveryTable, Empty, Loading, Panel, Problem, statusLabel } from "./parts";
import { useFresh, useHookdrill } from "./store";

type Page = { items: Delivery[]; next_cursor: string | null };
const STATUSES = ["pending", "queued", "delivering", "retrying", "delivered", "dead"] as const;

/** The list for both pages: everything, or only dead letters. */
export function DeliveriesPage({ dead, selected }: { dead?: boolean; selected?: string }) {
  const { api, sources, destinations, lab } = useHookdrill();
  const [status, setStatus] = useState("");
  const [source, setSource] = useState("");
  const [destination, setDestination] = useState("");
  const [more, setMore] = useState<Page | null>(null);
  const [asking, setAsking] = useState<number | null>(null);
  const [notice, setNotice] = useState("");
  const wanted = dead ? "dead" : status;
  const filter = useMemo(() => {
    setMore(null);
    return { status: wanted, source, destination_id: destination };
  }, [wanted, source, destination]);

  const read = useCallback(
    (signal: AbortSignal) => api.get<Page>(`/deliveries${query({ ...filter, limit: 50 })}`, signal),
    [api, filter],
  );
  const { data, error, again } = useFresh(read, () => true);
  const rows = data && [...data.items, ...(more?.items.filter((m) => !data.items.some((d) => d.id === m.id)) ?? [])];
  const cursor = more ? more.next_cursor : data?.next_cursor;
  const filtered = !!(source || destination || (!dead && status));
  const home = dead ? "#/dead" : "#/deliveries";

  const replay = (dry_run: boolean) =>
    api.post<{ matched: number; replayed: number }>("/deliveries/replay", {
      status: "dead",
      source: source || null,
      destination_id: destination || null,
      limit: 1000,
      dry_run,
    });

  return (
    <>
      <Panel
        icon={dead ? "dead" : "list"}
        title={dead ? "Dead letters" : "Deliveries"}
        extra={
          dead &&
          lab &&
          !!rows?.length && (
            <Action
              icon="replay"
              className="primary"
              run={async () => {
                setNotice("");
                setAsking((await replay(true)).matched);
              }}
            >
              {filtered ? "Replay these" : "Replay all"}
            </Action>
          )
        }
      >
        {dead && (
          <p className="hint">
            Hookdrill has stopped trying to deliver these. Fix the receiver, then replay them: nothing is lost.
          </p>
        )}
        <div className="filters">
          {!dead && (
            <label className="field">
              State
              <select value={status} onChange={(e) => setStatus(e.target.value)}>
                <option value="">All</option>
                {STATUSES.map((s) => (
                  <option key={s} value={s}>
                    {statusLabel(s)}
                  </option>
                ))}
              </select>
            </label>
          )}
          <label className="field">
            From source
            <select value={source} onChange={(e) => setSource(e.target.value)}>
              <option value="">All</option>
              {sources?.map((s) => (
                <option key={s.id} value={s.name}>
                  {s.name}
                </option>
              ))}
            </select>
          </label>
          <label className="field">
            To destination
            <select value={destination} onChange={(e) => setDestination(e.target.value)}>
              <option value="">All</option>
              {destinations?.map((d) => (
                <option key={d.id} value={d.id}>
                  {d.name}
                </option>
              ))}
            </select>
          </label>
        </div>
        {notice && (
          <p className="notice" role="status">
            <Icon name="check" />
            {notice}
          </p>
        )}
        {error && <Problem retry={again}>{error}</Problem>}
        {!rows ? (
          !error && <Loading />
        ) : rows.length ? (
          <>
            <DeliveryTable rows={rows} open={(id) => (location.hash = `${home}/${id}`)} />
            {cursor && (
              <div className="more">
                <Action
                  icon="plus"
                  run={async () => {
                    const next = await api.get<Page>(`/deliveries${query({ ...filter, limit: 50, cursor })}`);
                    setMore({ items: [...(more?.items ?? []), ...next.items], next_cursor: next.next_cursor });
                  }}
                >
                  Load older
                </Action>
              </div>
            )}
          </>
        ) : filtered ? (
          <Empty icon="list" title="Nothing matches these filters">
            <button
              type="button"
              onClick={() => {
                setStatus("");
                setSource("");
                setDestination("");
              }}
            >
              <Icon name="cross" />
              Clear the filters
            </button>
          </Empty>
        ) : dead ? (
          <Empty icon="check" title="No dead letters">
            <p>Every delivery has arrived or is still being tried.</p>
          </Empty>
        ) : (
          <Empty icon="inbox" title="No webhook has arrived yet">
            <a className="button primary" href="#/connections">
              <Icon name="plus" />
              Set up a connection
            </a>
          </Empty>
        )}
      </Panel>
      {asking !== null && (
        <Confirm
          title="Replay dead letters"
          icon="replay"
          text={
            <>
              {count(asking)} dead {asking === 1 ? "letter" : "letters"} will be sent again
              {asking > 1000 && ", the oldest 1,000 of them now"}. Each keeps its event id, so a receiver that already
              did the work can recognise it.
            </>
          }
          yes="Replay"
          run={async () => {
            const r = await replay(false);
            setNotice(`${count(r.replayed)} sent again. Follow them on the Live page.`);
            again();
          }}
          close={() => setAsking(null)}
        />
      )}
      {selected && <DeliveryDrawer key={selected} id={selected} close={() => (location.hash = home)} />}
    </>
  );
}
