import { type FormEvent, type ReactNode, useState } from "react";
import type { Destination, Source, SourceKind } from "./api";
import { Icon } from "./icons";
import { Confirm, Copy, Dialog, Empty, Loading, Panel, Pill, Problem } from "./parts";
import { message, useHookdrill } from "./store";

const KINDS: { id: SourceKind; name: string; secret: string }[] = [
  { id: "standard", name: "Standard Webhooks", secret: "Leave empty and Hookdrill creates one." },
  { id: "github", name: "GitHub", secret: "Leave empty and Hookdrill creates one to paste into GitHub." },
  { id: "stripe", name: "Stripe", secret: "Copy it from the endpoint page in Stripe (whsec_…)." },
  { id: "shopify", name: "Shopify", secret: "Copy it from the notification settings in Shopify." },
  { id: "generic", name: "Other (HMAC-SHA256)", secret: "Leave empty and Hookdrill creates one." },
];
const kindName = (k: SourceKind) => KINDS.find((x) => x.id === k)?.name ?? k;

type Open =
  | { what: "destination"; edit?: Destination; test?: boolean }
  | { what: "source"; edit?: Source }
  | { what: "send"; source: Source }
  | { what: "delete"; path: string; name: string; text: string }
  | { what: "secret"; name: string; secret: string; text: ReactNode };

export function ConnectionsPage() {
  const { api, sources, destinations, lab, error, reload } = useHookdrill();
  const [open, setOpen] = useState<Open | null>(null);
  const close = () => setOpen(null);
  const prefix = lab?.receiver?.url.replace(/hook$/, "");
  const hasTest = !!prefix && !!destinations?.some((d) => d.url?.startsWith(prefix));
  const admin = lab !== null;
  return (
    <>
      {error && <Problem retry={reload}>{error}</Problem>}
      <Panel
        icon="target"
        title="Destinations"
        extra={
          admin && (
            <span className="buttons">
              {lab.receiver && !hasTest && !!destinations?.length && (
                <button type="button" onClick={() => setOpen({ what: "destination", test: true })}>
                  <Icon name="shield" />
                  Add the test receiver
                </button>
              )}
              <button type="button" className="primary" onClick={() => setOpen({ what: "destination" })}>
                <Icon name="plus" />
                Add destination
              </button>
            </span>
          )
        }
      >
        <p className="hint">Your applications. Hookdrill signs every request and keeps trying until they answer 2xx.</p>
        {!destinations ? (
          !error && <Loading />
        ) : destinations.length ? (
          <ul className="cards">
            {destinations.map((d) => (
              <li key={d.id}>
                <div className="head">
                  <strong>{d.name}</strong>
                  {prefix && d.url?.startsWith(prefix) && (
                    <Pill tone="idle" icon="shield">
                      Test receiver
                    </Pill>
                  )}
                </div>
                <code className="url">{d.url ?? "built-in example: reads a support ticket"}</code>
                <p className="dim">
                  {d.timeout_s} s time limit · {d.max_attempts} tries
                </p>
                {admin && (
                  <div className="buttons">
                    {d.url && (
                      <button type="button" className="small" onClick={() => setOpen({ what: "destination", edit: d })}>
                        <Icon name="edit" />
                        Edit
                      </button>
                    )}
                    <button
                      type="button"
                      className="small"
                      onClick={() =>
                        setOpen({
                          what: "delete",
                          path: `/destinations/${d.id}`,
                          name: d.name,
                          text: "New webhooks are no longer sent there. The history stays.",
                        })
                      }
                    >
                      <Icon name="trash" />
                      Delete
                    </button>
                  </div>
                )}
              </li>
            ))}
          </ul>
        ) : (
          <Empty icon="target" title="No destination yet">
            <p>Start with the built-in test receiver, or add your own application.</p>
            {lab?.receiver && (
              <button type="button" className="primary" onClick={() => setOpen({ what: "destination", test: true })}>
                <Icon name="shield" />
                Add the test receiver
              </button>
            )}
          </Empty>
        )}
      </Panel>
      <Panel
        icon="inbox"
        title="Sources"
        extra={
          admin && (
            <button type="button" className="primary" onClick={() => setOpen({ what: "source" })}>
              <Icon name="plus" />
              Add source
            </button>
          )
        }
      >
        <p className="hint">Who sends webhooks to Hookdrill. Each source has its own address and its own secret.</p>
        {!sources ? (
          !error && <Loading />
        ) : sources.length ? (
          <ul className="cards">
            {sources.map((s) => (
              <li key={s.id}>
                <div className="head">
                  <strong>{s.name}</strong>
                  <span className="dim">{kindName(s.kind)}</span>
                </div>
                <Copy text={`${location.origin}${s.webhook_path}`} label="webhook address" />
                <p className="dim">
                  {s.destination_ids.length
                    ? `Sends to ${s.destination_ids.map((id) => destinations?.find((d) => d.id === id)?.name ?? "…").join(", ")}`
                    : "Goes nowhere yet: choose a destination"}
                  {s.rotating_secret && " · old and new secret are both valid"}
                </p>
                {admin && (
                  <div className="buttons">
                    <button type="button" className="small" onClick={() => setOpen({ what: "send", source: s })}>
                      <Icon name="send" />
                      Send test webhook
                    </button>
                    <button type="button" className="small" onClick={() => setOpen({ what: "source", edit: s })}>
                      <Icon name="edit" />
                      Edit
                    </button>
                    <button
                      type="button"
                      className="small"
                      onClick={() =>
                        setOpen({
                          what: "delete",
                          path: `/sources/${s.id}`,
                          name: s.name,
                          text: "Its address stops accepting webhooks at once. The history stays.",
                        })
                      }
                    >
                      <Icon name="trash" />
                      Delete
                    </button>
                  </div>
                )}
              </li>
            ))}
          </ul>
        ) : (
          <Empty icon="inbox" title="No source yet">
            <p>A source gives you the address that you paste into GitHub, Stripe or your own sender.</p>
          </Empty>
        )}
      </Panel>
      {open?.what === "destination" && (
        <DestinationForm edit={open.edit} test={open.test} close={close} created={(o) => setOpen(o)} />
      )}
      {open?.what === "source" && <SourceForm edit={open.edit} close={close} created={(o) => setOpen(o)} />}
      {open?.what === "send" && <SendTest source={open.source} close={close} />}
      {open?.what === "delete" && (
        <Confirm
          title={`Delete ${open.name}`}
          icon="trash"
          text={open.text}
          yes="Delete"
          danger
          run={async () => {
            await api.call("DELETE", open.path);
            await reload();
          }}
          close={close}
        />
      )}
      {open?.what === "secret" && (
        <Dialog title={`Secret of ${open.name}`} icon="key" close={close}>
          <p>{open.text}</p>
          <Copy text={open.secret} label="secret" />
          <p className="dim">It is shown only once. Hookdrill stores it encrypted.</p>
          <footer>
            <button type="button" className="primary" onClick={close}>
              <Icon name="check" />
              Done
            </button>
          </footer>
        </Dialog>
      )}
    </>
  );
}

function Form(p: {
  title: string;
  save: string;
  submit: (f: FormData) => Promise<unknown>;
  close: () => void;
  children: ReactNode;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const go = async (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await p.submit(new FormData(e.currentTarget));
    } catch (x) {
      setError(message(x));
      setBusy(false);
    }
  };
  return (
    <Dialog title={p.title} icon="edit" close={p.close}>
      <form onSubmit={go}>
        {p.children}
        {error && <Problem>{error}</Problem>}
        <footer>
          <button type="button" onClick={p.close}>
            <Icon name="cross" />
            Cancel
          </button>
          <button type="submit" className="primary" disabled={busy}>
            <Icon name={busy ? "replay" : "check"} spin={busy} />
            {p.save}
          </button>
        </footer>
      </form>
    </Dialog>
  );
}

const text = (f: FormData, k: string) => String(f.get(k) ?? "").trim();

function NameField({ value }: { value?: string }) {
  return (
    <label className="field">
      Name
      <input
        name="name"
        required
        defaultValue={value}
        pattern="[a-z0-9][a-z0-9\-]*"
        title="Lower-case letters, digits and -"
        autoComplete="off"
        spellCheck={false}
      />
    </label>
  );
}

type FormProps = { close: () => void; created: (o: Open | null) => void };

function DestinationForm({ edit, test, close, created }: FormProps & { edit?: Destination; test?: boolean }) {
  const { api, lab, reload } = useHookdrill();
  const receiver = test ? lab?.receiver : undefined;
  return (
    <Form
      title={edit ? `Edit ${edit.name}` : receiver ? "Add the test receiver" : "Add destination"}
      save={edit ? "Save" : "Add"}
      close={close}
      submit={async (f) => {
        const body = {
          url: text(f, "url"),
          timeout_s: Number(text(f, "timeout_s")),
          max_attempts: Number(text(f, "max_attempts")),
        };
        if (edit) {
          await api.call("PATCH", `/destinations/${edit.id}`, body);
          await reload();
          return close();
        }
        const own = text(f, "secret");
        const d = await api.post<{ name: string; secret: string }>("/destinations", {
          ...body,
          name: text(f, "name"),
          ...(own ? { secret: own } : {}),
        });
        await reload();
        created(
          own
            ? null
            : {
                what: "secret",
                name: d.name,
                secret: d.secret,
                text: "Your application uses this secret to check that a request really comes from Hookdrill.",
              },
        );
      }}
    >
      {!edit && <NameField value={receiver ? "test-receiver" : ""} />}
      <label className="field">
        Address
        <input
          name="url"
          type="url"
          required
          defaultValue={edit?.url ?? receiver?.url}
          placeholder="https://example.com/webhooks"
          spellCheck={false}
        />
      </label>
      {!edit &&
        (receiver ? (
          <input type="hidden" name="secret" value={receiver.secret} />
        ) : (
          <label className="field">
            Signing secret
            <input
              name="secret"
              autoComplete="off"
              spellCheck={false}
              placeholder="Leave empty and Hookdrill creates one"
            />
          </label>
        ))}
      <div className="pair">
        <label className="field">
          Time limit, seconds
          <input
            name="timeout_s"
            type="number"
            min={1}
            max={30}
            required
            defaultValue={edit?.timeout_s ?? (receiver ? 5 : 15)}
          />
        </label>
        <label className="field">
          Tries before it is a dead letter
          <input name="max_attempts" type="number" min={1} max={30} required defaultValue={edit?.max_attempts ?? 12} />
        </label>
      </div>
      {receiver && <p className="hint">Runs next to Hookdrill, records what it did, and can break on purpose.</p>}
    </Form>
  );
}

function SourceForm({ edit, close, created }: FormProps & { edit?: Source }) {
  const { api, destinations, reload } = useHookdrill();
  const [kind, setKind] = useState<SourceKind>(edit?.kind ?? "standard");
  const theirs = kind === "stripe" || kind === "shopify";
  return (
    <Form
      title={edit ? `Edit ${edit.name}` : "Add source"}
      save={edit ? "Save" : "Add"}
      close={close}
      submit={async (f) => {
        const destination_ids = f.getAll("destination");
        const secret = text(f, "secret");
        if (edit) {
          await api.call("PATCH", `/sources/${edit.id}`, { destination_ids, ...(secret ? { secret } : {}) });
          await reload();
          return close();
        }
        const s = await api.post<{ name: string; secret: string; webhook_path: string }>("/sources", {
          name: text(f, "name"),
          kind,
          destination_ids,
          ...(secret ? { secret } : {}),
        });
        await reload();
        created(
          secret
            ? null
            : {
                what: "secret",
                name: s.name,
                secret: s.secret,
                text: `Give the sender this secret and the address ${location.origin}${s.webhook_path}`,
              },
        );
      }}
    >
      {!edit && (
        <>
          <NameField />
          <label className="field">
            Who sends
            <select value={kind} onChange={(e) => setKind(e.target.value as SourceKind)}>
              {KINDS.map((k) => (
                <option key={k.id} value={k.id}>
                  {k.name}
                </option>
              ))}
            </select>
          </label>
        </>
      )}
      <label className="field">
        {edit ? "New signing secret" : "Signing secret"}
        <input name="secret" required={!edit && theirs} minLength={8} autoComplete="off" spellCheck={false} />
        <small>
          {edit
            ? "Leave empty to keep the current one. After a change both are valid, so no webhook is lost."
            : KINDS.find((k) => k.id === kind)?.secret}
        </small>
      </label>
      <fieldset>
        <legend>Send to</legend>
        {destinations?.length ? (
          destinations.map((d) => (
            <label key={d.id} className="check">
              <input
                type="checkbox"
                name="destination"
                value={d.id}
                defaultChecked={edit ? edit.destination_ids.includes(d.id) : destinations.length === 1}
              />
              <span className="box">
                <Icon name="check" />
              </span>
              {d.name}
            </label>
          ))
        ) : (
          <p className="dim">There is no destination yet. You can choose one later.</p>
        )}
      </fieldset>
    </Form>
  );
}

function SendTest({ source, close }: { source: Source; close: () => void }) {
  const { api } = useHookdrill();
  return (
    <Form
      title={`Test webhook from ${source.name}`}
      save="Send"
      close={close}
      submit={async (f) => {
        let data: unknown;
        try {
          data = JSON.parse(text(f, "data"));
        } catch {
          throw new Error("Data must be valid JSON");
        }
        if (typeof data !== "object" || data === null || Array.isArray(data))
          throw new Error("Data must be a JSON object");
        const r = await api.post<{
          status_code: number;
          event_id: string | null;
          deliveries: number;
          detail: string | null;
        }>(`/sources/${source.id}/test`, { type: text(f, "type"), data });
        if (r.status_code >= 300) throw new Error(`Refused with HTTP ${r.status_code}: ${r.detail ?? ""}`);
        const ev = await api.get<{ deliveries: { id: string }[] }>(`/events/${r.event_id}`);
        const first = ev.deliveries[0];
        if (!first) throw new Error("Accepted and stored, but this source sends to no destination");
        close();
        location.hash = `#/deliveries/${first.id}`;
      }}
    >
      <p className="hint">Signed with the secret of this source and handled like any webhook from outside.</p>
      <label className="field">
        Event type
        <input name="type" required defaultValue="order.paid" spellCheck={false} />
      </label>
      <label className="field">
        Data
        <textarea
          name="data"
          rows={5}
          spellCheck={false}
          defaultValue={'{\n  "order": 1042,\n  "amount": "49.00"\n}'}
        />
      </label>
    </Form>
  );
}
