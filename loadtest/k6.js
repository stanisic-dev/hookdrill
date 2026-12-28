// k6 run -e BASE=http://localhost:8000 -e SECRET=dev-secret-change-me -e RATE=300 -e DURATION=2m loadtest/k6.js
// Sends signed webhooks at a constant arrival rate; ~2 % are deliberate duplicates (same id re-sent).
import http from "k6/http";
import crypto from "k6/crypto";
import exec from "k6/execution";
import { Counter, Rate, Trend } from "k6/metrics";

// Every response lands in exactly one bucket. A 503 with Retry-After is a deliberate refusal (load shedding or
// backpressure: nothing was stored, the sender should retry). It is still a 5xx on the wire, so it gets its own
// counter and is never mixed with real errors.
const accepted = new Counter("accepted_202");
const duplicate = new Counter("duplicate_200");
const shed = new Counter("refused_503");
const errors = new Counter("unexpected_errors"); // any other status, 503 without Retry-After, or no response at all
const shedRate = new Rate("refused_rate");
const acceptedMs = new Trend("accepted_ms", true);

const BASE = __ENV.BASE || "http://localhost:8000";
const SECRET = __ENV.SECRET || "dev-secret-change-me";
const RUN = __ENV.RUN || String(Date.now());
const SUBJECTS = ["Where is my package?", "Charged twice", "Wrong size, want to return", "Cannot log in", "Checkout fails with error 500", "Question about product"];

export const options = {
  scenarios: {
    steady: {
      executor: "constant-arrival-rate",
      rate: Number(__ENV.RATE || 200), timeUnit: "1s",
      duration: __ENV.DURATION || "2m",
      preAllocatedVUs: Number(__ENV.VUS || 200), maxVUs: Number(__ENV.MAXVUS || 600),
    },
  },
  thresholds: {
    unexpected_errors: ["count==0"],
    accepted_ms: [`p(95)<${__ENV.P95_MS || 500}`],
    refused_rate: [`rate<=${__ENV.MAX_REFUSED || 0.01}`],
  },
  summaryTrendStats: ["avg", "med", "p(90)", "p(95)", "p(99)", "max"],
};

export default function () {
  const i = exec.scenario.iterationInTest;
  const dup = i > 0 && i % 50 === 0;
  const id = `${RUN}-${dup ? i - 1 : i}`;
  const s = SUBJECTS[i % SUBJECTS.length];
  const body = JSON.stringify({ id, type: "ticket.created", data: { subject: s, body: `${s}. Order #${i}. Please help, this is the second time.` } });
  const ts = Math.floor(Date.now() / 1000);
  const sig = "sha256=" + crypto.hmac("sha256", SECRET, `${ts}.${body}`, "hex");
  const res = http.post(`${BASE}/webhooks/demo`, body, {
    headers: { "content-type": "application/json", "x-timestamp": String(ts), "x-signature": sig },
    responseCallback: http.expectedStatuses(200, 202, 503),
  });
  const refused = res.status === 503 && res.headers["Retry-After"] !== undefined;
  shedRate.add(refused);
  if (res.status === 202) {
    accepted.add(1);
    acceptedMs.add(res.timings.duration);
  } else if (res.status === 200) {
    duplicate.add(1);
  } else if (refused) {
    shed.add(1);
  } else {
    errors.add(1, { status: String(res.status) });
  }
}

// Counters that never fired are missing from k6's summary; write zeros explicitly.
export function setup() {
  for (const c of [accepted, duplicate, shed, errors]) c.add(0);
}
