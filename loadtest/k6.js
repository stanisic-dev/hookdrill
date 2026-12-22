// k6 run -e BASE=http://localhost:8000 -e SECRET=dev-secret-change-me -e RATE=300 -e DURATION=2m loadtest/k6.js
// Sends signed webhooks at a constant arrival rate; ~2 % are deliberate duplicates (same id re-sent).
import http from "k6/http";
import { check } from "k6";
import crypto from "k6/crypto";
import exec from "k6/execution";
import { Counter } from "k6/metrics";

// Responses by status code, so the summary shows exactly how many were accepted, duplicates, 503 backpressure or errors.
const byStatus = {};
for (const c of [200, 202, 401, 422, 500, 502, 503, 504]) byStatus[c] = new Counter(`status_${c}`);
const otherStatus = new Counter("status_other");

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
    "http_req_failed{expected:no}": ["rate<0.01"],
    http_req_duration: ["p(95)<250"],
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
  (byStatus[res.status] || otherStatus).add(1);
  check(res, { "accepted, duplicate or backpressure": (r) => r.status === 202 || r.status === 200 || r.status === 503 });
}
