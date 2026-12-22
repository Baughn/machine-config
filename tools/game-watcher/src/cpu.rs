//! Moves batch work off the V-cache cores while somebody is using them.
//!
//! The registry (modules/cpu-registry.nix) lists the units. Interactive ones
//! always keep the cache cores. Batch ones get the other half while somebody
//! is there, and every core once nobody has been for `idle_after_seconds`.
//! Nix also sets the confined values statically, so they hold without us.

use nix::libc;
use std::collections::{HashMap, HashSet};
use std::fs::{self, File};
use std::io::{ErrorKind, Read};
use std::os::unix::fs::OpenOptionsExt;
use std::path::PathBuf;
use std::time::{Duration, Instant};
use tracing::{info, warn};

use crate::config::CpuConfig;
use crate::service;

/// How long to wait before retrying a unit systemd refused to change.
const RETRY: Duration = Duration::from_secs(30);
/// How often to look for newly plugged-in keyboards and mice.
const INPUT_RESCAN: Duration = Duration::from_secs(10);

pub struct CpuPolicy {
    config: CpuConfig,
    presence: Presence,
    connections: Connections,
    input: Option<InputDevices>,
    /// Properties each unit was last given; a unit is missing until that worked.
    applied: HashMap<String, Vec<String>>,
    failed: HashMap<String, Instant>,
}

impl CpuPolicy {
    pub fn new(config: CpuConfig, now: Instant) -> Self {
        Self {
            presence: Presence::new(Duration::from_secs(config.idle_after_seconds), now),
            connections: Connections::new(Duration::from_secs(config.tcp_min_seconds)),
            input: config.input.then(InputDevices::new),
            applied: HashMap::new(),
            failed: HashMap::new(),
            config,
        }
    }

    pub fn tick(&mut self, now: Instant, game_running: bool) {
        let mut present = game_running;
        if !self.config.tcp_ports.is_empty() {
            let open = established(&self.config.tcp_ports);
            present |= self.connections.tick(open, now);
        }
        if let Some(input) = &mut self.input {
            present |= input.active(now);
        }
        if let Some(idle) = self.presence.tick(present, now) {
            if idle {
                info!("nobody here: batch units may use all CPUs");
            } else {
                info!("somebody is here: batch units leave the cache CPUs");
            }
        }
        self.apply(now);
    }

    /// Confine the batch units again before exiting.
    pub fn shutdown(&mut self, now: Instant) {
        self.presence.idle = false;
        self.failed.clear();
        self.apply(now);
    }

    fn apply(&mut self, now: Instant) {
        for (unit, properties) in wanted(&self.config, self.presence.idle) {
            if self.applied.get(&unit) == Some(&properties) {
                continue;
            }
            if self.failed.get(&unit).is_some_and(|&at| now < at + RETRY) {
                continue;
            }
            match service::set_properties(&unit, &properties) {
                Ok(()) => {
                    self.failed.remove(&unit);
                    self.applied.insert(unit, properties);
                }
                Err(e) => {
                    if self.failed.insert(unit.clone(), now).is_none() {
                        warn!(error = %e, unit, "setting CPUs failed; retrying");
                    }
                    self.applied.remove(&unit);
                }
            }
        }
    }
}

/// The properties every registered unit should have now.
fn wanted(config: &CpuConfig, idle: bool) -> Vec<(String, Vec<String>)> {
    let interactive = config
        .interactive
        .iter()
        .map(|unit| (unit.clone(), vec![format!("AllowedCPUs={}", config.cache_cpus)]));
    let batch = config.batch.iter().map(|b| {
        let cpus = if idle { &config.all_cpus } else { &config.other_cpus };
        let mut properties = vec![format!("AllowedCPUs={cpus}")];
        if let Some(quota) = &b.quota {
            let quota = if idle { &quota.idle } else { &quota.busy };
            properties.push(format!("CPUQuota={quota}"));
        }
        (b.unit.clone(), properties)
    });
    interactive.chain(batch).collect()
}

/// Busy at once when somebody arrives, idle only after a while without anyone.
struct Presence {
    idle_after: Duration,
    last_seen: Instant,
    idle: bool,
}

impl Presence {
    /// Starts out busy: we don't know who was here before us.
    fn new(idle_after: Duration, now: Instant) -> Self {
        Self { idle_after, last_seen: now, idle: false }
    }

    /// Returns the new `idle` when it changed.
    fn tick(&mut self, present: bool, now: Instant) -> Option<bool> {
        if present {
            self.last_seen = now;
        }
        let idle = !present && now.duration_since(self.last_seen) >= self.idle_after;
        (idle != self.idle).then(|| {
            self.idle = idle;
            idle
        })
    }
}

/// Established connections, counted once they have lasted `min_age`, so that
/// server-list pings and port scans aren't players.
struct Connections {
    min_age: Duration,
    since: HashMap<String, Instant>,
}

impl Connections {
    fn new(min_age: Duration) -> Self {
        Self { min_age, since: HashMap::new() }
    }

    fn tick(&mut self, open: HashSet<String>, now: Instant) -> bool {
        self.since.retain(|connection, _| open.contains(connection));
        for connection in open {
            self.since.entry(connection).or_insert(now);
        }
        self.since.values().any(|&at| now.duration_since(at) >= self.min_age)
    }
}

fn established(ports: &[u16]) -> HashSet<String> {
    ["/proc/net/tcp", "/proc/net/tcp6"]
        .iter()
        .filter_map(|path| fs::read_to_string(path).ok())
        .flat_map(|table| parse_established(&table, ports))
        .collect()
}

/// "local remote" of each established connection to one of our `ports`.
fn parse_established(table: &str, ports: &[u16]) -> Vec<String> {
    table
        .lines()
        .skip(1)
        .filter_map(|line| {
            let mut fields = line.split_whitespace().skip(1);
            let (local, remote, state) = (fields.next()?, fields.next()?, fields.next()?);
            let port = u16::from_str_radix(local.rsplit(':').next()?, 16).ok()?;
            (state == "01" && ports.contains(&port)).then(|| format!("{local} {remote}"))
        })
        .collect()
}

/// Keyboards and mice. We only learn that something was pressed or moved;
/// which key it was is never looked at.
struct InputDevices {
    devices: HashMap<PathBuf, File>,
    scanned: Option<Instant>,
}

impl InputDevices {
    fn new() -> Self {
        Self { devices: HashMap::new(), scanned: None }
    }

    fn active(&mut self, now: Instant) -> bool {
        if self.scanned.is_none_or(|at| now >= at + INPUT_RESCAN) {
            self.scan();
            self.scanned = Some(now);
        }
        let mut active = false;
        self.devices.retain(|_, file| match drain(file) {
            Ok(events) => {
                active |= events;
                true
            }
            Err(_) => false, // unplugged
        });
        active
    }

    fn scan(&mut self) {
        let Ok(entries) = fs::read_dir("/sys/class/input") else {
            return;
        };
        for entry in entries.flatten() {
            let name = entry.file_name();
            let path = PathBuf::from("/dev/input").join(&name);
            if !name.to_string_lossy().starts_with("event") || self.devices.contains_key(&path) {
                continue;
            }
            let capability = |kind: &str| {
                fs::read_to_string(entry.path().join("device/capabilities").join(kind)).unwrap_or_default()
            };
            if !is_keyboard_or_mouse(&capability("key"), &capability("rel")) {
                continue;
            }
            match fs::OpenOptions::new().read(true).custom_flags(libc::O_NONBLOCK).open(&path) {
                Ok(file) => {
                    self.devices.insert(path, file);
                }
                Err(e) => warn!(error = %e, path = %path.display(), "can't open input device"),
            }
        }
    }
}

/// From sysfs capability bitmaps (hex words, lowest last): the A key, or REL_X.
fn is_keyboard_or_mouse(key: &str, rel: &str) -> bool {
    let lowest = |bitmap: &str| {
        bitmap.split_whitespace().last().and_then(|word| u64::from_str_radix(word, 16).ok()).unwrap_or(0)
    };
    lowest(key) & (1 << 30) != 0 || lowest(rel) & 1 != 0
}

/// Read all pending events; true if any was a key, button or movement.
fn drain(file: &mut File) -> std::io::Result<bool> {
    const EVENT: usize = std::mem::size_of::<libc::input_event>();
    let mut buffer = [0u8; EVENT * 64];
    let mut active = false;
    loop {
        match file.read(&mut buffer) {
            Ok(0) => return Ok(active),
            Ok(n) => {
                // The type follows the timestamp; code and value stay unread.
                active |= buffer[..n].chunks_exact(EVENT).any(|event| {
                    let kind = u16::from_ne_bytes([event[EVENT - 8], event[EVENT - 7]]);
                    kind == 1 || kind == 2 // EV_KEY, EV_REL
                });
            }
            Err(e) if e.kind() == ErrorKind::WouldBlock => return Ok(active),
            Err(e) if e.kind() == ErrorKind::Interrupted => {}
            Err(e) => return Err(e),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::{BatchUnit, Quota};

    const SECOND: Duration = Duration::from_secs(1);

    #[test]
    fn busy_at_once_idle_after_a_while() {
        let start = Instant::now();
        let mut p = Presence::new(SECOND * 300, start);
        assert_eq!(p.tick(false, start + SECOND * 299), None);
        assert_eq!(p.tick(false, start + SECOND * 300), Some(true));
        assert_eq!(p.tick(false, start + SECOND * 301), None);
        assert_eq!(p.tick(true, start + SECOND * 302), Some(false));
        assert_eq!(p.tick(false, start + SECOND * 303), None);
        assert_eq!(p.tick(false, start + SECOND * 602), Some(true));
    }

    #[test]
    fn short_connections_are_not_players() {
        let start = Instant::now();
        let mut c = Connections::new(SECOND * 10);
        let open = |names: &[&str]| names.iter().map(|s| s.to_string()).collect::<HashSet<_>>();
        assert!(!c.tick(open(&["a"]), start));
        assert!(!c.tick(open(&["b"]), start + SECOND * 10));
        assert!(c.tick(open(&["b", "c"]), start + SECOND * 20));
        assert!(!c.tick(open(&["c"]), start + SECOND * 21));
    }

    #[test]
    fn finds_established_connections_to_our_ports() {
        let table = "  sl  local_address rem_address   st tx_queue\n\
             0: 00000000:63DD 00000000:0000 0A 0\n\
             1: 0100007F:63DD 0200007F:D431 01 0\n\
             2: 0100007F:63DD 0200007F:D432 06 0\n\
             3: 0100007F:0016 0200007F:D433 01 0\n\
             4: 0000000000000000FFFF00000100007F:63DE 0000000000000000FFFF00000200007F:D434 01 0\n";
        let found = parse_established(table, &[25565, 25566]);
        assert_eq!(found.len(), 2);
        assert!(found[0].ends_with(":D431") && found[1].ends_with(":D434"));
    }

    #[test]
    fn recognises_keyboards_and_mice() {
        assert!(is_keyboard_or_mouse("1000000000007 ff9f207ac14057ff febeffdfffefffff fffffffffffffffe\n", "0\n"));
        assert!(is_keyboard_or_mouse("ffff0000 0 0 0 0\n", "1943\n"));
        assert!(!is_keyboard_or_mouse("10000000000000 0\n", "0\n")); // power button
        assert!(!is_keyboard_or_mouse("7fdb000000000000 0 0 0 0\n", "0\n")); // gamepad
        assert!(!is_keyboard_or_mouse("", ""));
    }

    #[test]
    fn only_batch_units_change() {
        let config = CpuConfig {
            cache_cpus: "0-1".into(),
            other_cpus: "2-3".into(),
            all_cpus: "0-3".into(),
            idle_after_seconds: 300,
            interactive: vec!["game.service".into()],
            batch: vec![BatchUnit {
                unit: "work.slice".into(),
                quota: Some(Quota { busy: "200%".into(), idle: "400%".into() }),
            }],
            tcp_ports: vec![],
            tcp_min_seconds: 10,
            input: false,
        };
        let units = |idle| wanted(&config, idle);
        assert_eq!(units(false)[0], units(true)[0]);
        assert_eq!(units(false)[0].1, ["AllowedCPUs=0-1"]);
        assert_eq!(units(false)[1].1, ["AllowedCPUs=2-3", "CPUQuota=200%"]);
        assert_eq!(units(true)[1].1, ["AllowedCPUs=0-3", "CPUQuota=400%"]);
    }
}
