// A client for `folio --serve` (folio_service.py): JSON-RPC 2.0, one
// message per line, through the Rust bridge in src-tauri/src/service.rs.
import { invoke, Channel } from "@tauri-apps/api/core";

export class ServiceError extends Error {
  constructor(public code: number, message: string, public data?: unknown) {
    super(message);
  }
}

// The service's own error codes (folio_service.py).
export const CHANGED_ON_DISK = -32001;
export const FAILED = -32002;
export const REFUSED = -32003;

type Pending = { resolve: (v: any) => void; reject: (e: Error) => void };

/** Inside Tauri, the Rust bridge; in an ordinary browser, during development
 *  only, desktop/scripts/dev-bridge.py on the loopback interface. */
export const inTauri = "__TAURI_INTERNALS__" in window;
// FOLIO_DEV_PORT, read by both, lets two dev setups run side by side.
const DEV_BRIDGE = `http://127.0.0.1:${import.meta.env.VITE_FOLIO_DEV_PORT || 1430}`;

export class Service {
  private nextId = 0;
  private pending = new Map<number, Pending>();
  private listeners = new Map<string, Set<(params: any) => void>>();
  private ready!: Promise<void>;

  /** Start the service and resolve once it says it is ready. */
  async start(onExit: (code: number) => void): Promise<void> {
    if (!inTauri) return this.startDevBridge(onExit);
    const program = await invoke<string>("folio_path");
    const logPath = await invoke<string | null>("service_log_path");
    let markReady!: () => void;
    this.ready = new Promise((r) => (markReady = r));
    const onMessage = new Channel<string>();
    onMessage.onmessage = (line) => this.receive(line, markReady);
    const exit = new Channel<number>();
    exit.onmessage = (code) => {
      for (const p of this.pending.values()) p.reject(new Error("Folio's service stopped."));
      this.pending.clear();
      onExit(code);
    };
    await invoke("service_start", { program, logPath, onMessage, onExit: exit });
    await this.ready;
  }

  private async startDevBridge(onExit: (code: number) => void): Promise<void> {
    let markReady!: () => void;
    this.ready = new Promise((r) => (markReady = r));
    const events = new EventSource(`${DEV_BRIDGE}/events`);
    events.onmessage = (e) => this.receive(e.data, markReady);
    events.onerror = () => { if (events.readyState === EventSource.CLOSED) onExit(-1); };
    this.send = (line) => fetch(`${DEV_BRIDGE}/send`, { method: "POST", body: line }).then(() => {});
    await this.ready;
  }

  private send: (line: string) => Promise<void> = (line) => invoke("service_send", { line });

  private receive(line: string, markReady: () => void) {
    let msg: any;
    try {
      msg = JSON.parse(line);
    } catch {
      console.warn("service: not JSON:", line);
      return;
    }
    if (msg.id !== undefined && msg.id !== null && this.pending.has(msg.id)) {
      const p = this.pending.get(msg.id)!;
      this.pending.delete(msg.id);
      if (msg.error) p.reject(new ServiceError(msg.error.code, msg.error.message, msg.error.data));
      else p.resolve(msg.result);
      return;
    }
    if (msg.method === "ready") {
      markReady();
      return;
    }
    if (msg.method) this.listeners.get(msg.method)?.forEach((fn) => fn(msg.params));
  }

  /** Call a method; resolves with its result or rejects with ServiceError. */
  call<T = any>(method: string, params: Record<string, unknown> = {}): Promise<T> {
    const id = ++this.nextId;
    const line = JSON.stringify({ jsonrpc: "2.0", id, method, params });
    return new Promise<T>((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      this.send(line).catch((e) => {
        this.pending.delete(id);
        reject(new Error(String(e)));
      });
    });
  }

  /** Listen for a notification, e.g. "export.progress". Returns an unsubscribe. */
  on(method: string, fn: (params: any) => void): () => void {
    if (!this.listeners.has(method)) this.listeners.set(method, new Set());
    this.listeners.get(method)!.add(fn);
    return () => this.listeners.get(method)?.delete(fn);
  }
}
