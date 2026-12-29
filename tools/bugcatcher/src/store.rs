//! Reports on disk, and every limit on taking them. All times are Unix milliseconds, passed in.

use sha2::{Digest, Sha256};
use std::collections::{HashMap, VecDeque};
use std::fs::{self, File, OpenOptions};
use std::io::{self, Read, Write};
use std::net::{IpAddr, Ipv6Addr};
use std::os::unix::fs::OpenOptionsExt;
use std::path::{Path, PathBuf};

pub const HOUR: u64 = 3_600_000;
pub const DAY: u64 = 24 * HOUR;
/// No look-alikes: no 0/O, 1/I/L or U.
const ALPHABET: &[u8; 30] = b"23456789ABCDEFGHJKMNPQRSTVWXYZ";
const ID_LEN: usize = 8;
/// Distinct origins remembered at once; past this, the one idle longest is forgotten.
const MAX_ORIGINS: usize = 100_000;

#[derive(Clone, Debug)]
pub struct Limits {
    pub max_report: u64,
    pub origin_hour: usize,
    pub origin_day: usize,
    pub origin_active: usize,
    pub origin_kept: usize,
    pub origin_kept_bytes: u64,
    pub active: usize,
    pub day_reports: usize,
    pub day_bytes: u64,
    pub kept_reports: usize,
    pub kept_bytes: u64,
    pub max_age: u64,
}

impl Default for Limits {
    fn default() -> Self {
        const MB: u64 = 1_000_000;
        Limits {
            max_report: 8 * MB,
            origin_hour: 6,
            origin_day: 20,
            origin_active: 2,
            origin_kept: 20,
            origin_kept_bytes: 64 * MB,
            active: 16,
            day_reports: 1000,
            day_bytes: 1000 * MB,
            kept_reports: 10_000,
            kept_bytes: 10_000 * MB,
            max_age: 180 * DAY,
        }
    }
}

#[derive(Clone, Debug, PartialEq)]
pub struct Report {
    pub project: String,
    pub id: String,
    pub received: u64,
    pub size: u64,
    pub origin: String,
    pub sha256: String,
    pub version: Option<String>,
    pub commit: Option<String>,
}

#[derive(Debug, PartialEq)]
pub enum Refusal {
    /// 429, with the seconds until it is worth trying again.
    Rate(u64),
    /// 507
    Full,
}

#[derive(Default)]
struct Origin {
    attempts: VecDeque<u64>,
    active: usize,
}

pub struct Store {
    root: PathBuf,
    limits: Limits,
    key: [u8; 32],
    /// Oldest first.
    reports: VecDeque<Report>,
    kept: u64,
    origins: HashMap<String, Origin>,
    active: usize,
    /// Sizes of admitted uploads that aren't stored yet.
    reserved: u64,
    intake: VecDeque<(u64, u64)>,
    alerted: HashMap<&'static str, u64>,
}

pub fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

fn random(buf: &mut [u8]) -> io::Result<()> {
    File::open("/dev/urandom")?.read_exact(buf)
}

fn new_id(project: &str) -> io::Result<String> {
    let mut id = project.to_ascii_uppercase() + "-";
    let mut left = ID_LEN;
    while left > 0 {
        let mut byte = [0u8];
        random(&mut byte)?;
        // 240 = 8 * 30: drop the rest, so every character is equally likely.
        if byte[0] < 240 {
            id.push(ALPHABET[byte[0] as usize % ALPHABET.len()] as char);
            left -= 1;
        }
    }
    Ok(id)
}

fn is_id(project: &str, id: &str) -> bool {
    id.strip_prefix(&(project.to_ascii_uppercase() + "-"))
        .is_some_and(|rest| rest.len() == ID_LEN && rest.bytes().all(|b| ALPHABET.contains(&b)))
}

/// 2026-12-29T15:19:38Z (days to a civil date: Howard Hinnant's algorithm).
pub fn utc(ms: u64) -> String {
    let secs = ms / 1000;
    let z = (secs / 86400) as i64 + 719_468;
    let era = z / 146_097;
    let doe = z % 146_097;
    let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let (day, month) = (doy - (153 * mp + 2) / 5 + 1, if mp < 10 { mp + 3 } else { mp - 9 });
    let year = yoe + era * 400 + i64::from(month <= 2);
    let (h, m, s) = (secs / 3600 % 24, secs / 60 % 60, secs % 60);
    format!("{year:04}-{month:02}-{day:02}T{h:02}:{m:02}:{s:02}Z")
}

impl Report {
    fn json(&self) -> String {
        let value = serde_json::json!({
            "id": self.id, "project": self.project, "received": self.received, "received_utc": utc(self.received),
            "size": self.size, "sha256": self.sha256, "origin": self.origin,
            "version": self.version, "commit": self.commit,
        });
        format!("{value:#}\n")
    }

    fn parse(project: &str, id: &str, text: &str) -> Option<Report> {
        let value: serde_json::Value = serde_json::from_str(text).ok()?;
        let string = |key: &str| value[key].as_str().map(str::to_owned);
        Some(Report {
            project: project.to_owned(),
            id: id.to_owned(),
            received: value["received"].as_u64()?,
            size: value["size"].as_u64()?,
            origin: string("origin")?,
            sha256: string("sha256")?,
            version: string("version"),
            commit: string("commit"),
        })
    }
}

fn is_project(name: &str) -> bool {
    !name.is_empty() && name.bytes().all(|b| b.is_ascii_lowercase() || b.is_ascii_digit())
}

/// Every complete report under `root`, oldest first. The .json is written last, so it marks one.
pub fn read_reports(root: &Path) -> io::Result<Vec<Report>> {
    let mut found = Vec::new();
    for dir in fs::read_dir(root)? {
        let dir = dir?.path();
        let Some(project) = dir.file_name().and_then(|n| n.to_str()).filter(|n| is_project(n)) else { continue };
        if !dir.is_dir() {
            continue;
        }
        for file in fs::read_dir(&dir)? {
            let path = file?.path();
            let id = path.file_stem().and_then(|n| n.to_str()).unwrap_or("");
            if path.extension().is_some_and(|e| e == "json") && is_id(project, id) && path.with_extension("zip").exists()
            {
                // It can be deleted between the listing and the read (`announce` runs beside the service).
                let Ok(text) = fs::read_to_string(&path) else { continue };
                match Report::parse(project, id, &text) {
                    Some(report) => found.push(report),
                    None => eprintln!("{}: not a report's metadata; ignored", path.display()),
                }
            }
        }
    }
    found.sort_by(|a, b| (a.received, &a.id).cmp(&(b.received, &b.id)));
    Ok(found)
}

fn write_new(path: &Path, mode: u32, data: &[u8]) -> io::Result<()> {
    let mut file = OpenOptions::new().write(true).create_new(true).mode(mode).open(path)?;
    file.write_all(data)?;
    file.sync_all()
}

impl Store {
    pub fn open(root: &Path, projects: &[String], limits: Limits, now: u64) -> io::Result<Store> {
        for project in projects {
            let dir = root.join(project);
            fs::create_dir_all(&dir)?;
            // What a crash left half-written: temporary files, and a zip without its .json.
            for file in fs::read_dir(&dir)? {
                let path = file?.path();
                let half = path.extension().is_some_and(|e| e == "tmp")
                    || path.extension().is_some_and(|e| e == "zip") && !path.with_extension("json").exists();
                if half {
                    fs::remove_file(&path)?;
                }
            }
        }
        let key_path = root.join("origin.key");
        if !key_path.exists() {
            let mut key = [0u8; 32];
            random(&mut key)?;
            write_new(&key_path, 0o600, &key)?;
        }
        let key = fs::read(&key_path)?.try_into().map_err(|_| io::Error::other("origin.key isn't 32 bytes"))?;
        let reports: VecDeque<Report> = read_reports(root)?.into();
        let mut store = Store {
            root: root.to_owned(),
            limits,
            key,
            kept: reports.iter().map(|r| r.size).sum(),
            origins: HashMap::new(),
            active: 0,
            reserved: 0,
            intake: reports.iter().map(|r| (r.received, r.size)).collect(),
            alerted: HashMap::new(),
            reports,
        };
        // A restart doesn't reset the rate of those whose reports are here.
        for report in &store.reports {
            store.origins.entry(report.origin.clone()).or_default().attempts.push_back(report.received);
        }
        store.sweep(now);
        Ok(store)
    }

    /// The origin a limit applies to: a keyed hash of an IPv4 address or an IPv6 /56, so the
    /// address itself isn't kept.
    pub fn origin(&self, address: IpAddr) -> String {
        let network = match address.to_canonical() {
            IpAddr::V4(v4) => format!("4/{v4}"),
            IpAddr::V6(v6) => format!("6/{}", Ipv6Addr::from(u128::from(v6) >> 72 << 72)),
        };
        // The key has a fixed length and SHA-256's length extension is no use here.
        hex(&Sha256::new().chain_update(self.key).chain_update(network).finalize()[..8])
    }

    fn forget_old(&mut self, now: u64) {
        while self.intake.front().is_some_and(|(at, _)| now.saturating_sub(*at) >= DAY) {
            self.intake.pop_front();
        }
    }

    /// Take one of the upload slots, whatever comes of the upload; false if none is free. Then
    /// `leave` must follow. Refused uploads take one too, or they could hold every connection.
    pub fn enter(&mut self, origin: &str) -> bool {
        if self.active >= self.limits.active {
            return false;
        }
        if !self.origins.contains_key(origin) && self.origins.len() >= MAX_ORIGINS {
            let idle = self.origins.iter().filter(|(_, who)| who.active == 0);
            if let Some(name) = idle.min_by_key(|(_, who)| who.attempts.back()).map(|(name, _)| name.clone()) {
                self.origins.remove(&name);
            }
        }
        let who = self.origins.entry(origin.to_owned()).or_default();
        if who.active >= self.limits.origin_active {
            return false;
        }
        who.active += 1;
        self.active += 1;
        true
    }

    /// Give back the slot, and the `reserved` bytes `admit` let in (0 if it refused).
    pub fn leave(&mut self, origin: &str, reserved: u64) {
        if let Some(who) = self.origins.get_mut(origin) {
            who.active -= 1;
        }
        self.active -= 1;
        self.reserved -= reserved;
    }

    /// Whether `origin`, which has a slot, may upload `size` bytes now. If so they are reserved
    /// until `leave`. Attempts count towards the origin's rate unless an overall limit refuses them.
    pub fn admit(&mut self, origin: &str, size: u64, now: u64) -> Result<(), Refusal> {
        let limits = self.limits.clone();
        let who = self.origins.entry(origin.to_owned()).or_default();
        while who.attempts.front().is_some_and(|at| now.saturating_sub(*at) >= DAY) {
            who.attempts.pop_front();
        }
        // The attempt that has to age out before the next is allowed, for each window.
        let wait = [(limits.origin_hour, HOUR), (limits.origin_day, DAY)]
            .iter()
            .filter_map(|&(most, window)| {
                let blocking = *who.attempts.iter().rev().nth(most - 1)?;
                (blocking + window).checked_sub(now).filter(|left| *left > 0)
            })
            .max();
        if let Some(left) = wait {
            return Err(Refusal::Rate(left.div_ceil(1000)));
        }
        self.forget_old(now);
        let taken: u64 = self.intake.iter().map(|(_, size)| size).sum::<u64>() + self.reserved;
        if self.intake.len() + self.active > limits.day_reports || taken + size > limits.day_bytes {
            let oldest = self.intake.front().map_or(now, |(at, _)| *at);
            self.alert("intake", "Bug reports: the daily intake limit is reached; new ones are refused for now.", now);
            return Err(Refusal::Rate((oldest + DAY).saturating_sub(now).div_ceil(1000).max(60)));
        }
        let count = self.reports.len() + self.active;
        if count > limits.kept_reports || self.kept + self.reserved + size > limits.kept_bytes {
            self.alert("full", "Bug reports: the store is full, so new ones are refused. Delete some or raise the limit.", now);
            return Err(Refusal::Full);
        }
        self.origins.entry(origin.to_owned()).or_default().attempts.push_back(now);
        self.reserved += size;
        Ok(())
    }

    /// Store a report. Its slot and reservation are still held, so for a moment it counts twice
    /// rather than not at all.
    pub fn add(
        &mut self, project: &str, origin: &str, version: Option<String>, commit: Option<String>, body: &[u8], now: u64,
    ) -> io::Result<String> {
        let dir = self.root.join(project);
        let id = loop {
            let id = new_id(project)?;
            if !dir.join(format!("{id}.zip")).exists() && !dir.join(format!("{id}.json")).exists() {
                break id;
            }
        };
        let report = Report {
            project: project.to_owned(),
            id: id.clone(),
            // Strictly increasing, whatever the clock does: `announce` goes by it.
            received: self.reports.back().map_or(now, |last| now.max(last.received + 1)),
            size: body.len() as u64,
            origin: origin.to_owned(),
            sha256: hex(&Sha256::digest(body)),
            version,
            commit,
        };
        for (kind, data) in [("zip", body), ("json", report.json().as_bytes())] {
            let temporary = dir.join(format!("{id}.{kind}.tmp"));
            let written = write_new(&temporary, 0o640, data)
                .and_then(|()| fs::rename(&temporary, dir.join(format!("{id}.{kind}"))));
            if let Err(error) = written {
                let _ = fs::remove_file(&temporary);
                let _ = fs::remove_file(dir.join(format!("{id}.zip")));
                self.alert("write", "Bug reports: storing one failed; see bugcatcher's log.", now);
                return Err(error);
            }
        }
        self.kept += report.size;
        self.intake.push_back((now, report.size));
        self.reports.push_back(report);
        self.trim(origin);
        Ok(id)
    }

    /// Drop the origin's own oldest reports until it is within its share.
    fn trim(&mut self, origin: &str) {
        loop {
            let mine = self.reports.iter().filter(|r| r.origin == origin);
            let (count, bytes) = mine.fold((0, 0), |(n, b), r| (n + 1, b + r.size));
            if count <= self.limits.origin_kept && bytes <= self.limits.origin_kept_bytes {
                return;
            }
            let Some(oldest) = self.reports.iter().position(|r| r.origin == origin) else { return };
            self.remove(oldest);
        }
    }

    fn remove(&mut self, index: usize) {
        let Some(report) = self.reports.remove(index) else { return };
        self.kept -= report.size;
        let path = self.root.join(&report.project).join(&report.id);
        // The .json first: without it the zip counts as half-written and goes at the next start.
        for kind in ["json", "zip"] {
            match fs::remove_file(path.with_extension(kind)) {
                Err(error) if error.kind() != io::ErrorKind::NotFound => {
                    eprintln!("deleting {}.{kind}: {error}", report.id)
                }
                _ => {}
            }
        }
        println!("deleted {}", report.id);
    }

    /// Hourly: what is too old, what someone deleted by hand, and origins with nothing left to remember.
    pub fn sweep(&mut self, now: u64) {
        for index in (0..self.reports.len()).rev() {
            let report = &self.reports[index];
            let gone = !self.root.join(&report.project).join(format!("{}.json", report.id)).exists();
            if gone || now.saturating_sub(report.received) >= self.limits.max_age {
                self.remove(index);
            }
        }
        self.forget_old(now);
        self.origins.retain(|_, who| {
            who.active > 0 || who.attempts.back().is_some_and(|at| now.saturating_sub(*at) < DAY)
        });
    }

    /// Leave a file for `announce`, at most once a day for each kind.
    fn alert(&mut self, kind: &'static str, text: &str, now: u64) {
        eprintln!("{text}");
        if self.alerted.get(kind).is_some_and(|at| now.saturating_sub(*at) < DAY) {
            return;
        }
        let temporary = self.root.join("alert.tmp");
        let written = fs::write(&temporary, text)
            .and_then(|()| fs::rename(&temporary, self.root.join(format!("alert-{kind}"))));
        match written {
            Ok(()) => drop(self.alerted.insert(kind, now)),
            Err(error) => eprintln!("alert: {error}"),
        }
    }
}

#[cfg(test)]
pub mod tests {
    use super::*;

    pub struct Dir(pub PathBuf);
    impl Dir {
        pub fn new() -> Dir {
            let mut name = [0u8; 8];
            random(&mut name).unwrap();
            let path = std::env::temp_dir().join(format!("bugcatcher-{}", hex(&name)));
            fs::create_dir(&path).unwrap();
            Dir(path)
        }
    }
    impl Drop for Dir {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    const T0: u64 = 1_798_557_578_000;

    fn open(dir: &Dir, limits: Limits, now: u64) -> Store {
        Store::open(&dir.0, &["eln".to_owned()], limits, now).unwrap()
    }

    fn upload(store: &mut Store, origin: &str, body: &[u8], now: u64) -> Result<String, Refusal> {
        assert!(store.enter(origin));
        let admitted = store.admit(origin, body.len() as u64, now);
        let id = admitted.is_ok().then(|| store.add("eln", origin, Some("0.2.0".into()), None, body, now).unwrap());
        store.leave(origin, if admitted.is_ok() { body.len() as u64 } else { 0 });
        assert!(store.active > 0 || store.reserved == 0);
        admitted.map(|()| id.unwrap())
    }

    fn ids(store: &Store) -> Vec<String> {
        store.reports.iter().map(|r| r.id.clone()).collect()
    }

    #[test]
    fn dates() {
        assert_eq!(utc(T0), "2026-12-29T15:19:38Z");
        assert_eq!(utc(951_782_400_000), "2000-02-29T00:00:00Z");
    }

    #[test]
    fn stored_with_its_metadata_and_read_back() {
        let dir = Dir::new();
        let mut store = open(&dir, Limits::default(), T0);
        let id = upload(&mut store, "a", b"PK\x03\x04data", T0).unwrap();
        assert!(is_id("eln", &id), "{id}");
        assert_eq!(fs::read(dir.0.join(format!("eln/{id}.zip"))).unwrap(), b"PK\x03\x04data");
        let json: serde_json::Value =
            serde_json::from_str(&fs::read_to_string(dir.0.join(format!("eln/{id}.json"))).unwrap()).unwrap();
        assert_eq!(json["received_utc"], "2026-12-29T15:19:38Z");
        assert_eq!((&json["size"], &json["version"], &json["commit"]), (&8.into(), &"0.2.0".into(), &serde_json::Value::Null));
        let again = open(&dir, Limits::default(), T0 + 1);
        assert_eq!(again.reports, store.reports);
        assert_eq!((again.kept, again.key), (8, store.key));
    }

    #[test]
    fn half_written_reports_go_at_start() {
        let dir = Dir::new();
        fs::create_dir(dir.0.join("eln")).unwrap();
        fs::write(dir.0.join("eln/ELN-22222222.zip"), "x").unwrap();
        fs::write(dir.0.join("eln/ELN-33333333.json.tmp"), "x").unwrap();
        open(&dir, Limits::default(), T0);
        assert_eq!(fs::read_dir(dir.0.join("eln")).unwrap().count(), 0);
    }

    #[test]
    fn origins_are_addresses_or_v6_networks() {
        let dir = Dir::new();
        let store = open(&dir, Limits::default(), T0);
        let of = |a: &str| store.origin(a.parse().unwrap());
        assert_eq!(of("192.0.2.1"), of("::ffff:192.0.2.1"));
        assert_ne!(of("192.0.2.1"), of("192.0.2.2"));
        assert_eq!(of("2001:db8:1:100::1"), of("2001:db8:1:1ff:ffff::2"));
        assert_ne!(of("2001:db8:1:100::1"), of("2001:db8:1:200::1"));
    }

    #[test]
    fn rate_per_origin() {
        let dir = Dir::new();
        let mut store = open(&dir, Limits { origin_day: 8, ..Limits::default() }, T0);
        for n in 0..6 {
            upload(&mut store, "a", b"x", T0 + n * 1000).unwrap();
        }
        assert_eq!(upload(&mut store, "a", b"x", T0 + 6000), Err(Refusal::Rate(3594)));
        upload(&mut store, "b", b"x", T0 + 6000).unwrap();
        // A restart remembers.
        let mut store = open(&dir, Limits { origin_day: 8, ..Limits::default() }, T0 + 7000);
        assert!(upload(&mut store, "a", b"x", T0 + 7000).is_err());
        upload(&mut store, "a", b"x", T0 + HOUR).unwrap();
        upload(&mut store, "a", b"x", T0 + HOUR + 1000).unwrap();
        // Now the day's limit: the first has to age out.
        assert_eq!(upload(&mut store, "a", b"x", T0 + 3 * HOUR), Err(Refusal::Rate(21 * 3600)));
        upload(&mut store, "a", b"x", T0 + DAY).unwrap();
    }

    #[test]
    fn an_origin_pushes_out_only_its_own() {
        let dir = Dir::new();
        let limits = Limits { origin_kept: 2, origin_kept_bytes: 10, ..Limits::default() };
        let mut store = open(&dir, limits, T0);
        let other = upload(&mut store, "b", b"other", T0).unwrap();
        let mine: Vec<String> = (1..4).map(|n| upload(&mut store, "a", b"123", T0 + n).unwrap()).collect();
        assert_eq!(ids(&store), [&other, &mine[1], &mine[2]].map(String::clone));
        assert!(!dir.0.join(format!("eln/{}.zip", mine[0])).exists());
        let big = upload(&mut store, "a", b"12345678", T0 + 5).unwrap();
        assert_eq!(ids(&store), [other, big]);
        assert_eq!(store.kept, 13);
    }

    #[test]
    fn concurrent_uploads() {
        let dir = Dir::new();
        let mut store = open(&dir, Limits { active: 3, ..Limits::default() }, T0);
        assert!(store.enter("a") && store.enter("a") && !store.enter("a"));
        assert!(store.enter("b") && !store.enter("c"));
        store.admit("a", 5, T0).unwrap();
        store.leave("a", 5);
        assert!(store.enter("c"));
        assert_eq!((store.active, store.reserved), (3, 0));
    }

    #[test]
    fn overall_limits_refuse_and_alert_once() {
        let dir = Dir::new();
        let mut store = open(&dir, Limits { day_bytes: 10, kept_bytes: 12, ..Limits::default() }, T0);
        upload(&mut store, "a", b"12345678", T0).unwrap();
        // An upload under way counts.
        assert!(store.enter("b") && store.admit("b", 2, T0).is_ok());
        assert_eq!(upload(&mut store, "c", b"1", T0), Err(Refusal::Rate(86400)));
        assert_eq!(upload(&mut store, "d", b"1", T0), Err(Refusal::Rate(86400)));
        store.leave("b", 2);
        assert_eq!(upload(&mut store, "c", b"12345", T0 + DAY), Err(Refusal::Full));
        assert_eq!(store.reports.len(), 1);
        assert!(dir.0.join("alert-intake").exists() && dir.0.join("alert-full").exists());
        // It wasn't the origin's doing, so it didn't cost it anything.
        assert!(store.origins["d"].attempts.is_empty());
    }

    #[test]
    fn reports_per_day() {
        let dir = Dir::new();
        let mut store = open(&dir, Limits { day_reports: 2, ..Limits::default() }, T0);
        upload(&mut store, "a", b"1", T0).unwrap();
        upload(&mut store, "b", b"1", T0).unwrap();
        assert!(matches!(upload(&mut store, "c", b"1", T0), Err(Refusal::Rate(_))));
    }

    #[test]
    fn reports_kept() {
        let dir = Dir::new();
        let mut store = open(&dir, Limits { kept_reports: 1, ..Limits::default() }, T0);
        upload(&mut store, "a", b"1", T0).unwrap();
        assert_eq!(upload(&mut store, "b", b"1", T0), Err(Refusal::Full));
    }

    #[test]
    fn the_sweep_deletes_by_age_and_notices_manual_deletions() {
        let dir = Dir::new();
        let mut store = open(&dir, Limits::default(), T0);
        let old = upload(&mut store, "a", b"1", T0).unwrap();
        let by_hand = upload(&mut store, "a", b"1", T0 + DAY).unwrap();
        let new = upload(&mut store, "a", b"1", T0 + DAY).unwrap();
        fs::remove_file(dir.0.join(format!("eln/{by_hand}.json"))).unwrap();
        store.sweep(T0 + 180 * DAY);
        assert_eq!(ids(&store), [new]);
        assert!(!dir.0.join(format!("eln/{old}.json")).exists());
        assert!(!dir.0.join(format!("eln/{by_hand}.zip")).exists());
        assert!(store.origins.is_empty() && store.kept == 1);
    }
}
