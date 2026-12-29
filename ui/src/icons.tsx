import type { ReactNode } from "react";

/** One drawing style for all icons: 24 px grid, 1.8 px line, the color of the text around it. */
const SHAPES = {
  pulse: "M3 12h4l3-8 4 16 3-8h4",
  list: "M8 6h13M8 12h13M8 18h13M3.5 6h.01M3.5 12h.01M3.5 18h.01",
  dead: "M4 7h16v13H4zM2 3h20v4H2zM9.5 11l5 5M14.5 11l-5 5",
  plug: "M9 3v5M15 3v5M6 8h12v3a6 6 0 0 1-12 0zM12 17v4",
  shield: "M12 3l8 3v6c0 4.5-3.2 7.8-8 9-4.8-1.2-8-4.5-8-9V6zM8.5 12l2.5 2.5 4.5-5",
  inbox: "M3 13l3-8h12l3 8v6H3zM3 13h5l1.5 3h5L16 13h5",
  check: "M4 12.5l5 5L20 6.5",
  cross: "M6 6l12 12M18 6L6 18",
  clock: "M12 7v5l3 2M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18z",
  send: "M21 3L10 14M21 3l-7 18-4-7-7-4z",
  queue: "M4 6h16v4H4zM4 14h10v4H4zM18 14l3 2-3 2",
  replay: "M4 5v5h5M4.6 10A8 8 0 1 1 4 14",
  worker: "M7 7h10v10H7zM10 3v4M14 3v4M10 17v4M14 17v4M3 10h4M3 14h4M17 10h4M17 14h4",
  plus: "M12 5v14M5 12h14",
  copy: "M9 9h11v11H9zM5 15H4V4h11v1",
  trash: "M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13M10 11v5M14 11v5",
  edit: "M4 20h4L19 9l-4-4L4 16zM13 7l4 4",
  warn: "M12 4l9 16H3zM12 10v4M12 17h.01",
  sun: "M12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8zM12 2v2M12 20v2M2 12h2M20 12h2M5 5l1.4 1.4M17.6 17.6L19 19M5 19l1.4-1.4M17.6 6.4L19 5",
  moon: "M20 14.5A8.5 8.5 0 0 1 9.5 4 8.5 8.5 0 1 0 20 14.5z",
  out: "M14 4h6v16h-6M10 8l-4 4 4 4M6 12h9",
  key: "M15 4a5 5 0 1 0-4.6 7L4 17.4V20h3v-2h2v-2h2l1.6-1.6A5 5 0 0 0 15 4zM16 8h.01",
  burst: "M13 2L5 14h6l-1 8 8-12h-6z",
  slow: "M7 3h10M7 21h10M8 3c0 5 8 5 8 9s-8 4-8 9M16 3c0 5-8 5-8 9s8 4 8 9",
  skip: "M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18zM6 6l12 12",
  arrow: "M5 12h14M13 6l6 6-6 6",
  target: "M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18zM12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8z",
  chart: "M4 4v16h16M8 15l4-5 3 3 5-7",
} as const;
export type IconName = keyof typeof SHAPES;

export function Icon({ name, spin }: { name: IconName; spin?: boolean }): ReactNode {
  return (
    <svg className={spin ? "icon spin" : "icon"} viewBox="0 0 24 24" aria-hidden="true">
      <path d={SHAPES[name]} />
    </svg>
  );
}
