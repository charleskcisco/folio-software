// Which interface to open. The terminal (main.ts) is Folio's own terminal
// UI in a pty, and stays the default until the desktop interface
// (gui/app.ts) can do everything it can; FOLIO_UI=gui opens the new one.
// Each is loaded only when chosen, so neither carries the other's code.
import { invoke } from "@tauri-apps/api/core";

// A release build has no console, so an error that stops the interface
// would otherwise leave an empty window and nothing to go on. Show it.
function report(what: unknown) {
  const pre = document.createElement("pre");
  pre.style.cssText = "position:fixed;left:12px;right:12px;bottom:12px;max-height:40vh;overflow:auto;" +
    "margin:0;padding:10px;background:#3a1d1a;color:#f3d6d0;font:12px ui-monospace,Menlo,monospace;" +
    "white-space:pre-wrap;border-radius:8px;z-index:99";
  pre.textContent = what instanceof Error ? `${what.message}\n${what.stack ?? ""}` : String(what);
  document.body.append(pre);
}
window.addEventListener("error", (e) => report(e.error ?? e.message));
window.addEventListener("unhandledrejection", (e) => report(e.reason));

(async () => {
  // Outside Tauri there is no terminal to open: that is the development
  // view of the desktop interface (see scripts/dev-bridge.py).
  const mode = "__TAURI_INTERNALS__" in window
    ? await invoke<string>("ui_mode").catch(() => "terminal")
    : "gui";
  if (mode === "gui") {
    try {
      const { start } = await import("./gui/app");
      await start();
    } catch (e) {
      report(e);
    }
  } else {
    await import("./main");
  }
})();
