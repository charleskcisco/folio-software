//! The bridge between the desktop interface and `folio --serve`.
//!
//! The terminal interface needs a pty (see pty.rs). The desktop interface
//! does not: it talks to Folio's core as a service, JSON-RPC one message
//! per line over plain pipes (see folio_service.py). This starts that
//! service, hands each line it writes to the frontend, and writes the
//! frontend's requests to it. The bridge does not parse the protocol; the
//! frontend does.

use std::collections::HashMap;
use std::io::{BufRead, BufReader, Write};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

use tauri::ipc::Channel;

/// One window's service.
#[derive(Default)]
pub struct Instance {
    stdin: Mutex<Option<ChildStdin>>,
    child: Arc<Mutex<Option<Child>>>,
    /// Bumped on every start, as in pty.rs: an exit is reported only by
    /// the reader of the current service, so a deliberate restart does not
    /// look like Folio falling over.
    generation: Arc<AtomicU64>,
}

/// Each window runs its own service, keyed by the window's label. Two
/// windows may open the same note; the service's save refuses to write
/// over a file changed since it was read, so neither can silently undo
/// the other's typing.
#[derive(Default)]
pub struct ServiceSession {
    windows: Mutex<HashMap<String, Arc<Instance>>>,
}

impl ServiceSession {
    fn instance(&self, label: &str) -> Arc<Instance> {
        let mut map = self.windows.lock().unwrap_or_else(|e| e.into_inner());
        map.entry(label.to_string()).or_default().clone()
    }

    /// Stop a closed window's service.
    pub fn stop_window(&self, label: &str) {
        let gone = self.windows.lock().unwrap_or_else(|e| e.into_inner()).remove(label);
        if let Some(instance) = gone {
            stop_existing(&instance);
        }
    }
}

/// End the running service, if any. Closing its stdin is the polite way
/// to stop it -- it finishes the requests in hand and exits -- and the
/// kill makes sure. One service per window: a reload starts it afresh.
fn stop_existing(state: &Instance) {
    state.generation.fetch_add(1, Ordering::SeqCst);
    if let Ok(mut s) = state.stdin.lock() {
        s.take();
    }
    if let Ok(mut c) = state.child.lock() {
        if let Some(mut child) = c.take() {
            let _ = child.kill();
            let _ = child.wait();
        }
    }
}

/// Start `program --serve`; each line it writes arrives on `on_message`,
/// and its exit code on `on_exit`. Its stderr -- library warnings, the
/// service's own error log -- goes to `log_path`.
// `command(async)` for the reason given on pty_start: off the main thread,
// where a panic would abort the app.
#[tauri::command(async)]
pub fn service_start(
    window: tauri::WebviewWindow,
    session: tauri::State<'_, ServiceSession>,
    program: String,
    log_path: Option<String>,
    on_message: Channel<String>,
    on_exit: Channel<i32>,
) -> Result<(), String> {
    let state = session.instance(window.label());
    stop_existing(&state);

    let stderr = match log_path.as_deref().map(|p| {
        if let Some(parent) = std::path::Path::new(p).parent() {
            let _ = std::fs::create_dir_all(parent);
        }
        std::fs::OpenOptions::new().create(true).append(true).open(p)
    }) {
        Some(Ok(file)) => Stdio::from(file),
        _ => Stdio::null(),
    };

    let mut cmd = Command::new(&program);
    cmd.arg("--serve")
        .env("FOLIO_HOST", "desktop")
        .env("PYTHONIOENCODING", "utf-8")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(stderr);
    // Without this Windows opens a console window for the service.
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
    }
    let mut child = cmd
        .spawn()
        .map_err(|e| format!("could not start {program}: {e}"))?;
    let stdout = child.stdout.take().ok_or("no stdout")?;
    let stdin = child.stdin.take().ok_or("no stdin")?;

    *state.stdin.lock().map_err(|e| e.to_string())? = Some(stdin);
    *state.child.lock().map_err(|e| e.to_string())? = Some(child);

    let generation = state.generation.load(Ordering::SeqCst);
    let current = state.generation.clone();
    let child_handle = state.child.clone();
    std::thread::spawn(move || {
        for line in BufReader::new(stdout).lines() {
            match line {
                Ok(line) => {
                    if on_message.send(line).is_err() {
                        break;
                    }
                }
                Err(_) => break,
            }
        }
        // stdout closed: the service has exited, or is about to.
        if current.load(Ordering::SeqCst) != generation {
            return;
        }
        let code = child_handle
            .lock()
            .ok()
            .and_then(|mut c| c.as_mut().and_then(|child| child.wait().ok()))
            .and_then(|status| status.code())
            .unwrap_or(-1);
        let _ = on_exit.send(code);
    });
    Ok(())
}

/// Send one message (a JSON-RPC request) to the service.
#[tauri::command(async)]
pub fn service_send(
    window: tauri::WebviewWindow,
    session: tauri::State<'_, ServiceSession>,
    line: String,
) -> Result<(), String> {
    let state = session.instance(window.label());
    let mut guard = state.stdin.lock().map_err(|e| e.to_string())?;
    let stdin = guard.as_mut().ok_or("the service is not running")?;
    stdin
        .write_all(line.as_bytes())
        .and_then(|_| stdin.write_all(b"\n"))
        .and_then(|_| stdin.flush())
        .map_err(|e| e.to_string())
}
