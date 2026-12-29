//! One request per connection, from Caddy over a unix socket. See docs/bugcatcher.md for the format.

use crate::store::{Refusal, Store};
use std::io::{self, Read, Write};
use std::net::{IpAddr, Shutdown};
use std::os::unix::net::UnixStream;
use std::sync::{Mutex, MutexGuard};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

const HEAD_LIMIT: usize = 16 * 1024;
const HEAD_TIME: Duration = Duration::from_secs(10);
/// A body that stops coming for this long is given up on.
const STALL_TIME: Duration = Duration::from_secs(30);
const ZIP_MAGIC: [&[u8]; 2] = [b"PK\x03\x04", b"PK\x05\x06"];

pub struct Service {
    pub store: Mutex<Store>,
    pub projects: Vec<String>,
    pub max_report: u64,
    pub body_time: Duration,
}

pub struct Answer {
    status: u16,
    text: String,
    retry_after: Option<u64>,
}

fn answer(status: u16, text: &str) -> Answer {
    Answer { status, text: text.to_owned(), retry_after: None }
}

struct Head {
    method: String,
    path: String,
    origin: Option<IpAddr>,
    length: Option<u64>,
    chunked: bool,
    version: Option<String>,
    commit: Option<String>,
}

pub fn now() -> u64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map_or(0, |d| d.as_millis() as u64)
}

/// A version or commit: short and plain, or treated as absent.
fn label(value: &[u8]) -> Option<String> {
    let plain = |b: &u8| b.is_ascii_alphanumeric() || b"._+-".contains(b);
    (!value.is_empty() && value.len() <= 64 && value.iter().all(plain))
        .then(|| String::from_utf8_lossy(value).into_owned())
}

/// Some bytes before `deadline`; TimedOut after it, however slowly they trickle in.
fn read_some(stream: &mut UnixStream, buf: &mut [u8], deadline: Instant) -> io::Result<usize> {
    let left = deadline.saturating_duration_since(Instant::now());
    if left.is_zero() {
        return Err(io::ErrorKind::TimedOut.into());
    }
    stream.set_read_timeout(Some(left))?;
    match stream.read(buf) {
        Err(error) if error.kind() == io::ErrorKind::WouldBlock => Err(io::ErrorKind::TimedOut.into()),
        Ok(0) => Err(io::ErrorKind::UnexpectedEof.into()),
        other => other,
    }
}

/// One upload's slot and reservation, given back however it ends.
struct Slot<'a> {
    service: &'a Service,
    origin: &'a str,
    reserved: u64,
}

impl Drop for Slot<'_> {
    fn drop(&mut self) {
        self.service.store().leave(self.origin, self.reserved);
    }
}

/// The request's head, and what came of the body with it.
fn read_head(stream: &mut UnixStream) -> io::Result<Result<(Head, Vec<u8>), Answer>> {
    let deadline = Instant::now() + HEAD_TIME;
    let mut data = Vec::new();
    loop {
        let mut chunk = [0u8; 4096];
        let n = read_some(stream, &mut chunk, deadline)?;
        data.extend_from_slice(&chunk[..n]);
        let mut headers = [httparse::EMPTY_HEADER; 64];
        let mut request = httparse::Request::new(&mut headers);
        match request.parse(&data) {
            Ok(httparse::Status::Complete(size)) => {
                let one = |name: &str| {
                    let mut all = request.headers.iter().filter(|h| h.name.eq_ignore_ascii_case(name));
                    all.next().filter(|_| all.next().is_none()).map(|h| h.value)
                };
                let text = |name: &str| one(name).and_then(|v| std::str::from_utf8(v).ok());
                let head = Head {
                    method: request.method.unwrap_or("").to_owned(),
                    path: request.path.unwrap_or("").to_owned(),
                    // Behind Cloudflare the proxy sees only Cloudflare. Anyone who comes straight
                    // here can make this header up; the overall limits hold regardless.
                    origin: ["cf-connecting-ip", "x-origin-address"]
                        .iter()
                        .find_map(|name| text(name)?.parse().ok()),
                    length: text("content-length")
                        .filter(|v| v.bytes().all(|b| b.is_ascii_digit()))
                        .and_then(|v| v.parse().ok()),
                    chunked: request.headers.iter().any(|h| h.name.eq_ignore_ascii_case("transfer-encoding")),
                    version: one("x-report-version").and_then(label),
                    commit: one("x-report-commit").and_then(label),
                };
                return Ok(Ok((head, data.split_off(size))));
            }
            Ok(httparse::Status::Partial) if data.len() < HEAD_LIMIT => {}
            Ok(httparse::Status::Partial) => return Ok(Err(answer(431, "headers too large"))),
            Err(_) => return Ok(Err(answer(400, "bad request"))),
        }
    }
}

impl Service {
    pub fn store(&self) -> MutexGuard<'_, Store> {
        // A panic while holding it leaves counts at worst slightly off; better than refusing for ever.
        self.store.lock().unwrap_or_else(|poisoned| poisoned.into_inner())
    }

    pub fn handle(&self, mut stream: UnixStream) {
        if let Err(error) = self.serve(&mut stream) {
            eprintln!("connection: {error}");
        }
    }

    fn serve(&self, stream: &mut UnixStream) -> io::Result<()> {
        stream.set_write_timeout(Some(HEAD_TIME))?;
        let reply = match read_head(stream)? {
            Ok((head, start)) => self.report(stream, head, start)?,
            Err(refused) => refused,
        };
        let retry = reply.retry_after.map(|s| format!("Retry-After: {s}\r\n")).unwrap_or_default();
        let text = format!(
            "HTTP/1.1 {} x\r\nContent-Type: text/plain\r\nContent-Length: {}\r\n{retry}Connection: close\r\n\r\n{}",
            reply.status, reply.text.len(), reply.text,
        );
        stream.write_all(text.as_bytes())?;
        // An early answer: let the proxy read it before its writes start failing.
        stream.shutdown(Shutdown::Write)?;
        let deadline = Instant::now() + Duration::from_secs(1);
        while read_some(stream, &mut [0u8; 4096], deadline).is_ok() {}
        Ok(())
    }

    fn report(&self, stream: &mut UnixStream, head: Head, start: Vec<u8>) -> io::Result<Answer> {
        let project = head.path.strip_prefix("/v1/report/").and_then(|p| self.projects.iter().find(|q| *q == p));
        let Some(project) = project else { return Ok(answer(404, "no such project")) };
        if head.method != "POST" {
            return Ok(answer(405, "POST a zip"));
        }
        let Some(address) = head.origin else {
            eprintln!("no X-Origin-Address from the proxy");
            return Ok(answer(500, "proxy misconfigured"));
        };
        let Some(length) = head.length.filter(|_| !head.chunked) else { return Ok(answer(411, "Content-Length required")) };
        if length > self.max_report {
            return Ok(answer(413, "report too large"));
        }
        let origin = self.store().origin(address);
        if !self.store().enter(&origin) {
            return Ok(Answer { retry_after: Some(60), ..answer(503, "too many uploads at once") });
        }
        let mut slot = Slot { service: self, origin: &origin, reserved: 0 };
        let admitted = self.store().admit(&origin, length, now());
        if admitted.is_ok() {
            slot.reserved = length;
        }
        // A client that is still sending may never see an early answer, so a refused body is
        // read to its end too (it is under the size limit), without keeping it.
        let body = read_body(stream, start, length, admitted.is_ok(), Instant::now() + self.body_time);
        let body = match body {
            Err(error) if error.kind() == io::ErrorKind::TimedOut => return Ok(answer(408, "upload took too long")),
            other => other?,
        };
        match admitted {
            Err(Refusal::Rate(wait)) => {
                return Ok(Answer { retry_after: Some(wait), ..answer(429, "too many reports") })
            }
            Err(_) => return Ok(answer(507, "no room for more reports")),
            Ok(()) => {}
        }
        if !ZIP_MAGIC.iter().any(|magic| body.starts_with(magic)) {
            return Ok(answer(415, "not a zip"));
        }
        // Not in the `match` itself: that would hold the lock until after `slot` is dropped, which takes it.
        let stored = self.store().add(project, &origin, head.version, head.commit, &body, now());
        match stored {
            Ok(id) => {
                println!("stored {id}: {length} bytes from {origin}");
                Ok(answer(201, &id))
            }
            Err(error) => {
                eprintln!("storing a report: {error}");
                Ok(answer(500, "could not store the report"))
            }
        }
    }
}

fn read_body(stream: &mut UnixStream, start: Vec<u8>, length: u64, keep: bool, deadline: Instant) -> io::Result<Vec<u8>> {
    let mut body = start;
    let mut seen = body.len() as u64;
    let mut chunk = vec![0u8; 64 * 1024];
    while seen < length {
        let want = chunk.len().min((length - seen) as usize);
        let n = read_some(stream, &mut chunk[..want], deadline.min(Instant::now() + STALL_TIME))?;
        seen += n as u64;
        if keep {
            body.extend_from_slice(&chunk[..n]);
        }
    }
    body.truncate(length as usize);
    Ok(body)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::store::{tests::Dir, Limits};

    fn service(dir: &Dir, limits: Limits) -> Service {
        let projects = vec!["eln".to_owned()];
        Service {
            max_report: limits.max_report,
            store: Mutex::new(Store::open(&dir.0, &projects, limits, now()).unwrap()),
            projects,
            body_time: Duration::from_millis(300),
        }
    }

    fn ask(service: &Service, request: &[u8]) -> String {
        let (mut ours, theirs) = UnixStream::pair().unwrap();
        std::thread::scope(|scope| {
            scope.spawn(|| service.handle(theirs));
            ours.write_all(request).unwrap();
            let mut text = String::new();
            ours.read_to_string(&mut text).unwrap();
            ours.shutdown(Shutdown::Both).unwrap(); // the service lingers until we do
            text
        })
    }

    fn post(path: &str, extra: &str, body: &[u8]) -> Vec<u8> {
        let head = format!("POST {path} HTTP/1.1\r\nHost: x\r\nX-Origin-Address: 192.0.2.1\r\n{extra}\r\n");
        [head.as_bytes(), body].concat()
    }

    fn status(text: &str) -> &str {
        &text[9..12]
    }

    const ZIP: &[u8] = b"PK\x03\x04rest";

    #[test]
    fn a_report_is_stored() {
        let dir = Dir::new();
        let service = service(&dir, Limits::default());
        let extra = "Content-Length: 8\r\nX-Report-Version: 26.3-0.2.0\r\nX-Report-Commit: <b>\r\n";
        let text = ask(&service, &post("/v1/report/eln", extra, ZIP));
        assert_eq!(status(&text), "201", "{text}");
        let id = text.rsplit("\r\n").next().unwrap();
        let json = std::fs::read_to_string(dir.0.join(format!("eln/{id}.json"))).unwrap();
        assert!(json.contains(r#""version": "26.3-0.2.0""#) && json.contains(r#""commit": null"#), "{json}");
        assert_eq!(std::fs::read(dir.0.join(format!("eln/{id}.zip"))).unwrap(), ZIP);
    }

    #[test]
    fn refusals() {
        let dir = Dir::new();
        let service = service(&dir, Limits { max_report: 100, ..Limits::default() });
        let cases: [(&str, Vec<u8>); 10] = [
            ("404", post("/v1/report/other", "Content-Length: 8\r\n", ZIP)),
            ("404", post("/v1/report/../eln", "Content-Length: 8\r\n", ZIP)),
            ("404", b"GET / HTTP/1.1\r\n\r\n".to_vec()),
            ("405", b"GET /v1/report/eln HTTP/1.1\r\n\r\n".to_vec()),
            ("411", post("/v1/report/eln", "", b"")),
            ("411", post("/v1/report/eln", "Transfer-Encoding: chunked\r\nContent-Length: 8\r\n", ZIP)),
            ("413", post("/v1/report/eln", "Content-Length: 101\r\n", b"")),
            ("415", post("/v1/report/eln", "Content-Length: 8\r\n", b"not zip!")),
            ("408", post("/v1/report/eln", "Content-Length: 9\r\n", ZIP)),
            ("400", b"\x16\x03\x01\r\n\r\n".to_vec()),
        ];
        for (want, request) in cases {
            let text = ask(&service, &request);
            assert_eq!(status(&text), want, "{}: {text}", String::from_utf8_lossy(&request));
        }
        assert_eq!(std::fs::read_dir(dir.0.join("eln")).unwrap().count(), 0);
        // Without the proxy's header there's no origin to limit.
        let text = ask(&service, b"POST /v1/report/eln HTTP/1.1\r\nContent-Length: 0\r\n\r\n");
        assert_eq!(status(&text), "500");
    }

    #[test]
    fn the_origin_is_cloudflares_client_or_else_the_proxys() {
        let dir = Dir::new();
        let service = service(&dir, Limits { origin_hour: 1, ..Limits::default() });
        let from = |cloudflare: &str| {
            let extra = format!("{cloudflare}Content-Length: 8\r\n");
            status(&ask(&service, &post("/v1/report/eln", &extra, ZIP))).to_owned()
        };
        assert_eq!(from("CF-Connecting-IP: 2001:db8::1\r\n"), "201");
        assert_eq!(from("CF-Connecting-IP: 2001:db8::1\r\n"), "429");
        assert_eq!(from("CF-Connecting-IP: nonsense\r\n"), "201");
        assert_eq!(from(""), "429");
    }

    /// Refused uploads that stop sending hold no more slots than others (Neon's review).
    #[test]
    fn stalled_refusals_take_slots() {
        let dir = Dir::new();
        let service = service(&dir, Limits { origin_hour: 1, ..Limits::default() });
        assert_eq!(status(&ask(&service, &post("/v1/report/eln", "Content-Length: 8\r\n", ZIP))), "201");
        let stalled = post("/v1/report/eln", "Content-Length: 100\r\n", b"");
        let answers: Vec<String> = std::thread::scope(|scope| {
            let all: Vec<_> = (0..5).map(|_| scope.spawn(|| ask(&service, &stalled))).collect();
            all.into_iter().map(|one| one.join().unwrap()).collect()
        });
        let count = |want| answers.iter().filter(|text| status(text) == want).count();
        assert_eq!((count("408"), count("503")), (2, 3), "{answers:?}");
        assert!(service.store().enter("x"));
    }

    #[test]
    fn over_the_rate() {
        let dir = Dir::new();
        let service = service(&dir, Limits { origin_hour: 1, ..Limits::default() });
        let request = post("/v1/report/eln", "Content-Length: 8\r\n", ZIP);
        assert_eq!(status(&ask(&service, &request)), "201");
        let text = ask(&service, &request);
        assert_eq!(status(&text), "429");
        let wait: u64 = text.split("Retry-After: ").nth(1).unwrap().split('\r').next().unwrap().parse().unwrap();
        assert!((3500..=3600).contains(&wait), "{text}");
    }
}
