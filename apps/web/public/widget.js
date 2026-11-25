// SolveStar chat widget loader. A store adds it to its pages:
//
//   <script src="https://<solvestar web>/widget.js" data-key="<widget key>" async></script>
//
// Optional: data-color="#2f5d50" for the chat button. It adds a chat button in the corner;
// the chat itself opens in an iframe (/widget), so the store's styles and scripts and the
// widget's stay apart. The iframe loads on first open.
//
// For the store's own analytics, it fires a `solvestar:chat` event on the window, with
// detail.action "chat opened" or "message sent" (never what was said).
(function () {
  var script = document.currentScript;
  var key = script && script.getAttribute("data-key");
  if (!key || window.__solvestarWidget) {
    return;
  }
  window.__solvestarWidget = true;
  var origin = new URL(script.src).origin;
  var color = script.getAttribute("data-color") || "#171717";

  var style = document.createElement("style");
  style.textContent =
    ".solvestar-launcher{position:fixed;right:20px;bottom:20px;width:56px;height:56px;" +
    "border:0;border-radius:50%;color:#fff;cursor:pointer;z-index:2147483000;" +
    "box-shadow:0 4px 14px rgba(0,0,0,.25);display:flex;align-items:center;justify-content:center}" +
    ".solvestar-launcher:focus-visible{outline:3px solid #93c5fd;outline-offset:2px}" +
    ".solvestar-frame{position:fixed;right:20px;bottom:88px;width:380px;height:600px;" +
    "max-width:calc(100vw - 40px);max-height:calc(100vh - 108px);border:0;border-radius:12px;" +
    "box-shadow:0 8px 30px rgba(0,0,0,.25);background:#fff;z-index:2147483000;display:none}" +
    ".solvestar-frame.open{display:block}" +
    "@media (max-width:480px){.solvestar-frame{right:0;bottom:0;width:100vw;height:100dvh;" +
    "max-width:none;max-height:none;border-radius:0}" +
    // Full screen on a phone: the widget's own close button replaces the launcher.
    ".solvestar-launcher[aria-expanded=true]{display:none}}";
  document.head.appendChild(style);

  var chatIcon =
    '<svg width="26" height="26" viewBox="0 0 24 24" fill="none" stroke="currentColor" ' +
    'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
    '<path d="M7.9 20A9 9 0 1 0 4 16.1L2 22Z"/></svg>';
  var closeIcon =
    '<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" ' +
    'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
    '<path d="M18 6 6 18"/><path d="m6 6 12 12"/></svg>';

  var button = document.createElement("button");
  button.type = "button";
  button.className = "solvestar-launcher";
  button.style.backgroundColor = color;
  button.setAttribute("aria-expanded", "false");

  var frame = document.createElement("iframe");
  frame.className = "solvestar-frame";
  frame.title = "Chat with us";

  function setOpen(open) {
    if (open && !frame.src) {
      frame.src = origin + "/widget?key=" + encodeURIComponent(key);
    }
    frame.classList.toggle("open", open);
    button.setAttribute("aria-expanded", String(open));
    button.setAttribute("aria-label", open ? "Close chat" : "Open chat");
    button.innerHTML = open ? closeIcon : chatIcon;
    if (open) {
      frame.focus();
    }
  }

  function announce(action) {
    window.dispatchEvent(new CustomEvent("solvestar:chat", { detail: { action: action } }));
  }

  button.addEventListener("click", function () {
    var open = !frame.classList.contains("open");
    setOpen(open);
    if (open) {
      announce("chat opened");
    }
  });
  window.addEventListener("message", function (event) {
    if (event.origin !== origin || event.source !== frame.contentWindow || !event.data) {
      return;
    }
    if (event.data.type === "solvestar:close") {
      setOpen(false);
      button.focus();
    } else if (event.data.type === "solvestar:sent") {
      announce("message sent");
    }
  });

  setOpen(false);
  document.body.appendChild(frame);
  document.body.appendChild(button);
})();
