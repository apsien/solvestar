// Stand-in api for the mocked tests:
// - GET /chat/widget for the widget page's server-side check (proxy.ts). The browser's
//   chat calls are intercepted in each test.
// - /oidc/*: an identity provider for the console's sign-in, whose sign-in page asks only
//   for a user name, and /console/*: the api's console endpoints, for the users below.
//   These are called by the Next.js server, so they can't be intercepted in the browser.
// - /umami/script.js: a stand-in for Umami's script (4.9), which the web app serves at
//   /stats/script.js; it records in window.counted what Umami's would send.
import { createHash } from "node:crypto";
import { createServer } from "node:http";

const BASE = "http://localhost:3199";
const ISSUER = `${BASE}/oidc`;
const CLIENT = `Basic ${Buffer.from("solvestar-console:solvestar-console-local-secret").toString("base64")}`;
const OUTDOOR = { id: "eastwind-outdoor", name: "Eastwind Outdoor" };
const HOME = { id: "eastwind-home", name: "Eastwind Home" };
const USERS = {
  olivia: { username: "olivia", name: "Olivia Park", role: "agent", stores: [OUTDOOR] },
  sam: { username: "sam", name: "Sam Rivera", role: "supervisor", stores: [OUTDOOR] },
  ada: { username: "ada", name: "Ada Okafor", role: "admin", stores: [HOME, OUTDOOR] },
  nobody: { username: "nobody", name: "No Role", role: null, stores: [OUTDOOR] },
};
const CONVERSATION = {
  id: "0b1c2d3e-0000-4000-8000-000000000001",
  channel: "chat",
  status: "escalated",
  intent: "order_status",
  assigned_to: null,
  ticket: "5001",
  started_at: "2026-11-20T09:00:00Z",
  resolved_at: null,
  closed_at: null,
  messages: [
    { role: "customer", text: "Where is my tent order?", at: "2026-11-20T09:00:00Z" },
    { role: "assistant", text: "Let me check that for you.", at: "2026-11-20T09:00:05Z" },
    { role: "system", text: "Handed to the support team: asked for a person", at: "2026-11-20T09:01:00Z" },
  ],
  audit: [
    {
      at: "2026-11-20T09:01:00Z",
      actor: "system",
      event: "conversation.escalated",
      details: { reason: "asked for a person" },
    },
  ],
};
const codes = new Map(); // code -> { user, challenge, redirectUri }

// The business dashboard: the last `days` days to 2026-11-20, with the same counts each day.
function dashboard(days) {
  const daily = Array.from({ length: days }, (_, i) => ({
    date: new Date(Date.UTC(2026, 10, 20 - (days - 1 - i))).toISOString().slice(0, 10),
    conversations: 4,
    escalations: 1,
    resolved_by_ai: 2,
    resolved_by_team: 1,
    model_cost_usd: "0.0400",
  }));
  return {
    from: daily[0].date,
    to: daily.at(-1).date,
    totals: {
      conversations: 4 * days,
      by_channel: { chat: 3 * days, email: days },
      by_intent: { order_status: 2 * days, returns_refunds: days, unknown: days },
      outcomes: 3 * days,
      automated: 2 * days,
      automated_resolution_rate: 2 / 3,
      escalations: days,
      escalations_by_reason: { customer_asked: days, abusive: 0, high_risk: 0, model: 0, system: 0 },
      resolved_by_ai: 2 * days,
      resolved_by_team: days,
      model_cost_usd: (0.04 * days).toFixed(4),
      cost_per_resolution_usd: (0.04 / 3).toFixed(4),
    },
    daily,
  };
}

function json(response, status, body) {
  response.writeHead(status, { "Content-Type": "application/json" }).end(JSON.stringify(body));
}

async function read(request) {
  let body = "";
  for await (const chunk of request) body += chunk;
  return body;
}

async function form(request) {
  return new URLSearchParams(await read(request));
}

async function oidc(request, response, url) {
  const path = url.pathname.slice("/oidc".length);
  if (path === "/.well-known/openid-configuration") {
    return json(response, 200, {
      issuer: ISSUER,
      authorization_endpoint: `${ISSUER}/auth`,
      token_endpoint: `${ISSUER}/token`,
      end_session_endpoint: `${ISSUER}/logout`,
    });
  }
  if (path === "/auth") {
    const q = url.searchParams;
    response.writeHead(200, { "Content-Type": "text/html" }).end(
      `<form method="post" action="/oidc/login">
         <label>User name <input id="username" name="username"></label>
         <input type="hidden" name="state" value="${q.get("state")}">
         <input type="hidden" name="challenge" value="${q.get("code_challenge")}">
         <input type="hidden" name="redirect_uri" value="${q.get("redirect_uri")}">
         <button id="kc-login">Sign in</button>
       </form>`,
    );
    return;
  }
  if (path === "/login") {
    const f = await form(request);
    const code = crypto.randomUUID();
    codes.set(code, { user: f.get("username"), challenge: f.get("challenge"), redirectUri: f.get("redirect_uri") });
    const back = new URL(f.get("redirect_uri"));
    back.search = new URLSearchParams({ code, state: f.get("state") }).toString();
    response.writeHead(302, { Location: back.href }).end();
    return;
  }
  if (path === "/token") {
    const f = await form(request);
    if (request.headers.authorization !== CLIENT) return json(response, 401, { error: "invalid_client" });
    let user;
    if (f.get("grant_type") === "authorization_code") {
      const login = codes.get(f.get("code"));
      codes.delete(f.get("code"));
      const challenge = createHash("sha256").update(f.get("code_verifier") ?? "").digest("base64url");
      if (!login || login.challenge !== challenge || login.redirectUri !== f.get("redirect_uri")) {
        return json(response, 400, { error: "invalid_grant" });
      }
      user = login.user;
    } else {
      user = (f.get("refresh_token") ?? "").replace(/^refresh-/, "");
    }
    return json(response, 200, {
      access_token: `token-${user}`,
      refresh_token: `refresh-${user}`,
      id_token: `id-${user}`,
      expires_in: 300,
    });
  }
  if (path === "/logout") {
    response.writeHead(302, { Location: url.searchParams.get("post_logout_redirect_uri") }).end();
    return;
  }
  response.writeHead(404).end();
}

// A second escalated conversation whose chat the takeover test takes over, replies in, and
// releases; it keeps its state here (only that test changes it).
// POST /test/reset?what=chat puts it back as it started.
const newChat = () => ({
  ...CONVERSATION,
  id: "0b1c2d3e-0000-4000-8000-000000000002",
  ticket: "5002",
  messages: [{ role: "customer", text: "Can someone help with my return?", at: "2026-11-20T10:00:00Z" }],
  audit: [],
});
let CHAT = newChat();

// Home's settings, which the settings tests change, and the decisions sent on Outdoor's
// pending approval (the approval test); POST /test/reset?what=settings (the theme and
// policy), ?what=rollout, or ?what=decisions.
// Each test resets only its own, since tests run at the same time.
const POLICY_SOURCE = "version: 2\nrules: []\ndefaults:\n  issue_refund: allow\n";
const INTENTS = ["order_status", "returns_refunds", "order_change_cancel"];
const newSettings = () => ({
  theme: { color: null, logo_url: null },
  policy: { version: 2, source: POLICY_SOURCE, saved_by: null, saved_at: null, history: [] },
  rollout: {
    stages: ["off", "shadow", "production"],
    default: { stage: "production", updated_by: null, at: null },
    intents: Object.fromEntries(INTENTS.map((intent) => [intent, null])),
  },
});
let SETTINGS = newSettings();
let DECISIONS = [];
const APPROVAL = {
  id: "a1b2c3d4-0000-4000-8000-000000000001",
  conversation_id: CONVERSATION.id,
  change: "refund $120.00 on order EO-200002",
  rules: [{ id: "refund-approval-amount", reason: "Refunds over $100 are reviewed by the support team first." }],
  requested_at: "2026-11-20T09:00:00Z",
  due_at: "2026-11-21T09:00:00Z",
};

async function console_(request, response, url) {
  const user = USERS[(request.headers.authorization ?? "").replace(/^Bearer token-/, "")];
  if (!user) return json(response, 401, { detail: "Sign in to use the console" });
  if (!user.role) return json(response, 403, { detail: "This needs the agent role" });
  if (url.pathname === "/console/me") return json(response, 200, user);
  const [, , , store, view, id, action] = url.pathname.split("/");
  if (!user.stores.some((s) => s.id === store)) return json(response, 403, { detail: "Not your store" });
  const outdoor = store === OUTDOOR.id;
  const rank = { agent: 0, supervisor: 1, admin: 2 }[user.role];
  if (["approvals", "dashboard", "policy", "theme", "rollout"].includes(view)) {
    if (rank < (view === "approvals" || view === "dashboard" ? 1 : 2)) {
      return json(response, 403, { detail: "Not allowed" });
    }
  }
  if (view === "dashboard") return json(response, 200, dashboard(Number(url.searchParams.get("days"))));
  if (view === "approvals" && id) {
    const { approved, note } = JSON.parse(await read(request));
    if (!approved && !note) return json(response, 422, { detail: "A rejection needs a note for the customer" });
    DECISIONS.push({ id, approved, note, by: user.username });
    return json(response, 200, { status: "sent" });
  }
  if (view === "approvals") {
    const decided = DECISIONS.some((d) => d.id === APPROVAL.id);
    return json(response, 200, { approvals: outdoor && !decided ? [APPROVAL] : [] });
  }
  if (view === "theme") {
    if (request.method === "PUT") {
      const theme = JSON.parse(await read(request));
      if (theme.color && !/^#[0-9a-f]{6}$/i.test(theme.color)) return json(response, 422, { detail: "Bad colour" });
      SETTINGS.theme = theme;
    }
    return json(response, 200, SETTINGS.theme);
  }
  if (view === "rollout") {
    if (request.method === "PUT") {
      const { intent, stage } = JSON.parse(await read(request));
      const setting = stage ? { stage, updated_by: user.username, at: new Date().toISOString() } : null;
      if (intent === "*") SETTINGS.rollout.default = setting ?? { stage: "production", updated_by: null, at: null };
      else SETTINGS.rollout.intents[intent] = setting;
    }
    return json(response, 200, SETTINGS.rollout);
  }
  if (view === "policy") {
    if (request.method === "PUT") {
      const { source, based_on } = JSON.parse(await read(request));
      const current = SETTINGS.policy.version;
      if (based_on !== current) {
        return json(response, 409, { detail: `The policy changed since you opened it: it's now version ${current}` });
      }
      if (!source.includes("defaults:")) {
        return json(response, 422, { detail: "Not a valid policy: defaults: Field required" });
      }
      const version = current + 1;
      const saved_at = new Date().toISOString();
      SETTINGS.policy = {
        version,
        source: source.replace(/^version:.*$/m, `version: ${version}`),
        saved_by: user.username,
        saved_at,
        history: [{ version, saved_by: user.username, saved_at }, ...SETTINGS.policy.history],
      };
      return json(response, 200, { version });
    }
    return json(response, 200, SETTINGS.policy);
  }
  if (view === "escalations") {
    const rows = outdoor ? [CONVERSATION, CHAT] : [];
    return json(response, 200, {
      escalations: rows.map((c, i) => ({
        ...c,
        escalated_at: c.started_at,
        reason: "asked for a person",
        due_at: "2026-11-20T13:00:00Z",
        overdue: i === 0,
      })),
    });
  }
  const conversation = outdoor && [CONVERSATION, CHAT].find((c) => c.id === id);
  if (id && !conversation) return json(response, 404, { detail: "Unknown conversation" });
  if (action === "takeover") {
    if (conversation.assigned_to && conversation.assigned_to !== user.username) {
      return json(response, 409, { detail: `${conversation.assigned_to} has this conversation` });
    }
    conversation.assigned_to = user.username;
    return json(response, 200, conversation);
  }
  if (action === "messages") {
    if (conversation.assigned_to !== user.username) {
      return json(response, 409, { detail: "Take over the conversation to reply" });
    }
    const { text } = JSON.parse(await read(request));
    conversation.messages.push({ role: "agent", text, at: new Date().toISOString() });
    return json(response, 200, { status: "sent" });
  }
  if (action === "release") {
    conversation.assigned_to = null;
    return json(response, 200, conversation);
  }
  if (conversation) return json(response, 200, conversation);
  const status = url.searchParams.get("status");
  const rows = outdoor && (!status || status === "escalated")
    ? [{ ...CONVERSATION, last_activity_at: "2026-11-20T09:01:00Z", last_message: CONVERSATION.messages[2] }]
    : [];
  return json(response, 200, { conversations: rows });
}

// Like Umami's script: a page view on load, and umami.track(name), each passed through the
// page's data-before-send filter first.
const UMAMI_SCRIPT = `(function () {
  var filter = window[document.currentScript.getAttribute("data-before-send")];
  window.counted = [];
  function send(payload) {
    var kept = filter("event", payload);
    if (kept) window.counted.push(kept.name || new URL(kept.url).pathname);
  }
  window.umami = { track: function (name) { send({ url: location.href, name: name }); } };
  send({ url: location.href });
})();`;

// A key starting with wk_flaky fails its first lookup, as if the api were briefly down.
const failedOnce = new Set();

createServer((request, response) => {
  const url = new URL(request.url, "http://localhost");
  const key = request.headers["x-widget-key"] ?? "";
  if (url.pathname === "/test/decisions") {
    json(response, 200, DECISIONS);
  } else if (url.pathname === "/test/reset") {
    const what = url.searchParams.get("what");
    if (what === "chat") CHAT = newChat();
    if (what === "settings") SETTINGS = { ...newSettings(), rollout: SETTINGS.rollout };
    if (what === "rollout") SETTINGS.rollout = newSettings().rollout;
    if (what === "decisions") DECISIONS = [];
    response.writeHead(204).end();
  } else if (url.pathname.startsWith("/oidc/")) {
    oidc(request, response, url);
  } else if (url.pathname.startsWith("/console/")) {
    console_(request, response, url);
  } else if (url.pathname === "/umami/script.js") {
    response.writeHead(200, { "Content-Type": "application/javascript" }).end(UMAMI_SCRIPT);
  } else if (url.pathname === "/healthz") {
    response.writeHead(200).end("ok");
  } else if (key.startsWith("wk_flaky") && !failedOnce.has(key)) {
    failedOnce.add(key);
    response.writeHead(503).end();
  } else if (url.pathname === "/chat/widget" && key !== "wk_unknown") {
    response.writeHead(200, { "Content-Type": "application/json" }).end(
      JSON.stringify({
        brand: "Eastwind Outdoor",
        disclosure: "You're chatting with Eastwind Outdoor's AI assistant.",
        allowed_origins: ["http://localhost:3100"],
      }),
    );
  } else {
    response.writeHead(401, { "Content-Type": "application/json" }).end('{"detail":"Unknown widget key"}');
  }
}).listen(3199);
