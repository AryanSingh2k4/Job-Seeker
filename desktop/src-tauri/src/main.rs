#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use jobseeker_core::{self as core, Form};
use std::{
    path::PathBuf,
    sync::{
        atomic::{AtomicBool, Ordering},
        mpsc, Arc,
    },
    time::Duration,
};
use tauri::{Emitter, Manager, State};

enum Task {
    Discover,
    Reconfigure,
}
struct Desktop {
    db: PathBuf,
    tx: mpsc::Sender<Task>,
    busy: Arc<AtomicBool>,
}

impl Desktop {
    fn start(app: tauri::AppHandle, db: PathBuf) -> Self {
        let (tx, rx) = mpsc::channel();
        let busy = Arc::new(AtomicBool::new(false));
        let state = Self {
            db: db.clone(),
            tx,
            busy: busy.clone(),
        };
        let monitor_path = db.clone();
        let updates = app.clone();
        let scheduler = state.tx.clone();
        let mut paused = core::worker_crawls();
        std::thread::spawn(move || {
            let mut worker = String::new();
            if let Ok(mut changed) = core::activity_monitor(&monitor_path) {
                loop {
                    std::thread::sleep(Duration::from_secs(3));
                    if paused != core::worker_crawls() {
                        paused = core::worker_crawls();
                        let _ = scheduler.send(Task::Reconfigure);
                    }
                    let next = core::worker_status();
                    if next != worker {
                        worker = next;
                        let _ = updates.emit("worker-status", (&worker, core::worker_enabled()));
                    }
                    if changed().unwrap_or(false) {
                        let _ = updates.emit("activity-changed", ());
                    }
                }
            }
        });

        std::thread::spawn(move || {
            let mut initial = true;
            loop {
                let (automatic, mins) = core::schedule(&db).unwrap_or_else(|err| {
                    let _ = app.emit("discovery-finished", format!("Schedule unavailable: {err}"));
                    (false, 5)
                });
                let wait = if automatic && initial {
                    Duration::ZERO
                } else {
                    Duration::from_secs(mins * 60)
                };
                initial = false;
                match rx.recv_timeout(wait) {
                    Ok(Task::Reconfigure) => {
                        initial = true;
                        continue;
                    }
                    Ok(Task::Discover) => {}
                    Err(mpsc::RecvTimeoutError::Disconnected) => break,
                    Err(mpsc::RecvTimeoutError::Timeout) => {
                        if !automatic || busy.swap(true, Ordering::AcqRel) {
                            continue;
                        }
                    }
                }
                let handle = &app;
                let _ = handle.emit("discovery-started", ());
                let result =
                    core::discover(&db).unwrap_or_else(|e| format!("Discovery failed: {e:#}"));
                busy.store(false, Ordering::Release);
                let _ = handle.emit("discovery-finished", result);
            }
        });
        state
    }
}

async fn blocking(
    f: impl FnOnce() -> anyhow::Result<String> + Send + 'static,
) -> Result<String, String> {
    tauri::async_runtime::spawn_blocking(f)
        .await
        .map_err(|e| e.to_string())?
        .map_err(|e| format!("{e:#}"))
}
#[tauri::command]
async fn screen(state: State<'_, Desktop>, page: String, params: Form) -> Result<String, String> {
    let path = state.db.clone();
    blocking(move || core::render(&path, &page, &params)).await
}
#[tauri::command]
async fn change(state: State<'_, Desktop>, action: String, fields: Form) -> Result<String, String> {
    if action == "discover" {
        if state.busy.swap(true, Ordering::AcqRel) {
            return Err("Discovery already running".into());
        }
        state.tx.send(Task::Discover).map_err(|e| e.to_string())?;
        return Ok("Checking company boards…".into());
    }
    let path = state.db.clone();
    let reconfigure = action == "settings";
    let result = blocking(move || core::mutate(&path, &action, &fields)).await?;
    if reconfigure {
        let _ = state.tx.send(Task::Reconfigure);
    }
    Ok(result)
}
#[tauri::command]
async fn import_resume(encoded: String) -> Result<String, String> {
    blocking(move || core::import_draft(&encoded)).await
}

// Tauri only assigns the small window icon (WM_SETICON ICON_SMALL), which leaves
// the taskbar button on Windows to fall back to a cached executable icon. Set
// both the big and small icons explicitly from the icon embedded in this build.
#[cfg(windows)]
fn apply_taskbar_icon(window: &tauri::WebviewWindow) {
    use std::ffi::c_void;

    const IMAGE_ICON: u32 = 1;
    const LR_DEFAULTCOLOR: u32 = 0;
    const IDI_APPLICATION_RESOURCE_ID: usize = 32512;
    const SM_CXICON: i32 = 11;
    const SM_CYICON: i32 = 12;
    const SM_CXSMICON: i32 = 49;
    const SM_CYSMICON: i32 = 50;
    const WM_SETICON: u32 = 0x0080;
    const ICON_SMALL: usize = 0;
    const ICON_BIG: usize = 1;
    const GCLP_HICON: i32 = -14;
    const GCLP_HICONSM: i32 = -34;

    #[link(name = "user32")]
    extern "system" {
        fn LoadImageW(
            hinst: *mut c_void,
            name: *const u16,
            kind: u32,
            cx: i32,
            cy: i32,
            flags: u32,
        ) -> *mut c_void;
        fn SendMessageW(hwnd: *mut c_void, msg: u32, wparam: usize, lparam: isize) -> isize;
        fn GetSystemMetrics(index: i32) -> i32;
        fn SetClassLongPtrW(hwnd: *mut c_void, index: i32, new_long: isize) -> isize;
    }
    #[link(name = "kernel32")]
    extern "system" {
        fn GetModuleHandleW(name: *const u16) -> *mut c_void;
    }

    let Ok(hwnd) = window.hwnd() else {
        return;
    };
    let hwnd = hwnd.0;
    if hwnd.is_null() {
        return;
    }
    let metric = |index, fallback| match unsafe { GetSystemMetrics(index) } {
        value if value > 0 => value,
        _ => fallback,
    };
    let resource = IDI_APPLICATION_RESOURCE_ID as *const u16;
    unsafe {
        let module = GetModuleHandleW(std::ptr::null());
        if module.is_null() {
            return;
        }
        let big = LoadImageW(
            module,
            resource,
            IMAGE_ICON,
            metric(SM_CXICON, 32),
            metric(SM_CYICON, 32),
            LR_DEFAULTCOLOR,
        );
        if !big.is_null() {
            SendMessageW(hwnd, WM_SETICON, ICON_BIG, big as isize);
            SetClassLongPtrW(hwnd, GCLP_HICON, big as isize);
        }
        let small = LoadImageW(
            module,
            resource,
            IMAGE_ICON,
            metric(SM_CXSMICON, 16),
            metric(SM_CYSMICON, 16),
            LR_DEFAULTCOLOR,
        );
        if !small.is_null() {
            SendMessageW(hwnd, WM_SETICON, ICON_SMALL, small as isize);
            SetClassLongPtrW(hwnd, GCLP_HICONSM, small as isize);
        }
    }
}

#[cfg(not(windows))]
fn apply_taskbar_icon(_window: &tauri::WebviewWindow) {}

fn main() {
    let app = tauri::Builder::default()
        .setup(|app| {
            let db = core::database_path()?;
            let data_dir = db
                .parent()
                .map(PathBuf::from)
                .unwrap_or_else(|| PathBuf::from("."));
            let resource_dir = app.path().resource_dir().ok();
            core::start_worker(&data_dir, resource_dir.as_deref());
            app.manage(Desktop::start(app.handle().clone(), db));
            if let Some(window) = app.get_webview_window("main") {
                apply_taskbar_icon(&window);
            }
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![screen, change, import_resume])
        .build(tauri::generate_context!())
        .expect("Could not start JobSeeker");
    app.run(|_app_handle, event| {
        if let tauri::RunEvent::Exit = event {
            core::stop_worker();
        }
    });
}
