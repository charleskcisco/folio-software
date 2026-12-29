mod pty;
mod service;

use pty::PtySession;

/// Where the frozen Folio executable lives.
///
/// Folio ships as a folder (PyInstaller --onedir) that Tauri bundles as a
/// resource: Contents/Resources/folio/ on macOS, folio\ beside the app on
/// Windows. The folder rather than a single self-extracting file is what
/// makes startup instant -- see freeze.sh.
///
/// Resolved from the resource directory, never from a path baked in at
/// compile time. An earlier layout missed its lookup and fell through to
/// an absolute path into the source tree, so the .app ran perfectly on the
/// machine that built it and could not have run anywhere else. The source
/// tree fallback below now exists only in debug builds for that reason.
fn folio_binary(app: &tauri::AppHandle) -> String {
    use tauri::Manager;
    let name = if cfg!(target_os = "windows") { "folio.exe" } else { "folio" };

    if let Ok(dir) = app.path().resource_dir() {
        let bundled = dir.join("folio").join(name);
        if bundled.is_file() {
            return bundled.to_string_lossy().into_owned();
        }
    }

    #[cfg(debug_assertions)]
    {
        // `npm run tauri dev` against a source checkout that has frozen
        // but not yet had Tauri copy the folder in.
        let dev = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("folio-dist")
            .join(name);
        if dev.is_file() {
            return dev.to_string_lossy().into_owned();
        }
    }

    name.to_string()
}

#[tauri::command(async)]
fn folio_path(app: tauri::AppHandle) -> String {
    folio_binary(&app)
}

/// Which interface to open: "gui", the desktop interface over
/// `folio --serve`, or "terminal", Folio's own terminal interface in a pty.
///
/// The terminal stays the default until the desktop interface can do
/// everything it can; FOLIO_UI=gui opens the new one meanwhile.
static QUITTING: std::sync::atomic::AtomicBool = std::sync::atomic::AtomicBool::new(false);
use std::sync::atomic::Ordering;

/// Ask the desktop interface to save, then quit: it calls app_exit once
/// saved. If it never answers -- the service died, say -- quit anyway
/// after three seconds. A second request while one is pending is ignored.
fn save_then_quit(app: &tauri::AppHandle) {
    use tauri::{Emitter, Manager};
    if QUITTING.swap(true, Ordering::SeqCst) {
        return;
    }
    // Every window saves its own tabs; the app quits when the last has
    // said so (window_saved), or after the timeout below.
    let labels: Vec<String> = app.webview_windows().into_keys().collect();
    if labels.is_empty() {
        app.exit(0);
        return;
    }
    *SAVING_WINDOWS.lock().unwrap_or_else(|e| e.into_inner()) = labels;
    let _ = app.emit("folio://save-and-quit", ());
    let handle = app.clone();
    std::thread::spawn(move || {
        std::thread::sleep(std::time::Duration::from_secs(3));
        handle.exit(0);
    });
}

static SAVING_WINDOWS: std::sync::Mutex<Vec<String>> = std::sync::Mutex::new(Vec::new());

/// The desktop interface has saved; quit for real.
#[tauri::command]
fn app_exit(app: tauri::AppHandle) {
    app.exit(0);
}

/// One window has saved while quitting; quit once they all have.
#[tauri::command]
fn window_saved(app: tauri::AppHandle, window: tauri::WebviewWindow) {
    let mut waiting = SAVING_WINDOWS.lock().unwrap_or_else(|e| e.into_inner());
    waiting.retain(|l| l != window.label());
    if waiting.is_empty() {
        app.exit(0);
    }
}

// ── Windows ─────────────────────────────────────────────────────────────

static NEXT_WINDOW: std::sync::atomic::AtomicU32 = std::sync::atomic::AtomicU32::new(2);
/// A note each new window opens first, by window label, until it asks.
static INITIAL_NOTES: std::sync::Mutex<Vec<(String, String)>> = std::sync::Mutex::new(Vec::new());

/// Build a window from the "main" entry in tauri.conf.json, under `label`.
///
/// Every window gets the WKWebViewConfiguration that declines Apple
/// Intelligence Writing Tools (see setup), so on macOS this runs on the
/// main thread; on Windows, never from inside a main-thread command or
/// event (see window_new).
fn build_window(app: &tauri::AppHandle, label: &str, offset_from: Option<(f64, f64)>) -> Result<(), String> {
    let mut config = app
        .config()
        .app
        .windows
        .iter()
        .find(|w| w.label == "main")
        .cloned()
        .ok_or("no window labelled 'main' in tauri.conf.json")?;
    config.label = label.to_string();
    // The new interface puts its tabs in the title bar, beside the window
    // buttons, as Notes and Obsidian do; the classic one keeps the plain
    // title bar it draws its frame under. (Switching restarts Folio, so a
    // window never changes interface.)
    #[cfg(target_os = "macos")]
    if ui_mode() == "gui" {
        config.title_bar_style = tauri::TitleBarStyle::Overlay;
        config.hidden_title = true;
        // Centred on the 51px first row of the sidebar and toolbar.
        config.traffic_light_position = Some(tauri::utils::config::LogicalPosition { x: 18.0, y: 25.5 });
    }
    // Windows: no system title bar for the new interface either. It draws
    // its own minimize, maximize and close at the end of its first row, as
    // Firefox and Obsidian do; tao keeps the resize borders and the shadow.
    #[cfg(target_os = "windows")]
    if ui_mode() == "gui" {
        config.decorations = false;
    }
    if ui_mode() == "gui" {
        // The new interface works in a much smaller window than the classic
        // one's terminal grid needs.
        config.min_width = Some(760.0);
        config.min_height = Some(480.0);
    }
    if let Some((x, y)) = offset_from {
        // Cascade from the window it was opened from, as Mac apps do.
        config.x = Some(x + 28.0);
        config.y = Some(y + 28.0);
        config.center = false;
    } else if let Some(p) = load_place() {
        // The first window reopens where the last one was left.
        config.x = Some(p.x);
        config.y = Some(p.y);
        config.width = p.width;
        config.height = p.height;
        config.maximized = p.maximized;
        config.center = false;
        *PLACE.lock().unwrap_or_else(|e| e.into_inner()) = Some(p);
    }
    #[cfg(target_os = "macos")]
    {
        use objc2::msg_send;
        use objc2::MainThreadMarker;
        use objc2_web_kit::WKWebViewConfiguration;
        let mtm = MainThreadMarker::new().ok_or("not on the main thread")?;
        let wk_config = unsafe { WKWebViewConfiguration::new(mtm) };
        // NSWritingToolsBehaviorNone. Writing Tools arrived in macOS 15:
        // on 13 and 14 the configuration has no such setter, and sending it
        // anyway aborted Folio at launch (0.2.0-0.2.7).
        let responds: bool = unsafe {
            msg_send![&*wk_config, respondsToSelector: objc2::sel!(setWritingToolsBehavior:)]
        };
        if responds {
            let _: () = unsafe { msg_send![&*wk_config, setWritingToolsBehavior: -1isize] };
        }
        let w = tauri::WebviewWindowBuilder::from_config(app, &config)
            .map_err(|e| e.to_string())?
            .with_webview_configuration(wk_config)
            .build()
            .map_err(|e| e.to_string())?;
        decline_siri_button(&w);
        fit_to_screen(&w);
    }
    #[cfg(not(target_os = "macos"))]
    {
        let w = tauri::WebviewWindowBuilder::from_config(app, &config)
            .map_err(|e| e.to_string())?
            .build()
            .map_err(|e| e.to_string())?;
        fit_to_screen(&w);
    }
    Ok(())
}

/// Put the formatted text just copied on the clipboard as Folio wrote it.
/// WebKit rewrites HTML a page copies: black text at a fixed size, whatever
/// it is pasted into, and non-breaking spaces beside every bold word. What
/// else is on the clipboard stays, WebKit's own record included, which is
/// how a paste back into Folio finds the Markdown. Does nothing if anything
/// else has been copied since. (Chromium, on Windows, copies it as written.)
#[tauri::command]
fn copied_html(html: String, text: String) {
    #[cfg(target_os = "macos")]
    unsafe {
        use objc2::runtime::AnyObject;
        let board: *mut AnyObject = objc2::msg_send![objc2::class!(NSPasteboard), generalPasteboard];
        replace_html(board, &html, &text);
    }
    #[cfg(not(target_os = "macos"))]
    let _ = (html, text);
}

/// The work of copied_html, on any pasteboard. True if it was replaced.
#[cfg(target_os = "macos")]
unsafe fn replace_html(board: *mut objc2::runtime::AnyObject, html: &str, text: &str) -> bool {
    use objc2::rc::{autoreleasepool, Retained};
    use objc2::runtime::AnyObject;
    use objc2::{class, msg_send};
    unsafe fn string(s: &str) -> Option<Retained<AnyObject>> {
        // 4: NSUTF8StringEncoding.
        let made = msg_send![class!(NSString), alloc];
        let made: *mut AnyObject = made;
        let made: *mut AnyObject =
            msg_send![made, initWithBytes: s.as_ptr().cast::<std::ffi::c_void>(), length: s.len(), encoding: 4usize];
        Retained::from_raw(made)
    }
    autoreleasepool(|_| {
        let (Some(html), Some(text)) = (string(html), string(text)) else { return false };
        let (Some(html_type), Some(text_type)) = (string("public.html"), string("public.utf8-plain-text")) else {
            return false;
        };
        let now: *mut AnyObject = msg_send![board, stringForType: &*text_type];
        if now.is_null() {
            return false;
        }
        let ours: bool = msg_send![now, isEqualToString: &*text];
        let types: *mut AnyObject = msg_send![board, types];
        if !ours || types.is_null() {
            return false;
        }
        let count: usize = msg_send![types, count];
        let mut kept: Vec<(Retained<AnyObject>, Retained<AnyObject>)> = Vec::new();
        for i in 0..count {
            let kind: *mut AnyObject = msg_send![types, objectAtIndex: i];
            // The older names ("NSStringPboardType") are the same data again.
            let dot = string(".");
            let Some(dot) = dot else { return false };
            let modern: bool = msg_send![kind, containsString: &*dot];
            let is_html: bool = msg_send![kind, isEqualToString: &*html_type];
            if !modern || is_html {
                continue;
            }
            let data: *mut AnyObject = msg_send![board, dataForType: kind];
            if let (Some(kind), Some(data)) = (Retained::retain(kind), Retained::retain(data)) {
                kept.push((kind, data));
            }
        }
        let _: isize = msg_send![board, clearContents];
        // HTML first: programs take the first kind they understand.
        let done: bool = msg_send![board, setString: &*html, forType: &*html_type];
        for (kind, data) in &kept {
            let _: bool = msg_send![board, setData: &**data, forType: &**kind];
        }
        done
    })
}

/// Paste without formatting: the web view's own command, sent to whichever
/// field has the keyboard, as the Edit menu's Paste is. (WebView2 does this
/// for Ctrl+Shift+V by itself.)
#[cfg(target_os = "macos")]
fn paste_plain() {
    use objc2::runtime::AnyObject;
    use objc2::{class, msg_send, sel};
    let nil: *mut AnyObject = std::ptr::null_mut();
    // Menu events arrive on the main thread, where AppKit wants this.
    unsafe {
        let app: *mut AnyObject = msg_send![class!(NSApplication), sharedApplication];
        let _: bool = msg_send![&*app, sendAction: sel!(pasteAsPlainText:), to: nil, from: nil];
    }
}

/// Keep macOS 27's Siri button off selected text.
///
/// writingToolsBehavior = none (above) used to hide it, but on macOS 27
/// the web view still offers the button (WebKit bug 327446, fixed in
/// WebKit by Apple but not yet in every macOS). AppKit asks the view
/// whether to show it through allowsWritingToolsAffordance; wry's web
/// view class is made to answer no. Only that class changes -- other web
/// views in the process keep Apple's answer -- and on a macOS that never
/// asks, the method is simply never called.
#[cfg(target_os = "macos")]
fn decline_siri_button(w: &tauri::WebviewWindow) {
    use objc2::runtime::{AnyClass, AnyObject, Bool, Imp, Sel};
    use objc2::{msg_send, sel};
    unsafe extern "C-unwind" fn no(_this: *mut AnyObject, _cmd: Sel) -> Bool {
        Bool::NO
    }
    let _ = w.with_webview(|wv| unsafe {
        let view = wv.inner() as *mut AnyObject;
        if view.is_null() {
            return;
        }
        // -class, not object_getClass: the latter can be KVO's private subclass.
        let cls: *const AnyClass = msg_send![&*view, class];
        if cls.is_null() {
            return;
        }
        let imp: Imp = std::mem::transmute(
            no as unsafe extern "C-unwind" fn(*mut AnyObject, Sel) -> Bool,
        );
        objc2::ffi::class_replaceMethod(
            cls as *mut AnyClass,
            sel!(allowsWritingToolsAffordance),
            imp,
            b"B@:\0".as_ptr() as *const _,
        );
    });
}

/// Shrink and move a new window so all of it is on its screen's usable
/// area, inside the taskbar or the Dock.
///
/// The size in tauri.conf.json is in logical pixels, and a laptop screen
/// at Windows' usual scaling is smaller than it sounds: 1920x1200 at 150%
/// is 1280x800, less the taskbar, so a 760-high window plus its frame ran
/// off the bottom.
fn fit_to_screen(w: &tauri::WebviewWindow) {
    if w.is_maximized().unwrap_or(false) {
        return;
    }
    let monitor = match w.current_monitor() {
        Ok(Some(m)) => m,
        _ => match w.primary_monitor() {
            Ok(Some(m)) => m,
            _ => return,
        },
    };
    let area = monitor.work_area();
    let (Ok(outer), Ok(inner), Ok(pos)) = (w.outer_size(), w.inner_size(), w.outer_position()) else {
        return;
    };
    let (frame_w, frame_h) = (
        outer.width.saturating_sub(inner.width),
        outer.height.saturating_sub(inner.height),
    );
    let (area_w, area_h) = (area.size.width, area.size.height);
    let (out_w, out_h) = (outer.width.min(area_w), outer.height.min(area_h));
    let shrunk = out_w < outer.width || out_h < outer.height;
    if shrunk {
        let (in_w, in_h) = (out_w.saturating_sub(frame_w), out_h.saturating_sub(frame_h));
        // A minimum bigger than the screen would stop the shrink.
        let _ = w.set_min_size(Some(tauri::PhysicalSize::new(
            in_w.min((760.0 * monitor.scale_factor()) as u32),
            in_h.min((480.0 * monitor.scale_factor()) as u32),
        )));
        let _ = w.set_size(tauri::PhysicalSize::new(in_w, in_h));
    }
    // Centre a shrunk window; otherwise just pull it back on screen.
    let (min_x, min_y) = (area.position.x, area.position.y);
    let (max_x, max_y) = (
        min_x + (area_w - out_w) as i32,
        min_y + (area_h - out_h) as i32,
    );
    let (x, y) = if shrunk {
        (min_x + (area_w - out_w) as i32 / 2, min_y + (area_h - out_h) as i32 / 2)
    } else {
        (pos.x.clamp(min_x, max_x), pos.y.clamp(min_y, max_y))
    };
    if shrunk || (x, y) != (pos.x, pos.y) {
        let _ = w.set_position(tauri::PhysicalPosition::new(x, y));
    }
}

// ── Window memory ───────────────────────────────────────────────────────
// Where and how big the window was, so Folio reopens there, as Windows and
// Mac apps do: logical position and size, and whether it was maximized.
// The last window moved or resized wins. fit_to_screen still runs after,
// so a place on a monitor that's since been unplugged comes back on screen.

#[derive(serde::Serialize, serde::Deserialize, Clone, Copy)]
struct WindowPlace {
    x: f64,
    y: f64,
    width: f64,
    height: f64,
    maximized: bool,
}

static PLACE: std::sync::Mutex<Option<WindowPlace>> = std::sync::Mutex::new(None);

fn place_file() -> Option<std::path::PathBuf> {
    folio_config_dir().map(|d| d.join("window.json"))
}

fn load_place() -> Option<WindowPlace> {
    let p: WindowPlace = serde_json::from_str(&std::fs::read_to_string(place_file()?).ok()?).ok()?;
    let sane = |v: f64| v.is_finite() && v.abs() < 100_000.0;
    (sane(p.x) && sane(p.y) && sane(p.width) && sane(p.height) && p.width >= 200.0 && p.height >= 150.0)
        .then_some(p)
}

/// Note a window's place after it moves or resizes. A maximized window
/// keeps the size it had before, to restore to; a minimized or full-screen
/// one isn't noted at all (Windows parks a minimized window at -32000).
fn note_place(w: &tauri::Window) {
    if w.is_minimized().unwrap_or(true) || w.is_fullscreen().unwrap_or(false) {
        return;
    }
    let maximized = w.is_maximized().unwrap_or(false);
    let mut place = PLACE.lock().unwrap_or_else(|e| e.into_inner());
    if maximized {
        if let Some(p) = place.as_mut() {
            p.maximized = true;
            drop(place);
            save_place_soon();
        }
        return;
    }
    let (Ok(pos), Ok(size), Ok(scale)) = (w.outer_position(), w.inner_size(), w.scale_factor()) else {
        return;
    };
    *place = Some(WindowPlace {
        x: pos.x as f64 / scale,
        y: pos.y as f64 / scale,
        width: size.width as f64 / scale,
        height: size.height as f64 / scale,
        maximized: false,
    });
    drop(place);
    save_place_soon();
}

/// Save half a second after the window stops moving, so a crash or a
/// force-quit doesn't lose it; one write per pause, not one per event.
fn save_place_soon() {
    static PENDING: std::sync::atomic::AtomicBool = std::sync::atomic::AtomicBool::new(false);
    if PENDING.swap(true, Ordering::SeqCst) {
        return;
    }
    std::thread::spawn(|| {
        std::thread::sleep(std::time::Duration::from_millis(500));
        PENDING.store(false, Ordering::SeqCst);
        save_place();
    });
}

fn save_place() {
    let Some(p) = *PLACE.lock().unwrap_or_else(|e| e.into_inner()) else {
        return;
    };
    if let (Some(file), Ok(json)) = (place_file(), serde_json::to_string(&p)) {
        if let Some(dir) = file.parent() {
            let _ = std::fs::create_dir_all(dir);
        }
        let _ = std::fs::write(file, json);
    }
}

/// Windows 11's snap layouts menu, for the maximize button Folio draws
/// itself. Windows opens that menu when the pointer rests on a window's
/// own maximize button, but it can't see one drawn in the page. So after
/// a rest on Folio's, the page asks here, and Folio presses Win+Z, which
/// opens the same menu in the same place (tauri-plugin-decorum's trick).
#[tauri::command(async)]
fn snap_layouts() {
    #[cfg(windows)]
    {
        use windows_sys::Win32::UI::Input::KeyboardAndMouse::{
            SendInput, INPUT, INPUT_0, INPUT_KEYBOARD, KEYBDINPUT, KEYEVENTF_KEYUP, VK_LWIN, VK_Z,
        };
        let key = |vk: u16, up: bool| INPUT {
            r#type: INPUT_KEYBOARD,
            Anonymous: INPUT_0 {
                ki: KEYBDINPUT {
                    wVk: vk,
                    wScan: 0,
                    dwFlags: if up { KEYEVENTF_KEYUP } else { 0 },
                    time: 0,
                    dwExtraInfo: 0,
                },
            },
        };
        // All four in one call, so the Windows key can't be left held down.
        let keys = [key(VK_LWIN, false), key(VK_Z, false), key(VK_Z, true), key(VK_LWIN, true)];
        unsafe {
            SendInput(keys.len() as u32, keys.as_ptr(), std::mem::size_of::<INPUT>() as i32);
        }
    }
}

/// Open another window, optionally showing `note` first.
///
/// Async, so it runs off the main thread. Where the window is built
/// differs by platform:
/// - macOS: on the main thread, which WKWebViewConfiguration requires.
/// - Windows: right here, on this worker thread. WebView2 deadlocks when a
///   webview is built on the main thread from inside a command or an event
///   (tauri's WebviewWindowBuilder::build notes this): the window appears
///   but its page never loads, and it can't even be closed.
#[tauri::command(async)]
fn window_new(app: tauri::AppHandle, window: tauri::WebviewWindow, note: Option<String>) -> Result<(), String> {
    let label = format!("w{}", NEXT_WINDOW.fetch_add(1, Ordering::SeqCst));
    if let Some(n) = note {
        INITIAL_NOTES.lock().unwrap_or_else(|e| e.into_inner()).push((label.clone(), n));
    }
    let from = window.outer_position().ok().zip(window.scale_factor().ok())
        .map(|(p, s)| (p.x as f64 / s, p.y as f64 / s));
    #[cfg(target_os = "macos")]
    {
        let handle = app.clone();
        app.run_on_main_thread(move || {
            if let Err(e) = build_window(&handle, &label, from) {
                eprintln!("[folio] could not open a window: {e}");
            }
        })
        .map_err(|e| e.to_string())
    }
    #[cfg(not(target_os = "macos"))]
    {
        build_window(&app, &label, from)
    }
}

/// The note this window was opened to show, if any (asked once).
#[tauri::command]
fn window_initial_note(window: tauri::WebviewWindow) -> Option<String> {
    let mut notes = INITIAL_NOTES.lock().unwrap_or_else(|e| e.into_inner());
    let i = notes.iter().position(|(l, _)| l == window.label())?;
    Some(notes.remove(i).1)
}

// ── The Mac menu bar (desktop interface) ────────────────────────────────

/// The menu items whose shortcut or availability the interface changes:
/// the rebindable commands, and Insert Citation (off until turned on).
#[cfg(target_os = "macos")]
static MENU_ITEMS: std::sync::Mutex<Vec<(String, tauri::menu::MenuItem<tauri::Wry>)>> =
    std::sync::Mutex::new(Vec::new());

#[derive(serde::Deserialize)]
struct MenuState {
    id: String,
    accelerator: Option<String>,
    enabled: bool,
}

/// Set menu items' shortcuts (as the Hotkeys settings have them) and
/// whether they are available.
#[tauri::command]
fn menu_sync(items: Vec<MenuState>) {
    #[cfg(target_os = "macos")]
    {
        let menu = MENU_ITEMS.lock().unwrap_or_else(|e| e.into_inner());
        for it in items {
            if let Some((_, item)) = menu.iter().find(|(id, _)| *id == it.id) {
                let _ = item.set_accelerator(it.accelerator.as_deref());
                let _ = item.set_enabled(it.enabled);
            }
        }
    }
    #[cfg(not(target_os = "macos"))]
    let _ = items;
}

#[cfg(target_os = "macos")]
fn gui_menu(h: &tauri::AppHandle) -> tauri::Result<tauri::menu::Menu<tauri::Wry>> {
    use tauri::menu::{Menu, MenuItem, PredefinedMenuItem as P, Submenu};
    let mut kept = MENU_ITEMS.lock().unwrap_or_else(|e| e.into_inner());
    kept.clear();
    // Every item's id is "m:<command>"; the front window's interface runs it.
    let mut item = |id: &str, text: &str, accel: Option<&str>| -> tauri::Result<MenuItem<tauri::Wry>> {
        let it = MenuItem::with_id(h, format!("m:{id}"), text, true, accel)?;
        kept.push((id.to_string(), it.clone()));
        Ok(it)
    };
    let sep = || P::separator(h);

    let app = Submenu::with_items(h, "Folio", true, &[
        &P::about(h, Some("About Folio"), None)?,
        &sep()?,
        &item("settings", "Settings…", Some("CmdOrCtrl+,"))?,
        &sep()?,
        &P::services(h, None)?,
        &sep()?,
        &P::hide(h, None)?,
        &P::hide_others(h, None)?,
        &P::show_all(h, None)?,
        &sep()?,
        &MenuItem::with_id(h, "folio-quit", "Quit Folio", true, Some("CmdOrCtrl+Q"))?,
    ])?;
    let file = Submenu::with_items(h, "File", true, &[
        &item("new-note", "New Note…", Some("CmdOrCtrl+N"))?,
        &item("open-note", "Open…", Some("CmdOrCtrl+O"))?,
        &item("new-tab", "Open in New Tab…", Some("CmdOrCtrl+T"))?,
        &item("new-window", "New Window", Some("CmdOrCtrl+Shift+N"))?,
        &sep()?,
        &item("close-tab", "Close Tab", Some("CmdOrCtrl+W"))?,
        &item("close-window", "Close Window", Some("CmdOrCtrl+Shift+W"))?,
        &sep()?,
        &item("save", "Save", Some("CmdOrCtrl+S"))?,
        &sep()?,
        &item("export-pdf", "Export as PDF", None)?,
        &item("export-docx", "Export as Word Document", None)?,
        &sep()?,
        &item("history", "Version History…", None)?,
        &sep()?,
        &item("rename", "Rename…", None)?,
        &item("duplicate", "Duplicate", None)?,
        &item("reveal", "Show in Finder", None)?,
        &item("trash", "Move to Trash", None)?,
    ])?;
    let edit = Submenu::with_items(h, "Edit", true, &[
        &item("undo", "Undo", Some("CmdOrCtrl+Z"))?,
        &item("redo", "Redo", Some("CmdOrCtrl+Shift+Z"))?,
        &sep()?,
        &P::cut(h, None)?,
        &P::copy(h, None)?,
        &P::paste(h, None)?,
        &MenuItem::with_id(h, "paste-plain", "Paste as Plain Text", true, Some("CmdOrCtrl+Shift+V"))?,
        &P::select_all(h, None)?,
        &sep()?,
        &item("find", "Find and Replace…", None)?,
        &sep()?,
        &item("bold", "Bold", Some("CmdOrCtrl+B"))?,
        &item("italic", "Italic", Some("CmdOrCtrl+I"))?,
        &item("footnote", "Insert Footnote", None)?,
        &item("comment", "Insert Comment", None)?,
        &item("table", "Insert Table", None)?,
        &item("citation", "Insert Citation…", None)?,
        &sep()?,
        &item("spell", "Check Spelling", None)?,
    ])?;
    let view = Submenu::with_items(h, "View", true, &[
        &item("sidebar", "Show or Hide Sidebar", Some("CmdOrCtrl+Ctrl+S"))?,
        &item("outline", "Outline…", None)?,
        &item("preview", "Preview Export", None)?,
        &item("palette", "Commands…", Some("CmdOrCtrl+P"))?,
        &sep()?,
        &item("split-right", "Split Right", None)?,
        &item("split-down", "Split Down", None)?,
        &item("unsplit", "One Document", None)?,
        &item("focus-other", "Focus Other Side", None)?,
        &sep()?,
        &item("fold-all", "Collapse All Headings", None)?,
        &item("unfold-all", "Expand All Headings", None)?,
        &sep()?,
        &item("zoom-reset", "Actual Size", Some("CmdOrCtrl+0"))?,
        &item("zoom-in", "Zoom In", Some("CmdOrCtrl+Equal"))?,
        &item("zoom-out", "Zoom Out", Some("CmdOrCtrl+Minus"))?,
        &sep()?,
        &P::fullscreen(h, None)?,
    ])?;
    let window = Submenu::with_items(h, "Window", true, &[
        &P::minimize(h, None)?,
        &P::maximize(h, None)?,
        &sep()?,
        &item("next-tab", "Show Next Tab", Some("CmdOrCtrl+Shift+BracketRight"))?,
        &item("prev-tab", "Show Previous Tab", Some("CmdOrCtrl+Shift+BracketLeft"))?,
        &sep()?,
        &P::bring_all_to_front(h, None)?,
    ])?;
    window.set_as_windows_menu_for_nsapp()?;
    let help = Submenu::with_items(h, "Help", true, &[
        &item("keys", "Keybindings", None)?,
        &item("markdown", "Markdown Reference", None)?,
        &sep()?,
        &item("help", "Folio on GitHub", None)?,
    ])?;
    help.set_as_help_menu_for_nsapp()?;
    Menu::with_items(h, &[&app, &file, &edit, &view, &window, &help])
}

/// Hand a menu command to the window in front.
#[cfg(target_os = "macos")]
fn send_menu_command(app: &tauri::AppHandle, command: &str) {
    use tauri::{Emitter, Manager};
    let windows = app.webview_windows();
    let target = windows
        .values()
        .find(|w| w.is_focused().unwrap_or(false))
        .or_else(|| windows.get("main"))
        .or_else(|| windows.values().next());
    match target {
        Some(w) => { let _ = app.emit_to(w.label(), "folio://menu", command); }
        // No window left: only these make sense, and they need one.
        None if command == "new-window" || command == "new-note" => {
            let handle = app.clone();
            let _ = app.run_on_main_thread(move || {
                let label = format!("w{}", NEXT_WINDOW.fetch_add(1, Ordering::SeqCst));
                let _ = build_window(&handle, &label, None);
            });
        }
        None => {}
    }
}

#[tauri::command(async)]
fn ui_mode() -> String {
    // FOLIO_UI overrides; otherwise the "interface" setting in Folio's
    // config.json, which either interface can change. Since 0.2.0 the new
    // interface is the default; only a saved "terminal" opens the classic.
    if let Ok(v) = std::env::var("FOLIO_UI") {
        return if v == "terminal" { "terminal".into() } else { "gui".into() };
    }
    let chosen = folio_config_dir()
        .and_then(|d| std::fs::read_to_string(d.join("config.json")).ok())
        .and_then(|s| serde_json::from_str::<serde_json::Value>(&s).ok())
        .and_then(|v| v.get("interface").and_then(|i| i.as_str()).map(String::from));
    if chosen.as_deref() == Some("terminal") { "terminal".into() } else { "gui".into() }
}

/// Folio's config directory: folio_core._config_root("folio").
fn folio_config_dir() -> Option<std::path::PathBuf> {
    #[cfg(windows)]
    let base = dirs_next::config_dir();
    #[cfg(not(windows))]
    let base = dirs_next::home_dir().map(|h| h.join(".config"));
    base.map(|b| b.join("folio"))
}

/// Relaunch the app -- after switching interface. The desktop interface
/// saves before asking.
#[tauri::command]
fn app_restart(app: tauri::AppHandle) {
    app.restart();
}

/// Where the service's stderr is logged: beside Folio's own folio.log, in
/// the folder its config lives in (~/.config/folio, or %APPDATA%\folio).
#[tauri::command(async)]
fn service_log_path() -> Option<String> {
    folio_config_dir().map(|d| d.join("service.log").to_string_lossy().into_owned())
}

/// Paint the window -- and with a transparent title bar, the title bar --
/// in the matte colour.
///
/// This is what makes the window read as a frame around Folio rather than
/// a container that not quite matches it. The colour comes from the
/// running app's own scheme, so the frame follows whatever the user picks
/// inside Folio instead of the wrapper keeping a second palette that can
/// drift out of step.
#[tauri::command(async)]
fn set_window_background(window: tauri::WebviewWindow, color: String) -> Result<(), String> {
    let h = color.trim_start_matches('#');
    if h.len() != 6 {
        return Err(format!("expected #rrggbb, got {color:?}"));
    }
    let byte = |i: usize| u8::from_str_radix(&h[i..i + 2], 16).map_err(|e| e.to_string());
    let c = tauri::utils::config::Color(byte(0)?, byte(2)?, byte(4)?, 255);
    window
        .set_background_color(Some(c))
        .map_err(|e| e.to_string())
}

/// Log panics before they reach a frame that cannot unwind.
///
/// The abort message at that boundary is always "panic in a function that
/// cannot unwind" -- the original message and location are gone by then.
/// This hook runs first and keeps them.
fn install_panic_logger() {
    let default = std::panic::take_hook();
    std::panic::set_hook(Box::new(move |info| {
        let msg = format!("[folio] panic: {info}\n");
        eprint!("{msg}");
        // Beside the config, not in temp_dir(): on macOS that is a
        // per-session /var/folders path that differs between a launch from
        // the shell and one from Finder, so a crash report would be
        // somewhere different every time.
        if let Some(log) = dirs_next::home_dir()
            .map(|h| h.join(".config").join("folio").join("desktop-panic.log"))
        {
            let _ = std::fs::create_dir_all(log.parent().unwrap());
            if let Ok(mut f) = std::fs::OpenOptions::new().create(true).append(true).open(log) {
                use std::io::Write;
                let _ = f.write_all(msg.as_bytes());
            }
        }
        default(info);
    }));
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    install_panic_logger();
    #[allow(unused_mut)]
    let mut builder = tauri::Builder::default()
        .plugin(tauri_plugin_opener::init())
        .plugin(tauri_plugin_dialog::init());

    // macOS only: replace the default menu.
    //
    // The stock menu binds Cmd+Z to its own Undo and Cmd+Z never reaches
    // the webview, so Folio's undo is unreachable from the shortcut every
    // Mac user will try first. Same for Redo. Cut/copy/paste/select-all
    // stay, because those really are the system's to handle and the
    // frontend deliberately does not intercept them.
    //
    // Not applied elsewhere: Windows and Linux have no default menu, and
    // adding one would put a menu bar on a window whose whole point is
    // that it has no chrome.
    #[cfg(target_os = "macos")]
    {
        use tauri::menu::{IsMenuItem, Menu, MenuItem, PredefinedMenuItem, Submenu};
        builder = builder.menu(|h| {
            // The standard Quit ends the app at once: tao only hears
            // applicationWillTerminate, too late to save. The desktop
            // interface gets its own Quit, which saves first; the
            // terminal keeps the standard one.
            let standard_quit = PredefinedMenuItem::quit(h, None)?;
            let saving_quit = MenuItem::with_id(h, "folio-quit", "Quit Folio", true, Some("CmdOrCtrl+Q"))?;
            if ui_mode() == "gui" {
                let _ = &saving_quit;
                return gui_menu(h);
            }
            let quit: &dyn IsMenuItem<_> = &standard_quit;
            let app = Submenu::with_items(
                h,
                "Folio",
                true,
                &[
                    &PredefinedMenuItem::about(h, None, None)?,
                    &PredefinedMenuItem::separator(h)?,
                    &PredefinedMenuItem::hide(h, None)?,
                    &PredefinedMenuItem::hide_others(h, None)?,
                    &PredefinedMenuItem::separator(h)?,
                    quit,
                ],
            )?;
            let edit = Submenu::with_items(
                h,
                "Edit",
                true,
                &[
                    &PredefinedMenuItem::cut(h, None)?,
                    &PredefinedMenuItem::copy(h, None)?,
                    &PredefinedMenuItem::paste(h, None)?,
                    &PredefinedMenuItem::select_all(h, None)?,
                ],
            )?;
            Menu::with_items(h, &[&app, &edit])
        });
        builder = builder.on_menu_event(|app, event| {
            let id = event.id().as_ref();
            if id == "folio-quit" {
                save_then_quit(app);
            } else if id == "paste-plain" {
                paste_plain();
            } else if let Some(command) = id.strip_prefix("m:") {
                send_menu_command(app, command);
            }
        });
    }

    builder
        .setup(|app| {
            // The window is built here rather than taken straight from
            // tauri.conf.json (which sets create: false) so that a
            // WKWebViewConfiguration can be attached to it.
            //
            // That configuration is the only way to decline Apple
            // Intelligence Writing Tools. writingToolsBehavior lives on
            // WKWebViewConfiguration, not on WKWebView, and it is read
            // when the web view is constructed -- so it cannot be set
            // afterwards. Every earlier attempt failed for that reason:
            // the web view genuinely does not respond to the selector,
            // because by then the decision has already been made.
            // setup() runs on the main thread, which build_window needs.
            build_window(app.handle(), "main", None)?;

            Ok(())
        })
        .manage(PtySession::default())
        .manage(service::ServiceSession::default())
        .on_window_event(|window, event| {
            // A closed window's service has nothing left to serve.
            match event {
                tauri::WindowEvent::Moved(_) | tauri::WindowEvent::Resized(_) => note_place(window),
                tauri::WindowEvent::Destroyed => {
                    use tauri::Manager;
                    save_place();
                    window.state::<service::ServiceSession>().stop_window(window.label());
                }
                _ => {}
            }
        })
        .invoke_handler(tauri::generate_handler![
            folio_path,
            set_window_background,
            pty::pty_start,
            pty::pty_write,
            pty::pty_resize,
            ui_mode,
            service_log_path,
            app_exit,
            app_restart,
            window_saved,
            window_new,
            window_initial_note,
            menu_sync,
            copied_html,
            snap_layouts,
            service::service_start,
            service::service_send,
        ])
        .build(tauri::generate_context!())
        .expect("error while building tauri application")
        .run(|app, event| {
            if let tauri::RunEvent::Exit = event {
                save_place();
            }
            // The desktop interface keeps the note's text in the window, so
            // any other way of exiting (the last window closing, say) also
            // asks it to save first; app_exit's own request, which carries
            // a code, goes through. ⌘Q comes via the menu's Quit Folio.
            // The terminal interface's text lives in folio.py, which saves
            // for itself.
            if let tauri::RunEvent::ExitRequested { code: None, api, .. } = event {
                use tauri::Manager;
                // The last window has closed, having saved as it closed:
                // nothing is left to ask, so quit now.
                if app.webview_windows().is_empty() {
                    return;
                }
                if ui_mode() == "gui" && !QUITTING.load(Ordering::SeqCst) {
                    api.prevent_exit();
                    save_then_quit(app);
                }
            }
        });
}

#[cfg(all(test, target_os = "macos"))]
mod tests {
    use objc2::rc::Retained;
    use objc2::runtime::AnyObject;
    use objc2::{class, msg_send};

    unsafe fn ns(s: &str) -> Retained<AnyObject> {
        let c = std::ffi::CString::new(s).unwrap();
        let o: *mut AnyObject = msg_send![class!(NSString), stringWithUTF8String: c.as_ptr()];
        Retained::retain(o).unwrap()
    }
    unsafe fn read(board: *mut AnyObject, kind: &str) -> Option<String> {
        let s: *mut AnyObject = msg_send![board, stringForType: &*ns(kind)];
        if s.is_null() {
            return None;
        }
        let c: *const std::ffi::c_char = msg_send![s, UTF8String];
        Some(std::ffi::CStr::from_ptr(c).to_string_lossy().into_owned())
    }

    /// On a pasteboard of its own, never the one the user copies with.
    #[test]
    fn copied_html_replaces_only_the_html() {
        const TEXT: &str = "public.utf8-plain-text";
        const OWN: &str = "com.apple.WebKit.custom-pasteboard-data";
        unsafe {
            let board: *mut AnyObject = msg_send![class!(NSPasteboard), pasteboardWithUniqueName];
            let _: isize = msg_send![board, clearContents];
            for (kind, value) in [(TEXT, "so.¹ – é"), ("public.html", "<b style=\"color:black\">x</b>"), (OWN, "own")] {
                let _: bool = msg_send![board, setString: &*ns(value), forType: &*ns(kind)];
            }
            // Something else copied since: left alone.
            assert!(!super::replace_html(board, "<b>x</b>", "other"));
            assert_eq!(read(board, "public.html").unwrap(), "<b style=\"color:black\">x</b>");
            assert!(super::replace_html(board, "<b>x</b> &#8211;", "so.¹ – é"));
            assert_eq!(read(board, "public.html").unwrap(), "<b>x</b> &#8211;");
            assert_eq!(read(board, TEXT).unwrap(), "so.¹ – é");
            assert_eq!(read(board, OWN).unwrap(), "own");
            let _: () = msg_send![board, releaseGlobally];
        }
    }
}
