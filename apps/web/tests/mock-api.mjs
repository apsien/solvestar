// Stand-in api for the mocked tests: answers GET /chat/widget for the widget page's
// server-side check (proxy.ts). The browser's api calls are intercepted in each test.
import { createServer } from "node:http";

// A key starting with wk_flaky fails its first lookup, as if the api were briefly down.
const failedOnce = new Set();

createServer((request, response) => {
  const url = new URL(request.url, "http://localhost");
  const key = request.headers["x-widget-key"] ?? "";
  if (url.pathname === "/healthz") {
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
