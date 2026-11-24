// Chat load test (4.7): customers start conversations with the stores' widget keys and send
// messages, as the chat widget does; each reply is read to its end.
//
//   make load-test SCENARIO=questions|orders|mixed|ramp [BASE_URL=...]
//
// questions  help-center questions (search_knowledge_base)
// orders     where is my order, with the order number and email (verify_order, get_order)
// mixed      both, half each, at a steady rate
// ramp       the mixed traffic rising until replies slow down or fail
//
// Time to first words and the whole reply are measured on the server (the chat.turn.*
// metrics in Prometheus); k6 measures each request and checks that every reply ends with a
// "done" event, never an "error".

import http from "k6/http";
import { check, sleep } from "k6";
import { Counter, Rate, Trend } from "k6/metrics";

const BASE_URL = __ENV.BASE_URL || "http://host.docker.internal:8000";
const SCENARIO = __ENV.SCENARIO || "mixed";
const RATE = Number(__ENV.RATE || 60); // new conversations a minute (questions, orders, mixed)
const DURATION = __ENV.DURATION || "5m";
const STORES = JSON.parse(open("./.data/stores.json"));

const QUESTIONS = [
  "What is your return policy?",
  "How long does standard shipping take?",
  "Do you ship to Canada?",
  "How do I wash my sleeping bag?",
  "Can I return something I've used?",
  "How long do refunds take to show up?",
  "What does the warranty cover?",
  "How do I choose the right size?",
];

const replyTime = new Trend("reply_time", true);
const replyFailed = new Rate("reply_failed");
const rateLimited = new Counter("rate_limited");
const busy = new Counter("busy"); // refused at once by a full api task (503)

function steady(exec) {
  return {
    executor: "constant-arrival-rate",
    exec,
    rate: RATE,
    timeUnit: "1m",
    duration: DURATION,
    preAllocatedVUs: 50,
    maxVUs: 500,
  };
}

const SCENARIOS = {
  questions: { questions: steady("questions") },
  orders: { orders: steady("orders") },
  mixed: { mixed: steady("mixed") },
  ramp: {
    ramp: {
      executor: "ramping-arrival-rate",
      exec: "mixed",
      startRate: 1,
      timeUnit: "1s",
      preAllocatedVUs: 100,
      maxVUs: 1000,
      stages: [
        { target: 2, duration: "2m" },
        { target: 5, duration: "3m" },
        { target: 10, duration: "3m" },
        { target: 20, duration: "3m" },
        { target: 20, duration: "2m" },
      ],
    },
  },
};

export const options = {
  scenarios: SCENARIOS[SCENARIO],
  thresholds: {
    reply_failed: ["rate<0.01"],
    reply_time: ["p(95)<10000"],
  },
};

function pick(items) {
  return items[Math.floor(Math.random() * items.length)];
}

function headers(store) {
  return { "Content-Type": "application/json", "X-Widget-Key": store.widget_key };
}

function startConversation(store) {
  const res = http.post(`${BASE_URL}/chat/sessions`, null, {
    headers: headers(store),
    tags: { name: "start" },
  });
  if (res.status === 429) rateLimited.add(1, { name: "start" });
  if (!check(res, { "conversation started": (r) => r.status === 200 })) return null;
  return res.json("conversation");
}

function send(store, conversation, text) {
  const res = http.post(`${BASE_URL}/chat/messages`, JSON.stringify({ conversation, text }), {
    headers: headers(store),
    tags: { name: "message" },
    timeout: "120s",
  });
  if (res.status === 429) rateLimited.add(1, { name: "message" });
  if (res.status === 503) busy.add(1);
  const body = res.body || "";
  const ok = res.status === 200 && body.includes("event: done") && !body.includes("event: error");
  check(res, { "reply finished": () => ok });
  replyFailed.add(!ok);
  if (ok) replyTime.add(res.timings.duration);
  return ok;
}

export function questions() {
  const store = pick(STORES);
  const conversation = startConversation(store);
  if (!conversation) return;
  if (!send(store, conversation, pick(QUESTIONS))) return;
  sleep(2 + Math.random() * 3); // reading the reply
  send(store, conversation, pick(QUESTIONS));
}

export function orders() {
  const store = pick(STORES);
  const order = pick(store.orders);
  const conversation = startConversation(store);
  if (!conversation) return;
  if (!send(store, conversation, `Where is my order ${order.id}? My email is ${order.email}`)) {
    return;
  }
  sleep(2 + Math.random() * 3);
  send(store, conversation, `When will order ${order.id} arrive? Email ${order.email}`);
}

export function mixed() {
  if (Math.random() < 0.5) questions();
  else orders();
}
