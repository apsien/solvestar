// Site analytics (4.9): counts visits to the demo's public pages with Umami, without cookies
// (components/analytics.tsx adds it to those pages). Umami's script and its reports go
// through this app's own /stats (app/stats), so the page names no other host.
//
// Only the home page, the tour (/try), and the storefronts (/demo/*) are counted: moving on
// within the app, to the console for example, sends nothing. On a storefront, the chat
// widget's `solvestar:chat` events (public/widget.js) are counted too, without any text.
(function () {
  var script = document.currentScript;
  var websiteId = script && script.getAttribute("data-website-id");
  if (!websiteId || window.__solvestarAnalytics) {
    return;
  }
  window.__solvestarAnalytics = true;

  var counted = /^\/(try|demo\/[^/]+)?\/?$/;
  window.solvestarAnalyticsFilter = function (type, payload) {
    return counted.test(new URL(payload.url, location.origin).pathname) ? payload : null;
  };

  window.addEventListener("solvestar:chat", function (event) {
    if (window.umami && event.detail && event.detail.action) {
      window.umami.track(event.detail.action);
    }
  });

  var umami = document.createElement("script");
  umami.defer = true;
  umami.src = "/stats/script.js";
  umami.setAttribute("data-website-id", websiteId);
  umami.setAttribute("data-host-url", "/stats");
  umami.setAttribute("data-before-send", "solvestarAnalyticsFilter");
  document.head.appendChild(umami);
})();
