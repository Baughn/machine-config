//! bugcatcher: takes private bug reports (zips) from our mods and keeps them, within limits.
//! It never opens one, and nothing can be read back over HTTP. See docs/bugcatcher.md.

mod http;
mod store;

use http::{now, Service};
use std::fs;
use std::io;
use std::os::fd::FromRawFd;
use std::os::unix::net::UnixListener;
use std::path::Path;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;
use store::{Limits, Store};

/// Connections at once, admitted or not; Caddy gets a closed connection past this.
const MAX_CONNECTIONS: usize = 64;
const BODY_TIME: Duration = Duration::from_secs(300);
/// Reports named in one notice; the rest are counted.
const NAMED: usize = 10;

const USAGE: &str = "usage: bugcatcher serve DIR PROJECT...   (on the socket systemd passes)
       bugcatcher announce DIR           (print a notice of what is new, if anything)
       bugcatcher announced DIR          (the last notice was sent)";

fn main() -> io::Result<()> {
    let args: Vec<String> = std::env::args().skip(1).collect();
    match args.iter().map(String::as_str).collect::<Vec<_>>()[..] {
        ["serve", dir, _, ..] => serve(Path::new(dir), args[2..].to_vec()),
        ["announce", dir] => announce(Path::new(dir)).map(|text| print!("{text}")),
        ["announced", dir] => announced(Path::new(dir)),
        _ => {
            eprintln!("{USAGE}");
            std::process::exit(2);
        }
    }
}

fn serve(dir: &Path, projects: Vec<String>) -> io::Result<()> {
    if std::env::var("LISTEN_FDS").as_deref() != Ok("1") {
        return Err(io::Error::other("expected one socket from systemd"));
    }
    // SAFETY: systemd passes the listening socket as fd 3, and nothing else here uses it.
    let listener = unsafe { UnixListener::from_raw_fd(3) };
    let limits = Limits::default();
    let service = Arc::new(Service {
        max_report: limits.max_report,
        store: Mutex::new(Store::open(dir, &projects, limits, now())?),
        projects,
        body_time: BODY_TIME,
    });
    let sweeper = service.clone();
    std::thread::spawn(move || loop {
        std::thread::sleep(Duration::from_millis(store::HOUR));
        sweeper.store().sweep(now());
    });
    let connections = Arc::new(AtomicUsize::new(0));
    for stream in listener.incoming() {
        let stream = match stream {
            Ok(stream) => stream,
            Err(error) => {
                eprintln!("accept: {error}");
                std::thread::sleep(Duration::from_millis(100));
                continue;
            }
        };
        if connections.load(Ordering::SeqCst) >= MAX_CONNECTIONS {
            continue; // drops, and so closes, it
        }
        connections.fetch_add(1, Ordering::SeqCst);
        let guard = Connection(connections.clone());
        let service = service.clone();
        let thread = std::thread::Builder::new().spawn(move || {
            let _guard = guard;
            service.handle(stream);
        });
        if let Err(error) = thread {
            eprintln!("thread: {error}");
        }
    }
    Ok(())
}

/// Counts a connection down, also when its thread panics.
struct Connection(Arc<AtomicUsize>);
impl Drop for Connection {
    fn drop(&mut self) {
        self.0.fetch_sub(1, Ordering::SeqCst);
    }
}

/// The Discord notice for what came since the last one that was sent, or nothing. What it
/// covers goes to `announcing` (the newest report's time, then the alerts' files), which
/// `announced` makes final, so a failed post is tried again. Alerts come first.
fn announce(dir: &Path) -> io::Result<String> {
    let last: u64 = fs::read_to_string(dir.join("announced")).ok().and_then(|t| t.trim().parse().ok()).unwrap_or(0);
    let new: Vec<_> = store::read_reports(dir)?.into_iter().filter(|r| r.received > last).collect();
    let mut covers = vec![new.last().map_or(last, |r| r.received).to_string()];
    let mut lines = Vec::new();
    for file in fs::read_dir(dir)? {
        let file = file?;
        let name = file.file_name().to_string_lossy().into_owned();
        if name.starts_with("alert-") {
            lines.push(format!("⚠️ {}", fs::read_to_string(file.path())?));
            covers.push(name);
        }
    }
    if !new.is_empty() {
        lines.push(format!("🐞 {} new bug report{}:", new.len(), if new.len() == 1 { "" } else { "s" }));
    }
    for report in new.iter().take(NAMED) {
        let version = report.version.as_deref().unwrap_or("unknown version");
        lines.push(format!("- `{}`: {} {version}, {} kB", report.id, report.project, report.size.div_ceil(1000)));
    }
    if new.len() > NAMED {
        lines.push(format!("- and {} more", new.len() - NAMED));
    }
    if !lines.is_empty() {
        fs::write(dir.join("announcing"), covers.join("\n"))?;
    }
    Ok(lines.iter().map(|line| format!("{line}\n")).collect())
}

fn announced(dir: &Path) -> io::Result<()> {
    let covers = fs::read_to_string(dir.join("announcing"))?;
    let mut covers = covers.lines();
    let temporary = dir.join("announced.tmp");
    fs::write(&temporary, covers.next().unwrap_or("0"))?;
    fs::rename(&temporary, dir.join("announced"))?;
    for alert in covers.filter(|name| name.starts_with("alert-") && !name.contains('/')) {
        fs::remove_file(dir.join(alert))?;
    }
    fs::remove_file(dir.join("announcing"))
}

#[cfg(test)]
mod tests {
    use super::*;
    use store::tests::Dir;

    #[test]
    fn notices_are_repeated_until_sent() {
        let dir = Dir::new();
        let mut store = Store::open(&dir.0, &["eln".to_owned()], Limits::default(), 1000).unwrap();
        assert_eq!(announce(&dir.0).unwrap(), "");
        let id = store.add("eln", "a", Some("0.2.0".into()), None, b"x", 1000).unwrap();
        fs::write(dir.0.join("alert-full"), "full").unwrap();
        let text = format!("⚠️ full\n🐞 1 new bug report:\n- `{id}`: eln 0.2.0, 1 kB\n");
        assert_eq!(announce(&dir.0).unwrap(), text);
        assert_eq!(announce(&dir.0).unwrap(), text);
        announced(&dir.0).unwrap();
        assert_eq!(announce(&dir.0).unwrap(), "");
        for n in 0..12 {
            store.add("eln", "a", None, None, b"x", 2000 + n).unwrap();
        }
        let text = announce(&dir.0).unwrap();
        assert!(text.starts_with("🐞 12 new bug reports:") && text.ends_with("- and 2 more\n"), "{text}");
        assert!(text.contains("eln unknown version"));
    }
}
