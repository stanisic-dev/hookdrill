/** Two lines on one scale, and failed tries on their own strip below: trouble has its own place, not only a color. */
import { type PointerEvent, useState } from "react";
import type { Second } from "./live";
import { count } from "./parts";

const N = 120;
const W = 720;
const H = 150;
const STRIP = 26;

const nice = (max: number) => {
  const p = 10 ** Math.floor(Math.log10(Math.max(1, max)));
  return ([1, 2, 5, 10].find((m) => m * p >= max) ?? 10) * p;
};

export function Chart({ seconds }: { seconds: Second[] }) {
  const [at, setAt] = useState<number | null>(null);
  const data: Second[] = [
    ...Array.from({ length: Math.max(0, N - seconds.length) }, () => ({ t: 0, received: 0, delivered: 0, failed: 0 })),
    ...seconds.slice(-N),
  ];
  const top = Math.max(4, nice(Math.max(...data.map((s) => Math.max(s.received, s.delivered)))));
  const mostFailed = Math.max(1, ...data.map((s) => s.failed));
  const x = (i: number) => (i / (N - 1)) * W;
  const y = (v: number) => H - (v / top) * H;
  const line = (k: "received" | "delivered") =>
    data.map((s, i) => `${i ? "L" : "M"}${x(i).toFixed(1)} ${y(s[k]).toFixed(1)}`).join("");
  const move = (e: PointerEvent<SVGSVGElement>) => {
    const r = e.currentTarget.getBoundingClientRect();
    setAt(Math.max(0, Math.min(N - 1, Math.round(((e.clientX - r.left) / r.width) * (N - 1)))));
  };
  const shown = at === null ? null : data[at];
  const sum = (k: "received" | "delivered" | "failed") => count(data.reduce((n, s) => n + s[k], 0));
  return (
    <figure className="chart">
      <figcaption>
        <span>
          <i className="key received" /> Received <b>{shown ? shown.received : sum("received")}</b>
        </span>
        <span>
          <i className="key delivered" /> Delivered <b>{shown ? shown.delivered : sum("delivered")}</b>
        </span>
        <span>
          <i className="key failed" /> Failed tries <b>{shown ? shown.failed : sum("failed")}</b>
        </span>
        <span className="when">
          {shown
            ? shown.t
              ? `at ${new Date(shown.t * 1000).toLocaleTimeString("en-GB")}`
              : "no data yet"
            : "total, last 2 minutes"}
        </span>
      </figcaption>
      <div className="plot">
        <div className="axis" aria-hidden="true">
          <span>{count(top)}/s</span>
          <span>{count(top / 2)}</span>
          <span>0</span>
        </div>
        <svg
          viewBox={`0 0 ${W} ${H + STRIP + 6}`}
          preserveAspectRatio="none"
          role="img"
          aria-label={`Last two minutes: ${sum("received")} received, ${sum("delivered")} delivered, ${sum("failed")} failed tries`}
          onPointerMove={move}
          onPointerLeave={() => setAt(null)}
        >
          {[0, H / 2, H].map((g) => (
            <line key={g} className="grid" x1="0" x2={W} y1={g} y2={g} />
          ))}
          <path className="line received" d={line("received")} />
          <path className="line delivered" d={line("delivered")} />
          {data.map((s, i) => {
            const h = (s.failed / mostFailed) * STRIP;
            return s.failed ? (
              <rect key={s.t} className="bar failed" x={x(i) - 2} width="4" y={H + 6 + STRIP - h} height={h} />
            ) : null;
          })}
          {at !== null && <line className="cursor" x1={x(at)} x2={x(at)} y1="0" y2={H + STRIP + 6} />}
        </svg>
      </div>
      <div className="xaxis" aria-hidden="true">
        <span>2 min ago</span>
        <span>1 min</span>
        <span>now</span>
      </div>
    </figure>
  );
}
