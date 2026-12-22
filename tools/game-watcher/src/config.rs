use anyhow::{Context, Result};
use serde::Deserialize;
use std::path::Path;

#[derive(Debug, Deserialize)]
pub struct Config {
    #[serde(default = "default_poll_interval")]
    pub poll_interval_ms: u64,
    #[serde(default = "default_gpu_poll_interval")]
    pub gpu_poll_interval_ms: u64,
    /// Cpulist applied to every detected game's process tree, including games
    /// not listed in `games`. A game's own `cpu_affinity` takes precedence.
    #[serde(default)]
    pub default_cpu_affinity: Option<String>,
    #[serde(default)]
    pub games: Vec<Game>,
    #[serde(default)]
    pub gpu_guards: Vec<GpuGuard>,
    /// The CPU registry (cpu.rs, modules/cpu-registry.nix).
    #[serde(default)]
    pub cpu: Option<CpuConfig>,
}

#[derive(Debug, Deserialize, Clone)]
pub struct CpuConfig {
    /// Cpulists: the V-cache half, the other half, and both.
    pub cache_cpus: String,
    pub other_cpus: String,
    pub all_cpus: String,
    pub idle_after_seconds: u64,
    pub interactive: Vec<String>,
    pub batch: Vec<BatchUnit>,
    /// Connections to these local ports mean somebody is here...
    pub tcp_ports: Vec<u16>,
    /// ...once they have lasted this long.
    pub tcp_min_seconds: u64,
    /// So does using a keyboard or mouse.
    pub input: bool,
}

#[derive(Debug, Deserialize, Clone)]
pub struct BatchUnit {
    pub unit: String,
    #[serde(default)]
    pub quota: Option<Quota>,
}

/// CPUQuota values, for units whose limit should also rise when nobody is here.
#[derive(Debug, Deserialize, Clone)]
pub struct Quota {
    pub busy: String,
    pub idle: String,
}

fn default_poll_interval() -> u64 {
    1000
}
fn default_gpu_poll_interval() -> u64 {
    2000
}

#[derive(Debug, Deserialize)]
pub struct Game {
    pub name: String,
    pub app_id: u32,
    /// Optional cpulist (e.g. "0-7,16-23") to pin the game's process tree to.
    /// Overrides `default_cpu_affinity`.
    #[serde(default)]
    pub cpu_affinity: Option<String>,
    #[serde(default)]
    pub firewall: Vec<FirewallRule>,
}

#[derive(Debug, Deserialize, Clone)]
pub struct FirewallRule {
    pub proto: Proto,
    pub port: u16,
    /// Optional inbound interface (e.g. "wg0"). Omit for global.
    #[serde(default)]
    pub interface: Option<String>,
    /// Generate an ip6tables rule in addition to iptables.
    #[serde(default = "default_true")]
    pub ipv6: bool,
}

fn default_true() -> bool {
    true
}

#[derive(Debug, Deserialize, Clone, Copy)]
#[serde(rename_all = "lowercase")]
pub enum Proto {
    Udp,
    Tcp,
}

impl Proto {
    pub fn as_str(self) -> &'static str {
        match self {
            Proto::Udp => "udp",
            Proto::Tcp => "tcp",
        }
    }
}

#[derive(Debug, Deserialize)]
pub struct GpuGuard {
    pub name: String,
    /// The guard is active whenever any of these games (by `name`) is running.
    pub requires_any_of: Vec<String>,
    pub service: String,
    pub gpu_util_threshold_pct: u32,
    pub settle_seconds: u64,
    pub action: GuardAction,
    #[serde(default)]
    pub escalate: Option<Escalate>,
}

#[derive(Debug, Deserialize, Clone, Copy, PartialEq, Eq)]
#[serde(rename_all = "lowercase")]
pub enum GuardAction {
    Restart,
    Stop,
}

#[derive(Debug, Deserialize)]
pub struct Escalate {
    pub when_triggers_exceed: usize,
    pub within_seconds: u64,
    pub action: GuardAction,
    /// Escalation only applies if any of these games (by `name`) is running.
    pub applies_if_any_of: Vec<String>,
}

impl Config {
    pub fn load(path: &Path) -> Result<Self> {
        let text = std::fs::read_to_string(path)
            .with_context(|| format!("reading config file {}", path.display()))?;
        let cfg: Config = toml::from_str(&text)
            .with_context(|| format!("parsing config file {}", path.display()))?;
        Ok(cfg)
    }
}
