// Browser preview for the embedded desktop UI.
// Serves desktop/ui over localhost and maps the Tauri bridge calls to the same
// Rust render/mutate functions the desktop app uses. Runs against a copy of the
// local database so preview interactions never touch real data.

use jobseeker_core::{self as core, Form};
use serde_json::{json, Value};
use std::{
    fs,
    io::{Read, Write},
    net::{TcpListener, TcpStream},
    path::{Path, PathBuf},
    sync::Arc,
    thread,
};

const SHIM: &str = r#"(function () {
  async function invoke(cmd, args) {
    const response = await fetch("/api/invoke", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ cmd: cmd, args: args || {} })
    });
    const data = await response.json();
    if (!data.ok) throw new Error(data.error || "Request failed");
    return data.value;
  }
  var stubWindow = {
    minimize: async function () {},
    toggleMaximize: async function () {},
    close: async function () {},
    startResizeDragging: async function () {},
    isMaximized: async function () { return false; },
    onResized: async function () { return function () {}; },
    setSize: async function () {},
    center: async function () {},
    unmaximize: async function () {},
    isFullscreen: async function () { return false; },
    setFullscreen: async function () {}
  };
  window.__TAURI__ = {
    core: { invoke: invoke },
    event: { listen: async function () { return function () {}; } },
    window: { getCurrentWindow: function () { return stubWindow; } }
  };
})();
"#;

struct State {
    db: PathBuf,
    ui: PathBuf,
    data: PathBuf,
}

fn main() {
    let ui = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("desktop")
        .join("ui");
    let port: u16 = std::env::var("PREVIEW_PORT")
        .ok()
        .and_then(|value| value.parse().ok())
        .unwrap_or(4173);
    let data = prepare_data();
    let db = data.join("autojob.db");
    if let Err(error) = core::render(&db, "home", &Form::new()) {
        eprintln!("Could not initialize preview database: {error:#}");
        std::process::exit(1);
    }
    let state = Arc::new(State { db, ui, data });
    let listener = TcpListener::bind(("127.0.0.1", port)).expect("bind preview port");
    println!("JobSeeker UI preview: http://127.0.0.1:{port}");
    println!("Preview data: {}", state.data.display());
    for stream in listener.incoming().flatten() {
        let state = Arc::clone(&state);
        thread::spawn(move || {
            let _ = handle(stream, &state);
        });
    }
}

fn prepare_data() -> PathBuf {
    let dir = std::env::temp_dir().join("jobseeker-ui-preview");
    fs::create_dir_all(&dir).expect("create preview data dir");
    let target = dir.join("autojob.db");
    if target.exists() {
        return dir;
    }
    let base = std::env::var_os("LOCALAPPDATA")
        .or_else(|| std::env::var_os("HOME"))
        .map(PathBuf::from);
    if let Some(base) = base {
        for folder in ["JobSeekerNative", "JobSeeker"] {
            let source = base.join(folder).join("data").join("autojob.db");
            if source.exists() {
                let _ = fs::copy(&source, &target);
                for suffix in ["-wal", "-shm"] {
                    let from = source.with_file_name(format!("autojob.db{suffix}"));
                    let to = target.with_file_name(format!("autojob.db{suffix}"));
                    if from.exists() {
                        let _ = fs::copy(&from, &to);
                    }
                }
                return dir;
            }
        }
    }
    dir
}

fn handle(mut stream: TcpStream, state: &State) -> std::io::Result<()> {
    let (method, path, body) = read_request(&mut stream)?;
    let route = path.split('?').next().unwrap_or("/");
    if method == "POST" && route == "/api/invoke" {
        let response = api(&body, state);
        return write_response(
            &mut stream,
            "200 OK",
            "application/json",
            response.as_bytes(),
        );
    }
    if method != "GET" && method != "HEAD" {
        return write_response(
            &mut stream,
            "405 Method Not Allowed",
            "text/plain",
            b"Method not allowed",
        );
    }
    if route == "/preview-bridge.js" {
        return write_response(
            &mut stream,
            "200 OK",
            "text/javascript; charset=utf-8",
            SHIM.as_bytes(),
        );
    }
    let relative = if route == "/" { "/index.html" } else { route };
    if relative.contains("..") || relative.contains('\\') {
        return write_response(&mut stream, "400 Bad Request", "text/plain", b"Bad path");
    }
    let file = state.ui.join(relative.trim_start_matches('/'));
    let bytes = match fs::read(&file) {
        Ok(bytes) => bytes,
        Err(_) => return write_response(&mut stream, "404 Not Found", "text/plain", b"Not found"),
    };
    if relative == "/index.html" {
        let html = String::from_utf8_lossy(&bytes).replacen(
            "<script defer src=\"bridge.js\"></script>",
            "<script src=\"preview-bridge.js\"></script>\n<script defer src=\"bridge.js\"></script>",
            1,
        );
        return write_response(
            &mut stream,
            "200 OK",
            "text/html; charset=utf-8",
            html.as_bytes(),
        );
    }
    let mime = match file.extension().and_then(|ext| ext.to_str()) {
        Some("css") => "text/css; charset=utf-8",
        Some("js") => "text/javascript; charset=utf-8",
        Some("svg") => "image/svg+xml",
        Some("woff2") => "font/woff2",
        Some("txt") => "text/plain; charset=utf-8",
        _ => "application/octet-stream",
    };
    write_response(&mut stream, "200 OK", mime, &bytes)
}

fn api(body: &[u8], state: &State) -> String {
    let request: Value = match serde_json::from_slice(body) {
        Ok(value) => value,
        Err(error) => return failure(format!("Invalid request: {error}")),
    };
    let cmd = request["cmd"].as_str().unwrap_or("");
    let args = &request["args"];
    let result = match cmd {
        "screen" => {
            let page = args["page"].as_str().unwrap_or("home");
            let params = form_from(&args["params"]);
            core::render(&state.db, page, &params)
        }
        "change" => {
            let action = args["action"].as_str().unwrap_or("");
            if action == "discover" {
                return failure("Discovery is only available in the desktop app.".into());
            }
            let fields = form_from(&args["fields"]);
            core::mutate(&state.db, action, &fields)
        }
        "import_resume" => core::import_draft(args["encoded"].as_str().unwrap_or("")),
        _ => return failure(format!("Unknown command: {cmd}")),
    };
    match result {
        Ok(value) => json!({ "ok": true, "value": value }).to_string(),
        Err(error) => failure(format!("{error:#}")),
    }
}

fn failure(error: String) -> String {
    json!({ "ok": false, "error": error }).to_string()
}

fn form_from(value: &Value) -> Form {
    value
        .as_object()
        .map(|map| {
            map.iter()
                .filter_map(|(key, value)| {
                    value.as_str().map(|text| (key.clone(), text.to_owned()))
                })
                .collect()
        })
        .unwrap_or_default()
}

fn read_request(stream: &mut TcpStream) -> std::io::Result<(String, String, Vec<u8>)> {
    let mut buffer = Vec::new();
    let mut chunk = [0u8; 8192];
    let head_end = loop {
        let read = stream.read(&mut chunk)?;
        if read == 0 {
            return Err(std::io::Error::new(
                std::io::ErrorKind::UnexpectedEof,
                "closed",
            ));
        }
        buffer.extend_from_slice(&chunk[..read]);
        if let Some(index) = find(&buffer, b"\r\n\r\n") {
            break index + 4;
        }
        if buffer.len() > 1024 * 1024 {
            return Err(std::io::Error::new(
                std::io::ErrorKind::InvalidData,
                "headers too large",
            ));
        }
    };
    let head = String::from_utf8_lossy(&buffer[..head_end]).to_string();
    let mut lines = head.lines();
    let mut first = lines.next().unwrap_or("").split_whitespace();
    let method = first.next().unwrap_or("").to_string();
    let path = first.next().unwrap_or("/").to_string();
    let length = lines
        .filter_map(|line| line.split_once(':'))
        .find(|(name, _)| name.eq_ignore_ascii_case("content-length"))
        .and_then(|(_, value)| value.trim().parse::<usize>().ok())
        .unwrap_or(0);
    let mut body = buffer[head_end..].to_vec();
    while body.len() < length {
        let read = stream.read(&mut chunk)?;
        if read == 0 {
            break;
        }
        body.extend_from_slice(&chunk[..read]);
    }
    body.truncate(length);
    Ok((method, path, body))
}

fn find(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    haystack
        .windows(needle.len())
        .position(|window| window == needle)
}

fn write_response(
    stream: &mut TcpStream,
    status: &str,
    content_type: &str,
    body: &[u8],
) -> std::io::Result<()> {
    let head = format!(
        "HTTP/1.1 {status}\r\nContent-Type: {content_type}\r\nContent-Length: {}\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n",
        body.len()
    );
    stream.write_all(head.as_bytes())?;
    stream.write_all(body)?;
    stream.flush()
}
