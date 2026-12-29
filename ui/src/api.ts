/** REST calls. The types come from openapi.json, so a change in the API that breaks the screen breaks the build. */
import type { components } from "./api-types";

type S = components["schemas"];
export type Source = S["Source"];
export type Destination = S["Destination"];
export type DeliveryDetail = S["Delivery"];
export type Attempt = S["Attempt"];
export type EventDetail = S["Event"];
export type Simulation = S["Simulation"];
export type Lab = S["Lab"];
export type SourceKind = S["SourceKind"];

export class ApiError extends Error {
  constructor(
    readonly status: number,
    readonly code: string,
    message: string,
  ) {
    super(message);
  }
}

export class Api {
  /** `onRefused` is called when the key is not valid (any more). */
  constructor(
    private readonly key: string,
    private readonly onRefused: () => void = () => {},
  ) {}

  async call<T>(method: string, path: string, body?: unknown, signal?: AbortSignal): Promise<T> {
    for (let tries = 1; ; tries++) {
      let r: Response;
      try {
        r = await fetch(`/v1${path}`, {
          method,
          signal,
          headers: { authorization: `Bearer ${this.key}`, ...(body ? { "content-type": "application/json" } : {}) },
          body: body ? JSON.stringify(body) : undefined,
        });
      } catch (e) {
        if (signal?.aborted) throw e;
        throw new ApiError(0, "unreachable", "Hookdrill does not answer. Is it running?");
      }
      if (r.ok) return (r.status === 204 ? undefined : await r.json()) as T;
      if (r.status === 429 && tries < 4) {
        await new Promise((go) => setTimeout(go, 1000 * Number(r.headers.get("retry-after") ?? 1)));
        continue;
      }
      const p = (await r.json().catch(() => null)) as S["Problem"] | null;
      if (r.status === 401) this.onRefused();
      const fields = p?.errors?.map((x) => `${String(x.field).replace("body.", "")}: ${x.message}`).join("; ");
      throw new ApiError(r.status, p?.code ?? "unknown", fields || p?.detail || `HTTP ${r.status}`);
    }
  }

  get = <T>(path: string, signal?: AbortSignal) => this.call<T>("GET", path, undefined, signal);
  post = <T>(path: string, body: unknown = {}) => this.call<T>("POST", path, body);
}

/** Leaves out empty values. */
export function query(params: Record<string, string | number | undefined | null>): string {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v !== undefined && v !== null && v !== "") q.set(k, String(v));
  return q.size ? `?${q}` : "";
}
