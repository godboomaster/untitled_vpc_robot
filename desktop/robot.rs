//! Режим --robot: управление клиентом Pi через SSH. Обычная панель этот
//! контроллер не создаёт. Команды фиксированы; пароли и токен ядра не передаются.

use crate::platform;
use crate::probe;
use crate::supervisor::Supervisor;
use crate::texts::{t, tf, Lang};
use serde::{Deserialize, Serialize};
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

pub const ARG: &str = "--robot";
pub const APP_ID: &str = "dev.virtualpersona.panel.robot";
pub const APP_NAME: &str = "Virtual Persona Robot";

// systemd нужны абсолютные пути. $HOME раскрывает оболочка на Pi, а device.env читает сама служба.
const POWEROFF_SCRIPT: &str = r#"systemd-run --user --wait --pipe --collect --quiet --property="EnvironmentFile=$HOME/vpc-robot/device.env" --property="WorkingDirectory=$HOME/vpc-robot" --property=NoNewPrivileges=yes --property=RuntimeMaxSec=10s /usr/bin/python3 -c 'import json, time, uuid; from power import PowerController; print(json.dumps(PowerController().shutdown({"expires_at": time.time() + 5}, command_id="tray-" + uuid.uuid4().hex)), flush=True)'"#;

pub fn requested(args: impl IntoIterator<Item = String>) -> bool {
    args.into_iter().skip(1).any(|arg| arg == ARG)
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq, Eq)]
#[serde(default, rename_all = "camelCase")]
pub struct Config {
    pub host: String,
    pub user: String,
    pub port: u16,
    pub identity_file: String,
    pub device_id: String,
}

impl Default for Config {
    fn default() -> Self {
        Self {
            host: "raspberrypi.local".into(),
            user: "pi".into(),
            port: 22,
            identity_file: String::new(),
            device_id: "raspberrypi".into(),
        }
    }
}

impl Config {
    fn validate(&self, lang: Lang) -> Result<(), String> {
        let host_ok = !self.host.is_empty()
            && !self.host.starts_with(['-', '.'])
            && self.host.bytes().all(|c| c.is_ascii_alphanumeric() || b".-:".contains(&c));
        let user_ok = !self.user.is_empty()
            && !self.user.starts_with('-')
            && self.user.bytes().all(|c| c.is_ascii_alphanumeric() || b"_-".contains(&c));
        if !host_ok || !user_ok || self.port == 0 || self.device_id.trim().is_empty() {
            return Err(t(lang, "robot_err_config"));
        }
        Ok(())
    }
}

#[derive(Clone, Copy, Debug, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct IdleSettings {
    pub interval_minutes: u16,
    pub probability_percent: u8,
}

impl IdleSettings {
    fn validate(self, lang: Lang) -> Result<(), String> {
        if !(1..=1440).contains(&self.interval_minutes) || self.probability_percent > 100 {
            return Err(t(lang, "robot_err_idle_config"));
        }
        Ok(())
    }
}

#[derive(Clone, Copy, Debug, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum Action {
    Enable,
    Project,
    Stop,
    Poweroff,
}

#[derive(Clone, Copy, Debug, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum Service {
    Unknown,
    Active,
    Inactive,
    Failed,
    Unreachable,
}

const OFF_CONFIRM_DELAY_SEC: u64 = 20;

#[derive(Clone, Copy, Debug, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum PowerState { Unknown, On, ShuttingDown, Off }

impl PowerState {
    pub fn blocks_actions(self) -> bool { matches!(self, Self::ShuttingDown | Self::Off) }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
struct ShutdownReceipt { config: Config, accepted_at: u64 }

fn epoch() -> u64 {
    SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default().as_secs()
}

fn write_private_json(path: &Path, value: &impl Serialize) -> std::io::Result<()> {
    if let Some(parent) = path.parent() { fs::create_dir_all(parent)?; }
    let tmp = path.with_extension("json.tmp");
    let mut options = fs::OpenOptions::new();
    options.write(true).create(true).truncate(true);
    #[cfg(unix)] { use std::os::unix::fs::OpenOptionsExt; options.mode(0o600); }
    use std::io::Write;
    options.open(&tmp)?.write_all(serde_json::to_string_pretty(value)?.as_bytes())?;
    fs::rename(tmp, path)
}

fn read_shutdown(path: &Path, config: &Config) -> Option<ShutdownReceipt> {
    let receipt_path = path.with_file_name("robot-shutdown.json");
    if let Ok(data) = fs::read_to_string(&receipt_path) {
        let receipt: ShutdownReceipt = serde_json::from_str(&data).ok()?;
        return (receipt.config == *config && receipt.accepted_at > 0 && receipt.accepted_at <= epoch() + 5).then_some(receipt);
    }
    // Migrate an already accepted shutdown from the preceding tray version.
    let report: serde_json::Value = serde_json::from_str(&fs::read_to_string(path.with_file_name("robot-status.json")).ok()?).ok()?;
    let at = report["reportedAt"].as_u64()?;
    if report.get("powerState").is_none() && report["host"].as_str() == Some(config.host.as_str()) && report["shutdownRequested"] == true
        && report.get("error").map_or(true, |value| value.is_null()) && at > 0 && at <= epoch() + 5 && epoch().saturating_sub(at) <= 300 {
        let receipt = ShutdownReceipt { config: config.clone(), accepted_at: at };
        let _ = write_private_json(&receipt_path, &receipt);
        return Some(receipt);
    }
    None
}

#[derive(Clone, Debug, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct View {
    pub config: Config,
    pub service: Service,
    /// Подтверждение именно от /api/devices выбранного ядра, не от SSH.
    pub connected: Option<bool>,
    pub busy: bool,
    pub action: Option<Action>,
    pub error: Option<String>,
    pub ssh_error: Option<String>,
    pub shutdown_requested: bool,
    pub shutdown_started_at: Option<u64>,
    pub power_state: PowerState,
    pub idle_settings: Option<IdleSettings>,
    pub idle_error: Option<String>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum RemoteCommand {
    Status,
    Start,
    Stop,
    Poweroff,
    IdleRead,
    IdleSave(IdleSettings),
}

impl RemoteCommand {
    fn script(self) -> String {
        match self {
            // show, в отличие от is-active, успешно возвращает и inactive.
            Self::Status => "systemctl --user show vpc-robot.service --property=ActiveState --value".into(),
            Self::Start => "systemctl --user start vpc-robot.service".into(),
            Self::Stop => "systemctl --user stop vpc-robot.service".into(),
            Self::Poweroff => POWEROFF_SCRIPT.into(),
            Self::IdleRead => "/usr/bin/python3 ~/vpc-robot/head_idle_settings.py get".into(),
            Self::IdleSave(settings) => format!(
                "/usr/bin/python3 ~/vpc-robot/head_idle_settings.py set --interval-minutes {} --probability-percent {}",
                settings.interval_minutes, settings.probability_percent),
        }
    }
}

fn ssh_command(cfg: &Config, remote: RemoteCommand, lang: Lang) -> Result<Command, String> {
    cfg.validate(lang)?;
    if let RemoteCommand::IdleSave(settings) = remote { settings.validate(lang)?; }
    let mut cmd = Command::new("ssh");
    cmd.args([
        "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-o", "ConnectionAttempts=1",
        "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=2",
        "-o", "StrictHostKeyChecking=yes", "-p", &cfg.port.to_string(),
    ]);
    if !cfg.identity_file.is_empty() {
        cmd.arg("-i").arg(&cfg.identity_file);
    }
    cmd.arg(format!("{}@{}", cfg.user, cfg.host)).arg(remote.script());
    platform::quiet(&mut cmd);
    Ok(cmd)
}

fn ssh(cfg: &Config, remote: RemoteCommand, lang: Lang) -> Result<String, String> {
    let mut cmd = ssh_command(cfg, remote, lang)?;
    let output = platform::run_with_timeout(&mut cmd, Duration::from_secs(30))
        .ok_or_else(|| t(lang, "robot_err_ssh"))?;
    if !output.status.success() {
        let detail = String::from_utf8_lossy(&output.stderr).trim().chars().take(1200).collect::<String>();
        return Err(tf(lang, "robot_err_remote", if detail.is_empty() { output.status.to_string() } else { detail }));
    }
    Ok(String::from_utf8_lossy(&output.stdout).trim().to_string())
}

type Remote = dyn Fn(&Config, RemoteCommand) -> Result<String, String> + Send + Sync;

#[derive(Clone)]
pub struct Robot {
    inner: Arc<Mutex<View>>,
    op: Arc<Mutex<()>>,
    path: PathBuf,
    remote: Arc<Remote>,
    lang: Lang,
}

impl Robot {
    pub fn new(path: PathBuf, lang: Lang) -> Self {
        let loaded = match fs::read_to_string(&path) {
            Ok(body) => serde_json::from_str(&body).map_err(|e| e.to_string()),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(Config::default()),
            Err(e) => Err(e.to_string()),
        };
        let (config, error) = match loaded {
            Ok(cfg) => (cfg, None),
            Err(e) => (Config::default(), Some(tf(lang, "robot_err_remote", e))),
        };
        let receipt = if error.is_none() { read_shutdown(&path, &config) } else { None };
        Self {
            inner: Arc::new(Mutex::new(View {
                config, service: Service::Unknown, connected: None, busy: false, action: None, error,
                ssh_error: None, shutdown_requested: receipt.is_some(),
                shutdown_started_at: receipt.as_ref().map(|value| value.accepted_at),
                power_state: if receipt.is_some() { PowerState::ShuttingDown } else { PowerState::Unknown },
                idle_settings: None, idle_error: None,
            })),
            op: Arc::new(Mutex::new(())),
            path,
            remote: Arc::new(move |cfg, cmd| ssh(cfg, cmd, lang)),
            lang,
        }
    }

    pub fn view(&self) -> View {
        self.inner.lock().unwrap_or_else(|e| e.into_inner()).clone()
    }

    pub fn save(&self, mut cfg: Config) -> Result<View, String> {
        cfg.host = cfg.host.trim().to_string();
        cfg.user = cfg.user.trim().to_string();
        cfg.identity_file = cfg.identity_file.trim().to_string();
        cfg.device_id = cfg.device_id.trim().to_string();
        cfg.validate(self.lang)?;
        let _op = self.op.lock().unwrap_or_else(|e| e.into_inner());
        let mut view = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        if view.busy {
            return Err(t(self.lang, "robot_err_busy"));
        }
        if let Some(parent) = self.path.parent() {
            fs::create_dir_all(parent).map_err(|e| e.to_string())?;
        }
        let tmp = self.path.with_extension("json.tmp");
        fs::write(&tmp, serde_json::to_string_pretty(&cfg).map_err(|e| e.to_string())?).map_err(|e| e.to_string())?;
        fs::rename(tmp, &self.path).map_err(|e| e.to_string())?;
        let changed = view.config != cfg;
        view.config = cfg;
        if !changed { return Ok(view.clone()); }
        let _ = fs::remove_file(self.path.with_file_name("robot-shutdown.json"));
        let _ = fs::remove_file(self.path.with_file_name("robot-status.json"));
        view.service = Service::Unknown;
        view.connected = None;
        view.error = None;
        view.ssh_error = None;
        view.shutdown_requested = false;
        view.shutdown_started_at = None;
        view.power_state = PowerState::Unknown;
        view.idle_settings = None;
        view.idle_error = None;
        Ok(view.clone())
    }

    pub fn save_idle(&self, settings: IdleSettings) -> Result<View, String> {
        settings.validate(self.lang)?;
        let _op = self.op.lock().unwrap_or_else(|e| e.into_inner());
        let cfg = {
            let mut view = self.inner.lock().unwrap_or_else(|e| e.into_inner());
            if view.busy { return Err(t(self.lang, "robot_err_busy")); }
            if view.power_state.blocks_actions() { return Err(t(self.lang, "robot_err_power_off")); }
            view.busy = true;
            view.idle_error = None;
            view.config.clone()
        };
        let result = (self.remote)(&cfg, RemoteCommand::IdleSave(settings))
            .and_then(|output| parse_idle_settings(&output, self.lang))
            .and_then(|saved| if saved == settings { Ok(saved) } else { Err(t(self.lang, "robot_err_idle_reply")) });
        let mut view = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        view.busy = false;
        match result {
            Ok(saved) => { view.idle_settings = Some(saved); Ok(view.clone()) }
            Err(error) => { view.idle_error = Some(error.clone()); Err(error) }
        }
    }

    pub fn run(&self, action: Action, sup: Supervisor) -> Result<(), String> {
        {
            let mut view = self.inner.lock().unwrap_or_else(|e| e.into_inner());
            if view.busy {
                return Err(t(self.lang, "robot_err_busy"));
            }
            view.config.validate(self.lang)?;
            if view.shutdown_requested {
                if action == Action::Poweroff || action == Action::Stop { return Ok(()); }
                return Err(t(self.lang, "robot_err_power_off"));
            }
            view.busy = true;
            view.action = Some(action);
            view.error = None;
            view.ssh_error = None;
            view.shutdown_requested = false;
        }
        let me = self.clone();
        thread::spawn(move || {
            let _op = me.op.lock().unwrap_or_else(|e| e.into_inner());
            let cfg = me.view().config;
            let result = me.execute(action, &cfg, &sup);
            if action != Action::Poweroff || result.is_err() {
                me.refresh(&sup);
            }
            if action == Action::Poweroff && result.is_ok() { me.accept_shutdown(epoch()); }
            let mut view = me.inner.lock().unwrap_or_else(|e| e.into_inner());
            view.error = result.err();
            view.busy = false;
            view.action = None;
        });
        Ok(())
    }

    fn execute(&self, action: Action, cfg: &Config, sup: &Supervisor) -> Result<(), String> {
        if action == Action::Project {
            sup.start_blocking();
            let deadline = Instant::now() + Duration::from_secs(125);
            while !probe::health(&sup.api()) {
                let (backend, _, busy) = sup.views();
                if !busy {
                    if let Some(error) = backend.error {
                        return Err(format!("{}: {error}", t(self.lang, "robot_err_core")));
                    }
                }
                if Instant::now() >= deadline {
                    return Err(t(self.lang, "robot_err_core"));
                }
                thread::sleep(Duration::from_millis(500));
            }
        }
        service_action(cfg, action, self.remote.as_ref(), self.lang)?;
        if matches!(action, Action::Enable | Action::Project) {
            if (self.remote)(cfg, RemoteCommand::Status)? != "active" {
                return Err(t(self.lang, "robot_err_start"));
            }
        }
        if action == Action::Project {
            let deadline = Instant::now() + Duration::from_secs(45);
            loop {
                if connected(sup, &cfg.device_id) == Some(true) {
                    return Ok(());
                }
                if Instant::now() >= deadline {
                    return Err(t(self.lang, "robot_err_connect"));
                }
                thread::sleep(Duration::from_secs(1));
            }
        }
        Ok(())
    }

    fn accept_shutdown(&self, accepted_at: u64) {
        let receipt = {
            let mut view = self.inner.lock().unwrap_or_else(|e| e.into_inner());
            view.service = Service::Unreachable;
            view.connected = Some(false);
            view.shutdown_requested = true;
            view.shutdown_started_at = Some(accepted_at);
            view.power_state = PowerState::ShuttingDown;
            view.ssh_error = None;
            view.idle_error = None;
            ShutdownReceipt { config: view.config.clone(), accepted_at }
        };
        let _ = write_private_json(&self.path.with_file_name("robot-shutdown.json"), &receipt);
    }

    fn refresh(&self, sup: &Supervisor) {
        let cfg = self.view().config;
        let status = (self.remote)(&cfg, RemoteCommand::Status);
        let reachable = status.is_ok();
        let online = connected(sup, &cfg.device_id);
        self.update_status(status, online);
        if reachable && !self.view().power_state.blocks_actions() {
            let result = (self.remote)(&cfg, RemoteCommand::IdleRead)
                .and_then(|output| parse_idle_settings(&output, self.lang));
            let mut view = self.inner.lock().unwrap_or_else(|e| e.into_inner());
            match result {
                Ok(settings) => { view.idle_settings = Some(settings); view.idle_error = None; }
                Err(error) => view.idle_error = Some(error),
            }
        }
    }

    fn update_status(&self, status: Result<String, String>, online: Option<bool>) {
        self.update_status_at(status, online, epoch());
    }

    fn update_status_at(&self, status: Result<String, String>, online: Option<bool>, now: u64) {
        let mut view = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        view.connected = online;
        let elapsed = view.shutdown_started_at.map(|started| now.saturating_sub(started));
        let mut clear_receipt = false;
        view.service = match status {
            Ok(state) => {
                view.ssh_error = None;
                // После восстановления SSH сохраняем ошибки самих команд.
                if view.error.as_deref().map(|error| is_ssh_connection_error(error, self.lang)).unwrap_or(false) {
                    view.error = None;
                }
                // Клиент останавливается раньше, чем истекает задержка выключения в logind.
                if view.shutdown_requested && (state == "active" || elapsed.is_some_and(|seconds| seconds >= OFF_CONFIRM_DELAY_SEC)) {
                    view.shutdown_requested = false;
                    view.shutdown_started_at = None;
                    clear_receipt = true;
                }
                view.power_state = if view.shutdown_requested { PowerState::ShuttingDown } else { PowerState::On };
                match state.as_str() {
                    "active" => Service::Active,
                    "inactive" => Service::Inactive,
                    "failed" => Service::Failed,
                    _ => Service::Unknown,
                }
            }
            Err(e) => {
                if view.shutdown_requested {
                    view.ssh_error = None;
                    view.power_state = if elapsed.is_some_and(|seconds| seconds >= OFF_CONFIRM_DELAY_SEC) && online != Some(true) {
                        view.connected = Some(false);
                        PowerState::Off
                    } else { PowerState::ShuttingDown };
                } else {
                    view.ssh_error = Some(e);
                    view.power_state = if online == Some(true) { PowerState::On } else { PowerState::Unknown };
                }
                Service::Unreachable
            }
        };
        // Реестр ядра ещё до 40 с помнит последнее обращение клиента.
        if matches!(view.service, Service::Inactive | Service::Failed) && view.connected.is_some() {
            view.connected = Some(false);
        }
        drop(view);
        if clear_receipt {
            let _ = fs::remove_file(self.path.with_file_name("robot-shutdown.json"));
        }
    }

    fn write_status(&self) {
        // Для диагностики SSH из панели сохраняем только результат проверки.
        let view = self.view();
        let report = serde_json::json!({
            "reportedAt": SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default().as_secs(),
            "host": view.config.host,
            "service": view.service,
            "connected": view.connected,
            "sshError": view.ssh_error,
            "error": view.error,
            "shutdownRequested": view.shutdown_requested,
            "shutdownStartedAt": view.shutdown_started_at,
            "powerState": view.power_state,
            "settingsError": view.idle_error,
            "settingsLoaded": view.idle_settings.is_some(),
        });
        let path = self.path.with_file_name("robot-status.json");
        let save = || -> std::io::Result<()> {
            if let Some(parent) = path.parent() { fs::create_dir_all(parent)?; }
            let tmp = path.with_extension("json.tmp");
            let mut options = fs::OpenOptions::new();
            options.write(true).create(true).truncate(true);
            #[cfg(unix)] {
                use std::os::unix::fs::OpenOptionsExt;
                options.mode(0o600);
            }
            use std::io::Write;
            options.open(&tmp)?.write_all(serde_json::to_string_pretty(&report)?.as_bytes())?;
            fs::rename(tmp, &path)
        };
        let _ = save();
    }

    pub fn spawn_monitor(&self, sup: Supervisor, notify: impl Fn(View) + Send + 'static) {
        let me = self.clone();
        thread::spawn(move || {
            let mut last = None;
            let mut checked = Instant::now() - Duration::from_secs(10);
            loop {
                let view = me.view();
                if last.as_ref() != Some(&view) {
                    notify(view.clone());
                    last = Some(view);
                }
                if !me.view().busy && checked.elapsed() >= Duration::from_secs(10) {
                    if let Ok(_op) = me.op.try_lock() {
                        if !me.view().busy {
                            me.refresh(&sup);
                            me.write_status();
                            checked = Instant::now();
                        }
                    }
                }
                thread::sleep(Duration::from_secs(1));
            }
        });
    }
}

fn is_ssh_connection_error(error: &str, lang: Lang) -> bool {
    error == t(lang, "robot_err_ssh") || [
        "ssh: ", "kex_exchange_identification:", "Connection closed by ",
        "Connection reset by ", "Permission denied (publickey",
    ].iter().any(|fragment| error.contains(fragment))
}

fn connected(sup: &Supervisor, id: &str) -> Option<bool> {
    let result = probe::api_get(&sup.api(), "/api/devices", 2000).ok()?;
    connected_from_response(&result, id)
}

fn connected_from_response(result: &serde_json::Value, id: &str) -> Option<bool> {
    let devices = result.get("devices")?.as_array()?;
    Some(devices.iter().any(|device| device["id"].as_str() == Some(id) && device["online"] == true))
}

fn parse_idle_settings(output: &str, lang: Lang) -> Result<IdleSettings, String> {
    let settings: IdleSettings = serde_json::from_str(output).map_err(|_| t(lang, "robot_err_idle_reply"))?;
    settings.validate(lang)?;
    Ok(settings)
}

fn confirmed_poweroff(output: &str) -> bool {
    let Ok(reply) = serde_json::from_str::<serde_json::Value>(output) else { return false };
    let data = &reply["data"];
    let Some(scheduled) = data["scheduled_for"].as_f64() else { return false };
    let Ok(now) = SystemTime::now().duration_since(UNIX_EPOCH) else { return false };
    data["status"] == "scheduled"
        && data["platform"] == "raspberry_pi_4"
        && data["hardware_power_cut"] == false
        && scheduled.is_finite()
        && scheduled > now.as_secs_f64()
        && scheduled - now.as_secs_f64() <= 15.0
}

fn service_action(cfg: &Config, action: Action, remote: &Remote, lang: Lang) -> Result<(), String> {
    match action {
        Action::Enable | Action::Project => remote(cfg, RemoteCommand::Start).map(|_| ()),
        Action::Stop => remote(cfg, RemoteCommand::Stop).map(|_| ()),
        Action::Poweroff => {
            remote(cfg, RemoteCommand::Stop)?;
            let output = remote(cfg, RemoteCommand::Poweroff)?;
            if !confirmed_poweroff(&output) {
                return Err(t(lang, "robot_err_shutdown_ack"));
            }
            Ok(())
        }
    }
}

fn controller(state: &crate::state::AppState) -> Result<&Robot, String> {
    state.robot.as_ref().ok_or_else(|| t(state.lang, "robot_err_mode"))
}

#[tauri::command]
pub async fn robot_save(state: tauri::State<'_, crate::state::AppState>, config: Config) -> Result<View, String> {
    let robot = controller(&state)?.clone();
    tauri::async_runtime::spawn_blocking(move || robot.save(config)).await.map_err(|e| e.to_string())?
}

#[tauri::command]
pub async fn robot_idle_save(state: tauri::State<'_, crate::state::AppState>, settings: IdleSettings) -> Result<View, String> {
    let robot = controller(&state)?.clone();
    tauri::async_runtime::spawn_blocking(move || robot.save_idle(settings)).await.map_err(|e| e.to_string())?
}

#[tauri::command]
pub fn robot_action(state: tauri::State<'_, crate::state::AppState>, action: Action) -> Result<(), String> {
    controller(&state)?.run(action, state.sup.clone())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn idle_settings_require_valid_values_and_exact_pi_ack() {
        for (minutes, chance) in [(1,0),(2,50),(1440,100)] {
            let settings = IdleSettings { interval_minutes: minutes, probability_percent: chance };
            assert_eq!(parse_idle_settings(&serde_json::to_string(&settings).unwrap(), Lang::En), Ok(settings));
            let script = RemoteCommand::IdleSave(settings).script();
            assert!(script.contains(&format!("--interval-minutes {minutes} --probability-percent {chance}")));
        }
        for data in [r#"{}"#, r#"{"intervalMinutes":0,"probabilityPercent":50}"#,
                     r#"{"intervalMinutes":2,"probabilityPercent":101}"#,
                     r#"{"intervalMinutes":2.5,"probabilityPercent":50}"#,
                     r#"{"intervalMinutes":2,"probabilityPercent":true}"#,
                     r#"{"intervalMinutes":2,"probabilityPercent":50,"extra":1}"#] {
            assert!(parse_idle_settings(data, Lang::En).is_err());
        }
    }

    #[test]
    fn idle_save_confirms_pi_values_and_preserves_state_on_errors() {
        let path = std::env::temp_dir().join(format!("vpc-idle-save-{}.json", std::process::id()));
        let mut robot = Robot::new(path.clone(), Lang::En);
        let settings = IdleSettings { interval_minutes: 7, probability_percent: 30 };
        robot.remote = Arc::new(move |_, command| {
            assert_eq!(command, RemoteCommand::IdleSave(settings));
            Ok(serde_json::to_string(&settings).unwrap())
        });
        assert_eq!(robot.save_idle(settings).unwrap().idle_settings, Some(settings));
        assert!(!path.exists()); // Preferences belong to the Pi, not connection config.
        assert!(robot.save_idle(IdleSettings { interval_minutes: 0, ..settings }).is_err());
        assert!(!robot.view().busy);
        robot.remote = Arc::new(|_, _| Err("SSH unavailable".into()));
        assert_eq!(robot.save_idle(settings), Err("SSH unavailable".into()));
        assert_eq!(robot.view().idle_settings, Some(settings));
        assert!(!robot.view().busy);
        robot.remote = Arc::new(|_, _| Ok(r#"{"intervalMinutes":2,"probabilityPercent":50}"#.into()));
        assert!(robot.save_idle(settings).is_err());
        assert_eq!(robot.view().idle_settings, Some(settings));
        assert!(!robot.view().busy);
    }

    #[test]
    fn ssh_failure_keeps_the_independent_online_report_and_records_native_error() {
        let dir = std::env::temp_dir().join(format!("vpc-robot-probe-{}", std::process::id()));
        let robot = Robot::new(dir.join("robot.json"), Lang::En);
        robot.update_status(Err("SSH local-network access denied".into()), Some(true));
        let view = robot.view();
        assert_eq!(view.connected, Some(true));
        assert_eq!(view.service, Service::Unreachable);
        robot.write_status();
        let data: serde_json::Value = serde_json::from_str(&fs::read_to_string(dir.join("robot-status.json")).unwrap()).unwrap();
        assert_eq!(data["connected"], true);
        assert_eq!(data["sshError"], "SSH local-network access denied");
        assert_eq!(data["settingsLoaded"], false);
        #[cfg(unix)] {
            use std::os::unix::fs::PermissionsExt;
            assert_eq!(fs::metadata(dir.join("robot-status.json")).unwrap().permissions().mode() & 0o777, 0o600);
        }
        robot.update_status(Ok("active".into()), Some(true));
        robot.write_status();
        assert!(robot.view().ssh_error.is_none());
        fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn recovered_ssh_clears_boot_connection_errors_but_preserves_command_failures() {
        let robot = Robot::new(std::env::temp_dir().join("vpc-recovered-view.json"), Lang::En);
        for message in [
            "Robot: ssh: Could not resolve hostname raspberrypi.local: nodename nor servname provided, or not known".to_string(),
            "Robot: ssh: connect to host raspberrypi.local port 22: No route to host".to_string(),
            t(Lang::En, "robot_err_ssh"),
        ] {
            robot.inner.lock().unwrap().error = Some(message.clone());
            robot.update_status(Err("still booting".into()), Some(false));
            assert_eq!(robot.view().error.as_deref(), Some(message.as_str()));
            robot.update_status(Ok("active".into()), Some(true));
            assert!(robot.view().error.is_none());
            assert!(robot.view().ssh_error.is_none());
        }
        for message in ["Robot: shutdown-not-authorized-without-password", "Robot: Failed to start transient service unit"] {
            robot.inner.lock().unwrap().error = Some(message.into());
            robot.update_status(Ok("active".into()), Some(true));
            assert_eq!(robot.view().error.as_deref(), Some(message));
        }
    }

    #[test]
    fn confirmed_shutdown_needs_delay_and_both_disconnect_reports() {
        let dir = std::env::temp_dir().join(format!("vpc-power-stages-{}", std::process::id()));
        let robot = Robot::new(dir.join("robot.json"), Lang::En);
        let at = epoch();
        robot.accept_shutdown(at);
        assert_eq!(robot.view().power_state, PowerState::ShuttingDown);
        robot.update_status_at(Err("offline".into()), Some(false), at + 19);
        assert_eq!(robot.view().power_state, PowerState::ShuttingDown);
        robot.update_status_at(Err("offline".into()), Some(true), at + 20);
        assert_eq!(robot.view().power_state, PowerState::ShuttingDown);
        robot.update_status_at(Err("offline".into()), Some(false), at + 21);
        assert_eq!(robot.view().power_state, PowerState::Off);
        assert!(robot.view().power_state.blocks_actions());
        assert!(robot.view().ssh_error.is_none());
        assert_eq!(robot.view().connected, Some(false));
        fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn lost_connection_without_accepted_shutdown_is_never_off() {
        let robot = Robot::new(std::env::temp_dir().join("vpc-power-unknown.json"), Lang::En);
        robot.update_status_at(Err("DNS unavailable".into()), Some(false), epoch() + 600);
        assert_eq!(robot.view().power_state, PowerState::Unknown);
        assert!(!robot.view().shutdown_requested);
        assert!(robot.view().ssh_error.is_some());
        robot.update_status(Err("SSH unavailable".into()), Some(true));
        assert_eq!(robot.view().power_state, PowerState::On);
    }

    #[test]
    fn accepted_shutdown_survives_restart_and_clears_when_pi_returns() {
        let dir = std::env::temp_dir().join(format!("vpc-power-restart-{}", std::process::id()));
        let path = dir.join("robot.json");
        let robot = Robot::new(path.clone(), Lang::En);
        robot.accept_shutdown(epoch() - 60);
        let restarted = Robot::new(path.clone(), Lang::En);
        assert!(restarted.view().shutdown_requested);
        restarted.update_status(Err("offline".into()), Some(false));
        assert_eq!(restarted.view().power_state, PowerState::Off);
        restarted.write_status();
        let after_second_restart = Robot::new(path.clone(), Lang::En);
        assert!(after_second_restart.view().shutdown_requested);
        // Even a Pi with its client stopped is powered on if SSH responds again.
        after_second_restart.update_status(Ok("inactive".into()), Some(false));
        assert_eq!(after_second_restart.view().power_state, PowerState::On);
        assert!(!after_second_restart.view().shutdown_requested);
        assert!(!dir.join("robot-shutdown.json").exists());
        let again = Robot::new(path, Lang::En);
        assert!(!again.view().shutdown_requested);
        assert_eq!(again.view().power_state, PowerState::Unknown);
        fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn shutdown_receipt_does_not_apply_to_a_different_robot() {
        let dir = std::env::temp_dir().join(format!("vpc-power-config-{}", std::process::id()));
        let path = dir.join("robot.json");
        let robot = Robot::new(path.clone(), Lang::En);
        robot.accept_shutdown(epoch() - 60);
        let other = Config { host: "other-pi.local".into(), ..Config::default() };
        fs::write(&path, serde_json::to_string(&other).unwrap()).unwrap();
        assert!(!Robot::new(path, Lang::En).view().shutdown_requested);
        fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn current_accepted_shutdown_is_migrated_from_previous_tray() {
        let dir = std::env::temp_dir().join(format!("vpc-power-migrate-{}", std::process::id()));
        fs::create_dir_all(&dir).unwrap();
        fs::write(dir.join("robot-status.json"), serde_json::json!({
            "host":"raspberrypi.local", "shutdownRequested":true, "error":null, "reportedAt":epoch()-60,
            "service":"unreachable", "connected":false
        }).to_string()).unwrap();
        let robot = Robot::new(dir.join("robot.json"), Lang::En);
        assert!(robot.view().shutdown_requested);
        robot.update_status(Err("offline".into()), Some(false));
        assert_eq!(robot.view().power_state, PowerState::Off);
        assert!(dir.join("robot-shutdown.json").exists());
        fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn robot_mode_requires_an_explicit_launch_flag() {
        let args = |items: &[&str]| items.iter().map(|s| s.to_string()).collect::<Vec<_>>();
        assert!(!requested(args(&["vpc-panel"])));
        assert!(!requested(args(&["vpc-panel", "--autostart"])));
        assert!(!requested(args(&["/vpc-robot/vpc-panel", "--robot=false"])));
        assert!(requested(args(&["vpc-panel", "--autostart", "--robot"])));
    }

    #[test]
    fn ssh_is_noninteractive_and_preserves_identity_path_as_one_argument() {
        let cfg = Config { identity_file: "/path with spaces/key".into(), ..Config::default() };
        let cmd = ssh_command(&cfg, RemoteCommand::Start, Lang::En).unwrap();
        let args: Vec<_> = cmd.get_args().map(|s| s.to_string_lossy().into_owned()).collect();
        assert!(args.contains(&"BatchMode=yes".to_string()));
        assert!(args.contains(&"StrictHostKeyChecking=yes".to_string()));
        assert!(args.contains(&cfg.identity_file));
        assert_eq!(args.last().unwrap(), &RemoteCommand::Start.script());
        for host in ["-oProxyCommand=bad", "pi; poweroff", "$(poweroff)", "host\nother"] {
            let bad = Config { host: host.into(), ..Config::default() };
            assert!(ssh_command(&bad, RemoteCommand::Poweroff, Lang::En).is_err());
        }
    }

    fn shutdown_ack() -> String {
        serde_json::json!({"data": {"status": "scheduled", "platform": "raspberry_pi_4",
            "hardware_power_cut": false,
            "scheduled_for": SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_secs_f64() + 10.0}}).to_string()
    }

    #[test]
    fn poweroff_stops_the_client_before_shutting_down_the_pi() {
        let calls = Arc::new(Mutex::new(Vec::new()));
        let saved = calls.clone();
        let remote = move |_: &Config, cmd| {
            saved.lock().unwrap().push(cmd);
            Ok(if cmd == RemoteCommand::Poweroff { shutdown_ack() } else { String::new() })
        };
        service_action(&Config::default(), Action::Poweroff, &remote, Lang::En).unwrap();
        assert_eq!(*calls.lock().unwrap(), vec![RemoteCommand::Stop, RemoteCommand::Poweroff]);
    }

    #[test]
    fn stop_failure_prevents_poweroff_and_reports_the_error() {
        let remote = |_: &Config, cmd| {
            assert_eq!(cmd, RemoteCommand::Stop);
            Err("SSH failed".into())
        };
        assert_eq!(service_action(&Config::default(), Action::Poweroff, &remote, Lang::En), Err("SSH failed".into()));
    }

    #[test]
    fn service_stop_does_not_poweroff_or_disable_autostart() {
        let remote = |_: &Config, cmd| {
            assert_eq!(cmd, RemoteCommand::Stop);
            Ok(String::new())
        };
        service_action(&Config::default(), Action::Stop, &remote, Lang::En).unwrap();
    }

    #[test]
    fn enable_starts_only_the_robot_service() {
        let remote = |_: &Config, cmd| {
            assert_eq!(cmd, RemoteCommand::Start);
            Ok(String::new())
        };
        service_action(&Config::default(), Action::Enable, &remote, Lang::En).unwrap();
    }

    #[test]
    fn shutdown_permission_failure_is_not_reported_as_success() {
        let remote = |_: &Config, cmd| {
            if cmd == RemoteCommand::Poweroff {
                Err("shutdown-not-authorized-without-password".into())
            } else {
                Ok(String::new())
            }
        };
        assert_eq!(service_action(&Config::default(), Action::Poweroff, &remote, Lang::En), Err("shutdown-not-authorized-without-password".into()));
    }

    #[test]
    fn poweroff_requires_a_recent_explicit_pi_acknowledgement() {
        let good: serde_json::Value = serde_json::from_str(&shutdown_ack()).unwrap();
        let mut bad = vec![String::new(), "{}".into(), "not JSON".into()];
        for (key, value) in [
            ("status", serde_json::json!("done")),
            ("platform", serde_json::json!("ordinary_pc")),
            ("hardware_power_cut", serde_json::json!(true)),
            ("hardware_power_cut", serde_json::Value::Null),
            ("scheduled_for", serde_json::json!(0)),
            ("scheduled_for", serde_json::json!(true)),
            ("scheduled_for", serde_json::json!("tomorrow")),
            ("scheduled_for", serde_json::json!(SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_secs_f64() + 120.0)),
        ] {
            let mut reply = good.clone();
            reply["data"][key] = value;
            bad.push(reply.to_string());
        }
        for output in bad {
            let remote = move |_: &Config, cmd| Ok(if cmd == RemoteCommand::Poweroff {
                output.clone()
            } else { String::new() });
            assert_eq!(service_action(&Config::default(), Action::Poweroff, &remote, Lang::En),
                       Err(t(Lang::En, "robot_err_shutdown_ack")));
        }
    }

    #[test]
    fn shutdown_ack_survives_the_client_stopping_before_poweroff() {
        let path = std::env::temp_dir().join(format!("vpc-robot-shutdown-view-{}.json", std::process::id()));
        let robot = Robot::new(path, Lang::En);
        robot.inner.lock().unwrap().shutdown_requested = true;
        robot.update_status(Ok("inactive".into()), Some(false));
        assert!(robot.view().shutdown_requested);
        robot.update_status(Err("SSH unavailable".into()), None);
        assert!(robot.view().shutdown_requested);
        assert!(robot.view().ssh_error.is_none());
        robot.update_status(Ok("active".into()), Some(true));
        assert!(!robot.view().shutdown_requested);
        assert_eq!(robot.view().service, Service::Active);
    }

    #[test]
    fn project_connection_requires_the_selected_device_id_and_an_online_report() {
        let response = serde_json::json!({"devices": [
            {"id": "another-pi", "online": true},
            {"id": "raspberrypi", "online": false}
        ]});
        assert_eq!(connected_from_response(&response, "raspberrypi"), Some(false));
        assert_eq!(connected_from_response(&response, "another-pi"), Some(true));
        assert_eq!(connected_from_response(&response, "missing"), Some(false));
        assert_eq!(connected_from_response(&serde_json::json!({"detail": "unauthorized"}), "raspberrypi"), None);
    }

    #[test]
    fn robot_settings_round_trip_without_modifying_project_config() {
        let dir = std::env::temp_dir().join(format!("vpc-robot-settings-{}", std::process::id()));
        fs::create_dir_all(&dir).unwrap();
        let project_path = dir.join("config.json");
        fs::write(&project_path, "project settings").unwrap();
        let path = dir.join("robot.json");
        let robot = Robot::new(path.clone(), Lang::En);
        let cfg = Config { host: " custom-pi.local ".into(), port: 2222, ..Config::default() };
        let saved = robot.save(cfg).unwrap();
        assert_eq!(Robot::new(path, Lang::En).view().config, saved.config);
        assert_eq!(saved.config.host, "custom-pi.local");
        assert_eq!(fs::read_to_string(project_path).unwrap(), "project settings");
        let invalid = Config { port: 0, ..Config::default() };
        assert!(robot.save(invalid).is_err());
        assert_eq!(robot.view().config, saved.config);
        fs::remove_dir_all(dir).unwrap();
    }
}
