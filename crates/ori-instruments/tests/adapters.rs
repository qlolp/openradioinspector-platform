//! Synthetic firmware transcripts; no port is enumerated or opened.
use ori_instruments::*;
use std::{
    collections::VecDeque,
    future::Future,
    io,
    pin::Pin,
    sync::{Arc, Mutex},
    task::{Context, Poll},
    time::Duration,
};
use tokio::io::{AsyncRead, AsyncWrite, ReadBuf};

#[derive(Clone)]
struct Step {
    command: String,
    fragments: Vec<(Duration, Vec<u8>)>,
    eof: bool,
}
impl Step {
    fn text(command: &str, body: &str) -> Self {
        Self::bytes(command, format!("{command}\r\n{body}ch> ").into_bytes())
    }
    fn ack(command: &str) -> Self {
        Self::text(command, "")
    }
    fn line(command: &str, body: &str) -> Self {
        Self::bytes(command, format!("{body}\r\n").into_bytes())
    }
    fn bytes(command: &str, bytes: Vec<u8>) -> Self {
        Self {
            command: command.into(),
            fragments: vec![(Duration::ZERO, bytes)],
            eof: false,
        }
    }
    fn binary(command: &str, payload: &[u8]) -> Self {
        let mut wire = format!("{command}\r\n").into_bytes();
        wire.extend_from_slice(payload);
        wire.extend_from_slice(b"ch> ");
        Self::bytes(command, wire)
    }
}
#[derive(Default)]
struct Audit {
    sent: Vec<Vec<u8>>,
    remaining: usize,
}
struct Scripted {
    steps: VecDeque<Step>,
    pending: VecDeque<(Duration, Vec<u8>)>,
    command: Vec<u8>,
    sleep: Option<Pin<Box<tokio::time::Sleep>>>,
    eof: bool,
    audit: Arc<Mutex<Audit>>,
}
impl Scripted {
    fn new(steps: Vec<Step>) -> (Self, Arc<Mutex<Audit>>) {
        let audit = Arc::new(Mutex::new(Audit {
            remaining: steps.len(),
            ..Audit::default()
        }));
        (
            Self {
                steps: steps.into(),
                pending: VecDeque::new(),
                command: Vec::new(),
                sleep: None,
                eof: false,
                audit: audit.clone(),
            },
            audit,
        )
    }
}
impl AsyncRead for Scripted {
    fn poll_read(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        out: &mut ReadBuf<'_>,
    ) -> Poll<io::Result<()>> {
        let this = self.get_mut();
        if let Some((delay, _)) = this.pending.front() {
            if !delay.is_zero() && this.sleep.is_none() {
                this.sleep = Some(Box::pin(tokio::time::sleep(*delay)));
            }
            if let Some(sleep) = &mut this.sleep
                && sleep.as_mut().poll(cx).is_pending()
            {
                return Poll::Pending;
            }
            let (_, mut bytes) = this.pending.pop_front().unwrap();
            let count = bytes.len().min(out.remaining());
            out.put_slice(&bytes[..count]);
            bytes.drain(..count);
            this.sleep = None;
            if !bytes.is_empty() {
                this.pending.push_front((Duration::ZERO, bytes));
            }
            return Poll::Ready(Ok(()));
        }
        if this.eof {
            Poll::Ready(Ok(()))
        } else {
            Poll::Pending
        }
    }
}
impl AsyncWrite for Scripted {
    fn poll_write(
        self: Pin<&mut Self>,
        _: &mut Context<'_>,
        bytes: &[u8],
    ) -> Poll<io::Result<usize>> {
        let this = self.get_mut();
        // Fragment every write: adapters must handle partial transport writes.
        let count = bytes.len().min(3);
        for &byte in &bytes[..count] {
            this.command.push(byte);
            if byte == b'\r' {
                let step = this
                    .steps
                    .pop_front()
                    .ok_or_else(|| io::Error::other("unexpected command"))?;
                let command = std::mem::take(&mut this.command);
                this.audit.lock().unwrap().sent.push(command.clone());
                if command != format!("{}\r", step.command).as_bytes() {
                    return Poll::Ready(Err(io::Error::other(format!(
                        "expected {:?}, got {:?}",
                        step.command, command
                    ))));
                }
                if !this.pending.is_empty() {
                    return Poll::Ready(Err(io::Error::other("unread scripted response")));
                }
                this.pending = step.fragments.into();
                this.eof = step.eof;
                this.audit.lock().unwrap().remaining = this.steps.len();
            }
        }
        Poll::Ready(Ok(count))
    }
    fn poll_flush(self: Pin<&mut Self>, _: &mut Context<'_>) -> Poll<io::Result<()>> {
        Poll::Ready(Ok(()))
    }
    fn poll_shutdown(self: Pin<&mut Self>, _: &mut Context<'_>) -> Poll<io::Result<()>> {
        Poll::Ready(Ok(()))
    }
}
fn receive() -> ReceiveConfig {
    ReceiveConfig {
        start_hz: 100_000_000,
        stop_hz: 101_000_000,
        points: 3,
        rbw_hz: 10_000,
    }
}
fn setup() -> Vec<Step> {
    vec![
        Step::text("info", "tinySA Ultra ZS405\r\n"),
        Step::text(
            "version",
            "tinySA4_v1.4-235-gea71dfd\r\nHW Version:V0.4.5.1\r\n",
        ),
        Step::text("deviceid", "synthetic-only\r\n"),
        Step::ack("output off"),
        Step::ack("mode input"),
        Step::ack("lna off"),
        Step::ack("attenuate auto"),
        Step::ack("rbw 10"),
        Step::ack("calc off"),
    ]
}
fn help() -> Step {
    Step::text(
        "help",
        "commands: output mode lna attenuate rbw calc pause resume capture touch release menu text refresh caloutput sweep scan scanraw zero trace marker trigger repeat spur ultra ext_gain level freq modulation levelchange save recall sd_list sd_read sd_delete selftest sweeptime\r\n",
    )
}
fn safe_off() -> Vec<Step> {
    vec![
        Step::ack("output off"),
        Step::ack("caloutput off"),
        Step::ack("release"),
    ]
}
fn resume() -> Vec<Step> {
    let mut steps = safe_off();
    steps.extend([
        Step::ack("mode input"),
        Step::ack("lna off"),
        Step::ack("attenuate auto"),
        Step::ack("calc off"),
        Step::ack("trigger auto"),
        Step::ack("trace dBm"),
        Step::ack("refresh off"),
    ]);
    steps
}

#[tokio::test]
async fn new_tinysa_connection_requires_the_identity_echo_after_stale_frames() {
    let (mut wire, audit) = Scripted::new(setup());
    wire.pending
        .push_back((Duration::ZERO, b"\r\nch> ".to_vec()));
    let mut adapter = TinySa::new(wire, receive(), IoLimits::default()).unwrap();
    adapter.prepare().await.unwrap();
    assert_drained(&audit);

    let mut steps = setup();
    steps[0]
        .fragments
        .insert(0, (Duration::ZERO, b"\r\ntinySA Shell\r\nch> ".to_vec()));
    let (wire, audit) = Scripted::new(steps);
    let mut adapter = TinySa::new(wire, receive(), IoLimits::default()).unwrap();
    adapter.prepare().await.unwrap();
    assert_drained(&audit);

    let mut steps = setup();
    steps[0]
        .fragments
        .insert(0, (Duration::ZERO, b"88000000 -90 0\r\nch> ".to_vec()));
    let (mut wire, audit) = Scripted::new(steps);
    wire.pending
        .push_back((Duration::ZERO, b"stale payload\r\nch> ".to_vec()));
    let mut adapter = TinySa::new(wire, receive(), IoLimits::default()).unwrap();
    adapter.prepare().await.unwrap();
    assert_drained(&audit);

    let (wire, audit) = Scripted::new(vec![Step::bytes(
        "info",
        b"tinySA Ultra ZS405\r\nch> ".to_vec(),
    )]);
    let mut adapter = TinySa::new(
        wire,
        receive(),
        IoLimits {
            text_timeout: Duration::from_millis(20),
            scan_timeout: Duration::from_millis(30),
            ..IoLimits::default()
        },
    )
    .unwrap();
    assert!(adapter.prepare().await.is_err());
    assert_eq!(sent(&audit), ["info\r"]);
}

#[tokio::test]
async fn receive_adjustment_checks_all_fields_and_switches_ultra_around_frequency_edges() {
    let mut steps = setup();
    steps.push(help());
    steps.extend([
        Step::ack("lna off"),
        Step::ack("ultra on"),
        Step::ack("sweep 5150000000 5200000000 101"),
        Step::ack("repeat 10"),
        Step::ack("sweep 88000000 108000000 101"),
        Step::ack("repeat 1"),
        Step::ack("ultra off"),
    ]);
    let (wire, audit) = Scripted::new(steps);
    let mut adapter = TinySa::new(wire, receive(), IoLimits::default()).unwrap();
    adapter.prepare().await.unwrap();
    let count = sent(&audit).len();
    let configure = |settings, vbw_ratio| {
        TinySaControl::ConfigureReceive(ReceiveAdjustment {
            settings,
            vbw_ratio,
        })
    };
    for invalid in [
        vec![Setting::OutputEnabled(true)],
        vec![
            Setting::StartHz(5_150_000_000),
            Setting::StopHz(5_200_000_000),
        ],
        vec![
            Setting::Lna(true),
            Setting::AttenuationDb(Attenuation::Db(10)),
        ],
    ] {
        assert!(adapter.execute(configure(invalid, None)).await.is_err());
        assert_eq!(sent(&audit).len(), count);
    }
    let status = adapter
        .execute(configure(
            vec![
                Setting::StartHz(5_150_000_000),
                Setting::StopHz(5_200_000_000),
                Setting::Ultra(true),
                Setting::Lna(false),
                Setting::Points(101),
            ],
            Some(VbwRatio::Tenth),
        ))
        .await
        .unwrap();
    assert_eq!(status.settings["ultra"], true);
    assert_eq!(status.settings["repeat"], 10);
    assert_eq!(status.settings["vbw_ratio"], "1/10");
    assert!(!status.settings_readback);
    let status = adapter
        .execute(configure(
            vec![
                Setting::StartHz(88_000_000),
                Setting::StopHz(108_000_000),
                Setting::Ultra(false),
                Setting::Repeat(1),
            ],
            None,
        ))
        .await
        .unwrap();
    assert_eq!(status.settings["ultra"], false);
    assert!(status.settings.get("vbw_ratio").is_none());
    assert_drained(&audit);
}

#[tokio::test]
async fn receiver_scope_confirms_each_point_and_restores_its_original_raster() {
    let steps = vec![
        Step::line("RE1", "20"),
        Step::line("VR", "20VR2504A"),
        Step::line("RN", "20RN09521111"),
        Step::line("VFA", "20"),
        Step::line("ST", "20ST025.00"),
        Step::line("SH", "20SH010.00"),
        Step::line("VFA RF0088.00000 ST100.00 SH000.00 MD0F0", "20"),
        Step::line("SH", "20SH000.00"),
        Step::line("RX", "20RX VFA RF0088.00000 ST100.00 MD0F0 LM1371"),
        Step::line("ZK", "20"),
        Step::line("RX", "20RX VFA RF0088.10000 ST100.00 MD0F0 LM1361"),
        Step::line("RF0088.15000", "20"),
        Step::line("RX", "20RX VFA RF0088.15000 ST100.00 MD0F0 LM1351"),
        Step::line("VFA ST025.00 SH010.00", "20"),
        Step::line("ST", "20ST025.00"),
        Step::line("SH", "20SH010.00"),
        Step::line("EX", "20"),
    ];
    let (wire, audit) = Scripted::new(steps);
    let config = ReceiverConfig {
        frequency_hz: 88_000_000,
        mode: ReceiverMode::Fm,
        profile: ReceiverProfile::MonitorV1,
    };
    let scope = ReceiverScope::new(
        88_000_000,
        88_150_000,
        100_000,
        Duration::from_millis(15),
        true,
    )
    .unwrap();
    let mut receiver = ArDv1::new(wire, config, IoLimits::default())
        .unwrap()
        .with_scope(scope)
        .unwrap();
    assert!(receiver.tune(88_000_000, ReceiverMode::Fm).await.is_err());
    for (index, (hz, command)) in [(88_000_000, "RF"), (88_100_000, "ZK"), (88_150_000, "RF")]
        .into_iter()
        .enumerate()
    {
        let sample = receiver.poll_receiver().await.unwrap();
        assert_eq!(sample.frequency_hz, hz);
        assert_eq!(sample.level_unit, "s_meter_count");
        assert_eq!(sample.metadata["scan_index"], index);
        assert_eq!(sample.metadata["scan_total"], 3);
        assert_eq!(sample.metadata["scan_tune_command"], command);
        assert_eq!(sample.metadata["frequency_source"], "receiver_RX");
    }
    receiver.close().await.unwrap();
    assert_drained(&audit);
}
fn receiver_setup(firmware: &str) -> Vec<Step> {
    vec![
        Step::line("RE1", "20"),
        Step::line("VR", &format!("20VR{firmware}")),
        Step::line("RN", "20RNsynthetic"),
    ]
}
fn receiver() -> ReceiverConfig {
    ReceiverConfig {
        frequency_hz: 145_500_000,
        mode: ReceiverMode::Fm,
        profile: ReceiverProfile::LegacyFmAm,
    }
}
fn sent(audit: &Arc<Mutex<Audit>>) -> Vec<String> {
    audit
        .lock()
        .unwrap()
        .sent
        .iter()
        .map(|b| String::from_utf8(b.clone()).unwrap())
        .collect()
}
fn assert_drained(audit: &Arc<Mutex<Audit>>) {
    assert_eq!(audit.lock().unwrap().remaining, 0);
}

#[tokio::test]
async fn receiver_leaves_remote_mode_after_a_clean_duty_cutoff_during_preparation() {
    for accepted in 0..=2 {
        let mut steps = receiver_setup("2504A");
        steps.truncate(accepted);
        if accepted > 0 {
            steps.push(Step::line("EX", "20"));
        }
        let (wire, audit) = Scripted::new(steps);
        let transcript = audit.clone();
        let mut adapter = ArDv1::new(wire, receiver(), IoLimits::default())
            .unwrap()
            .with_acquisition_window(Arc::new(move || {
                transcript.lock().unwrap().sent.len() < accepted
            }));
        assert!(matches!(
            adapter.prepare().await,
            Err(InstrumentError::AcquisitionWindowClosed)
        ));
        assert!(!adapter.state().restart_required);
        adapter.close().await.unwrap();
        adapter.close().await.unwrap();
        let expected = match accepted {
            0 => vec![],
            1 => vec!["RE1\r", "EX\r"],
            _ => vec!["RE1\r", "VR\r", "EX\r"],
        };
        assert_eq!(sent(&audit), expected);
        assert_drained(&audit);
    }
}

#[tokio::test]
async fn receiver_rejection_identifies_phase_command_and_code_without_private_data() {
    for (rejected, phase, name) in [
        ("RE1", "prepare", "RE1"),
        ("VR", "prepare", "VR"),
        ("RN", "prepare", "RN"),
        ("RF0145.50000", "tune", "RF"),
    ] {
        let mut steps = receiver_setup("2504A");
        steps.extend([
            Step::line("VFA", "20"),
            Step::line("MD0F0", "20"),
            Step::line("RF0145.50000", "20"),
        ]);
        let index = steps
            .iter()
            .position(|step| step.command == rejected)
            .unwrap();
        steps.truncate(index);
        steps.push(Step::line(rejected, "60? private-payload"));
        let (wire, audit) = Scripted::new(steps);
        let mut adapter = ArDv1::new(wire, receiver(), IoLimits::default()).unwrap();
        let error = adapter.poll_receiver().await.unwrap_err().to_string();
        assert_eq!(
            error,
            format!("device rejected command: AR-DV1 {phase} {name}: 60?")
        );
        assert!(adapter.state().restart_required);
        assert!(adapter.poll_receiver().await.is_err());
        adapter.close().await.unwrap();
        assert_eq!(sent(&audit).len(), index + 1);
        assert_drained(&audit);
    }
}

#[tokio::test]
async fn scoped_receiver_reports_only_the_status_of_an_unexpected_acknowledgement() {
    for (reply, code) in [
        ("10", "10"),
        ("20LM1231", "20"),
        ("private-payload", "unexpected acknowledgement"),
    ] {
        let mut steps = receiver_setup("2504A");
        steps.push(Step::line("VFA", reply));
        let (wire, audit) = Scripted::new(steps);
        let scope =
            ReceiverScope::new(88_000_000, 88_100_000, 100_000, Duration::ZERO, false).unwrap();
        let config = ReceiverConfig {
            profile: ReceiverProfile::MonitorV1,
            ..receiver()
        };
        let mut adapter = ArDv1::new(wire, config, IoLimits::default())
            .unwrap()
            .with_scope(scope)
            .unwrap();
        assert_eq!(
            adapter.poll_receiver().await.unwrap_err().to_string(),
            format!("device rejected command: AR-DV1 scan VFA: {code}")
        );
        assert!(adapter.state().restart_required);
        assert_drained(&audit);
    }
}

fn inspection_oracle() -> serde_json::Value {
    serde_json::from_str(include_str!(
        "../../../contracts/fixtures/instruments-inspection-v1.json"
    ))
    .unwrap()
}

#[tokio::test]
async fn inspect_is_query_only_cold_and_does_not_prepare_or_claim_input() {
    let oracle = inspection_oracle();
    let body = oracle["inspection"][0]["help_body"].as_str().unwrap();
    let mut steps = setup()[..3].to_vec();
    steps.push(Step::text("help", body));
    steps.extend_from_slice(&setup()[3..]);
    let (wire, audit) = Scripted::new(steps);
    let mut adapter = TinySa::new(wire, receive(), IoLimits::default()).unwrap();
    let result = adapter.inspect().await.unwrap();
    assert_eq!(result.state.device_mode, DeviceMode::Unknown);
    assert!(!result.state.profile_verified);
    assert!(result.state.control_profile_verified);
    assert_eq!(result.state.settings_source, "unknown");
    assert_eq!(
        result.commands,
        oracle["inspection"][0]["commands"]
            .as_array()
            .unwrap()
            .iter()
            .map(|v| v.as_str().unwrap().to_owned())
            .collect::<Vec<_>>()
    );
    assert_eq!(
        sent(&audit),
        ["info\r", "version\r", "deviceid\r", "help\r"]
    );
    let count = sent(&audit).len();
    assert!(matches!(
        adapter
            .acquire_raw(RawScanConfig {
                start_hz: 100_000_000,
                stop_hz: 101_000_000,
                points: 3
            })
            .await,
        Err(InstrumentError::UnsafeState(_))
    ));
    adapter.inspect().await.unwrap();
    assert_eq!(sent(&audit).len(), count);
    adapter.prepare().await.unwrap();
    assert_eq!(adapter.state().device_mode, DeviceMode::Input);
    assert!(adapter.state().profile_verified && adapter.state().control_profile_verified);
    assert_eq!(sent(&audit).len(), 10);
    assert_drained(&audit);
}

#[tokio::test]
async fn prepared_inspect_matches_actual_python_help_regex_and_cache() {
    for case in inspection_oracle()["inspection"].as_array().unwrap() {
        let mut steps = setup();
        steps.push(Step::text("help", case["help_body"].as_str().unwrap()));
        let (wire, audit) = Scripted::new(steps);
        let mut adapter = TinySa::new(wire, receive(), IoLimits::default()).unwrap();
        adapter.prepare().await.unwrap();
        assert!(!adapter.state().control_profile_verified);
        let result = adapter.inspect().await.unwrap();
        assert!(result.state.profile_verified && result.state.control_profile_verified);
        assert_eq!(result.state.device_mode, DeviceMode::Input);
        assert_eq!(result.state.settings_source, "command_acknowledged");
        assert_eq!(
            result.commands,
            case["commands"]
                .as_array()
                .unwrap()
                .iter()
                .map(|v| v.as_str().unwrap().to_owned())
                .collect::<Vec<_>>(),
            "{}",
            case["name"]
        );
        assert_eq!(&sent(&audit)[9..], ["help\r"]);
        adapter.inspect().await.unwrap();
        assert_eq!(sent(&audit).len(), 10);
        if result.commands.is_empty() {
            assert!(matches!(
                adapter.read_rbw().await,
                Err(InstrumentError::UnsupportedCommand(_))
            ));
        }
        assert_drained(&audit);
    }
}

#[tokio::test]
async fn warm_and_cached_inspect_preserve_unknown_and_output_without_safe_off_surrogates() {
    let mut steps = setup();
    steps.push(help());
    steps.push(Step::ack("pause"));
    steps.extend(safe_off());
    steps.extend([
        Step::ack("output off"),
        Step::ack("mode output"),
        Step::ack("output off"),
        Step::ack("freq 30000000"),
    ]);
    let (wire, audit) = Scripted::new(steps);
    let mut adapter = TinySa::new(wire, receive(), IoLimits::default()).unwrap();
    adapter.prepare().await.unwrap();
    adapter.invalidate_device_knowledge();
    let result = adapter.inspect().await.unwrap();
    assert_eq!(result.state.device_mode, DeviceMode::Unknown);
    assert_eq!(result.state.settings_source, "unknown");
    assert_eq!(sent(&audit).len(), 10);
    adapter.execute(TinySaControl::EnterLab).await.unwrap();
    adapter
        .execute(TinySaControl::Set(Setting::OutputHz(30_000_000)))
        .await
        .unwrap();
    assert_eq!(adapter.state().device_mode, DeviceMode::Output);
    let count = sent(&audit).len();
    assert_eq!(
        adapter.inspect().await.unwrap().state.device_mode,
        DeviceMode::Output
    );
    assert_eq!(sent(&audit).len(), count);
    adapter.invalidate_device_knowledge();
    assert_eq!(
        adapter.inspect().await.unwrap().state.device_mode,
        DeviceMode::Unknown
    );
    assert_eq!(sent(&audit).len(), count);
    assert!(matches!(
        adapter
            .acquire_raw(RawScanConfig {
                start_hz: 100_000_000,
                stop_hz: 101_000_000,
                points: 3
            })
            .await,
        Err(InstrumentError::UnsafeState(_))
    ));
    assert_drained(&audit);
}

#[tokio::test]
async fn inspect_malformed_identity_or_help_taints_without_retry_or_setup() {
    for (command, bytes) in [
        ("version", b"version\r\nother-firmware\r\nch> ".to_vec()),
        ("help", b"help\r\n\xff\r\nch> ".to_vec()),
        ("help", b"help\r\nbody\r\nch> wrong\r\nch> ".to_vec()),
        ("help", b"help\r\ntruncated".to_vec()),
    ] {
        let mut steps = setup()[..3].to_vec();
        if command == "version" {
            steps[1] = Step::bytes(command, bytes);
        } else {
            let mut step = Step::bytes(command, bytes);
            step.eof = true;
            steps.push(step);
        }
        let (wire, audit) = Scripted::new(steps);
        let mut adapter = TinySa::new(wire, receive(), IoLimits::default()).unwrap();
        assert!(adapter.inspect().await.is_err());
        assert!(adapter.state().restart_required);
        assert_eq!(adapter.state().device_mode, DeviceMode::Unknown);
        assert!(!adapter.state().profile_verified && !adapter.state().control_profile_verified);
        let count = sent(&audit).len();
        assert!(matches!(
            adapter.inspect().await,
            Err(InstrumentError::Tainted)
        ));
        assert!(matches!(
            adapter.prepare().await,
            Err(InstrumentError::Tainted)
        ));
        assert_eq!(sent(&audit).len(), count);
        assert!(
            sent(&audit)
                .iter()
                .all(|c| ["info\r", "version\r", "deviceid\r", "help\r"].contains(&c.as_str()))
        );
    }
}

#[tokio::test(start_paused = true)]
async fn inspect_actor_rechecks_queued_policy_and_keeps_cached_reads_immediate() {
    use std::sync::atomic::{AtomicBool, Ordering};
    let mut steps = setup();
    steps[0].fragments[0].0 = Duration::from_secs(1);
    let (wire, audit) = Scripted::new(steps);
    let actor = TinySaActor::spawn(
        TinySa::new(wire, receive(), IoLimits::default()).unwrap(),
        2,
    )
    .unwrap();
    let first = actor.enqueue(TinySaRequest::Prepare).unwrap();
    tokio::task::yield_now().await;
    let allowed = Arc::new(AtomicBool::new(true));
    let check = allowed.clone();
    let query = actor
        .enqueue_guarded(TinySaRequest::Inspect, move || {
            if check.load(Ordering::SeqCst) {
                Ok(())
            } else {
                Err(InstrumentError::PolicyDenied)
            }
        })
        .unwrap();
    allowed.store(false, Ordering::SeqCst);
    let before = tokio::time::Instant::now();
    assert_eq!(actor.state().device_mode, DeviceMode::Unknown);
    assert_eq!(before.elapsed(), Duration::ZERO);
    assert!(matches!(first.result().await.unwrap(), TinySaReply::Ready));
    assert!(matches!(
        query.result().await,
        Err(InstrumentError::PolicyDenied)
    ));
    assert_eq!(sent(&audit).len(), 9);
    assert!(!actor.state().control_profile_verified);
    assert!(matches!(
        actor
            .enqueue(TinySaRequest::State)
            .unwrap()
            .result()
            .await
            .unwrap(),
        TinySaReply::State(_)
    ));
    assert_drained(&audit);
}

#[tokio::test(start_paused = true)]
async fn dropped_help_query_taints_and_inspection_reply_is_typed() {
    let mut steps = setup();
    let mut delayed_help = help();
    delayed_help.fragments[0].0 = Duration::from_secs(10);
    steps.push(delayed_help);
    let (wire, audit) = Scripted::new(steps);
    let mut adapter = TinySa::new(wire, receive(), IoLimits::default()).unwrap();
    adapter.prepare().await.unwrap();
    assert!(
        tokio::time::timeout(Duration::from_millis(1), adapter.inspect())
            .await
            .is_err()
    );
    assert!(adapter.state().restart_required && !adapter.state().control_profile_verified);
    let count = sent(&audit).len();
    assert!(matches!(
        adapter.inspect().await,
        Err(InstrumentError::Tainted)
    ));
    assert_eq!(sent(&audit).len(), count);
    let mut steps = setup();
    steps.push(help());
    let (wire, _) = Scripted::new(steps);
    let actor = TinySaActor::spawn(
        TinySa::new(wire, receive(), IoLimits::default()).unwrap(),
        1,
    )
    .unwrap();
    actor
        .enqueue(TinySaRequest::Prepare)
        .unwrap()
        .result()
        .await
        .unwrap();
    match actor
        .enqueue(TinySaRequest::Inspect)
        .unwrap()
        .result()
        .await
        .unwrap()
    {
        TinySaReply::Inspection(value) => assert!(value.state.control_profile_verified),
        other => panic!("wrong inspect reply: {other:?}"),
    }
}

#[tokio::test]
async fn fresh_native_monitoring_projection_matches_actual_python_metadata_commands_and_bits() {
    let oracle = inspection_oracle();
    let mut evidence = Vec::new();
    for case in oracle["sweeps"].as_array().unwrap() {
        let mut steps = setup();
        let rbw = case["rbw_hz"].as_u64().unwrap();
        steps[7] = Step::ack(&format!("rbw {}", rbw / 1000));
        let inspected = case["inspected"].as_bool().unwrap();
        if inspected {
            steps.push(Step::text(
                "help",
                oracle["inspection"][0]["help_body"].as_str().unwrap(),
            ));
        }
        if case["name"] == "explicit-trace-dbm" {
            steps.push(Step::ack("trace dBm"));
        }
        steps.push(Step::text(
            "scan 100M 101M 3 3",
            case["scan_body"].as_str().unwrap(),
        ));
        let (wire, audit) = Scripted::new(steps);
        let mut adapter = TinySa::new(
            wire,
            ReceiveConfig {
                rbw_hz: u32::try_from(rbw).unwrap(),
                ..receive()
            },
            IoLimits::default(),
        )
        .unwrap();
        adapter.prepare().await.unwrap();
        if inspected {
            adapter.inspect().await.unwrap();
        }
        if case["name"] == "explicit-trace-dbm" {
            adapter
                .execute(TinySaControl::Set(Setting::TraceUnit(TraceUnit::Dbm)))
                .await
                .unwrap();
        }
        let sample = adapter.poll_spectrum().await.unwrap();
        let state = adapter.state();
        let context = inspected.then(|| TinySaProvenanceContext {
            connection_id: "0123456789abcdef0123456789abcdef".into(),
            revision: case["sweep"]["settings"]["instrument"]["revision"]
                .as_u64()
                .unwrap(),
        });
        let mapped = legacy_monitoring_settings(&sample, &state, context.as_ref()).unwrap();
        assert_eq!(mapped, case["sweep"]["settings"], "{}", case["name"]);
        assert_eq!(
            sample.frequencies_hz,
            case["sweep"]["frequencies_hz"]
                .as_array()
                .unwrap()
                .iter()
                .map(|v| v.as_u64().unwrap())
                .collect::<Vec<_>>()
        );
        assert_eq!(
            sample
                .levels
                .iter()
                .map(|v| format!("{:016x}", v.to_bits()))
                .collect::<Vec<_>>(),
            case["level_bits"]
                .as_array()
                .unwrap()
                .iter()
                .map(|v| v.as_str().unwrap().to_owned())
                .collect::<Vec<_>>()
        );
        let first_peak = (1..sample.levels.len()).fold(0, |best, index| {
            if sample.levels[index] > sample.levels[best] {
                index
            } else {
                best
            }
        });
        assert_eq!(
            first_peak,
            case["first_peak_index"].as_u64().unwrap() as usize
        );
        assert_eq!(
            sample.frequencies_hz[first_peak],
            case["peak_frequency_hz"].as_u64().unwrap()
        );
        assert_eq!(
            format!("{:016x}", sample.levels[first_peak].to_bits()),
            case["peak_level_bits"]
        );
        assert_eq!(sample.level_unit, case["sweep"]["level_unit"]);
        assert_eq!(
            sent(&audit)
                .iter()
                .map(|s| s.trim_end_matches('\r').to_owned())
                .collect::<Vec<_>>(),
            case["commands"]
                .as_array()
                .unwrap()
                .iter()
                .map(|v| v.as_str().unwrap().to_owned())
                .collect::<Vec<_>>()
        );
        assert!(sample.interval.started_at <= sample.interval.ended_at);
        assert_drained(&audit);
        evidence.push(serde_json::json!({"name":case["name"],"frequencies_hz":sample.frequencies_hz,"levels":sample.levels,"level_unit":sample.level_unit,"settings":mapped,"operation_interval":sample.interval}));
    }
    if let Some(path) = std::env::var_os("ORI_INSPECTION_EVIDENCE") {
        std::fs::write(path, serde_json::to_vec(&evidence).unwrap()).unwrap();
    }
}

#[tokio::test]
async fn monitoring_projection_refuses_unproved_state_context_and_unmapped_source_metadata() {
    let mut steps = setup();
    steps.push(Step::text(
        "scan 100M 101M 3 3",
        "100000000 -0.0 0\r\n100500000 0.0 0\r\n101000000 -1 0\r\n",
    ));
    let (wire, _) = Scripted::new(steps);
    let mut adapter = TinySa::new(wire, receive(), IoLimits::default()).unwrap();
    let sample = adapter.poll_spectrum().await.unwrap();
    let state = adapter.state();
    assert!(legacy_monitoring_settings(&sample, &state, None).is_ok());
    for mode in [DeviceMode::Unknown, DeviceMode::Output] {
        let mut bad = state.clone();
        bad.device_mode = mode;
        assert!(legacy_monitoring_settings(&sample, &bad, None).is_err());
    }
    let mut bad = state.clone();
    bad.settings_source = "unknown".into();
    assert!(legacy_monitoring_settings(&sample, &bad, None).is_err());
    let mut bad = state.clone();
    bad.restart_required = true;
    assert!(legacy_monitoring_settings(&sample, &bad, None).is_err());
    let mut bad = state.clone();
    bad.control_mode = ControlMode::Lab;
    assert!(legacy_monitoring_settings(&sample, &bad, None).is_err());
    let mut bad = state.clone();
    bad.settings["rbw_hz"] = serde_json::json!(30000);
    assert!(legacy_monitoring_settings(&sample, &bad, None).is_err());
    for kind in [SpectrumKind::ProcessedTrace, SpectrumKind::ZeroSpan] {
        let mut bad = sample.clone();
        bad.kind = kind;
        assert!(legacy_monitoring_settings(&bad, &state, None).is_err());
    }
    let mut bad = sample.clone();
    bad.level_unit = "original-raw".into();
    assert!(legacy_monitoring_settings(&bad, &state, None).is_err());
    let mut bad = sample.clone();
    bad.settings["unknown-nonvolatile-extension"] = serde_json::json!(1);
    assert!(legacy_monitoring_settings(&bad, &state, None).is_err());
    let mut bad = sample.clone();
    bad.levels[0] = f64::NAN;
    assert!(legacy_monitoring_settings(&bad, &state, None).is_err());
    let context = TinySaProvenanceContext {
        connection_id: "live-worker".into(),
        revision: 0,
    };
    assert!(legacy_monitoring_settings(&sample, &state, Some(&context)).is_err());
}

#[tokio::test]
async fn tinysa_golden_receive_keeps_integer_hz_f64_and_ack_provenance() {
    let mut steps = setup();
    steps.push(Step::text(
        "scan 100M 101M 3 3",
        "100000000 -90 0\r\n100500000 -42.50000000000001 0\r\n101000000 -80 0\r\n",
    ));
    let (wire, audit) = Scripted::new(steps);
    let mut adapter = TinySa::new(wire, receive(), IoLimits::default()).unwrap();
    let sample = adapter.poll_spectrum().await.unwrap();
    assert_eq!(
        sample.frequencies_hz,
        [100_000_000, 100_500_000, 101_000_000]
    );
    assert_eq!(sample.levels, [-90.0, -42.50000000000001, -80.0]);
    assert_eq!(sample.level_unit, "dBm");
    assert_eq!(sample.settings["settings_source"], "command_acknowledged");
    assert_eq!(sample.settings["rbw_applied_state"], "unknown");
    assert_eq!(sample.settings["settings_readback"], false);
    assert_eq!(sample.settings["generator_output_readback"], false);
    assert_eq!(sample.settings["hardware_validation"], "not_run");
    assert!(sample.interval.started_at <= sample.interval.ended_at);
    let encoded = serde_json::to_string(&sample).unwrap();
    let restored: SpectrumSample = serde_json::from_str(&encoded).unwrap();
    assert_eq!(sample.levels[1].to_bits(), restored.levels[1].to_bits());
    assert_eq!(adapter.state().device_mode, DeviceMode::Input);
    assert_eq!(
        sent(&audit),
        [
            "info\r",
            "version\r",
            "deviceid\r",
            "output off\r",
            "mode input\r",
            "lna off\r",
            "attenuate auto\r",
            "rbw 10\r",
            "calc off\r",
            "scan 100M 101M 3 3\r"
        ]
    );
    assert_drained(&audit);
}

#[tokio::test]
async fn unsupported_identity_never_sends_setup_and_connection_cannot_retry() {
    let (wire, audit) = Scripted::new(vec![
        Step::text("info", "tinySA Ultra+ ZS407\r\n"),
        Step::text("version", "tinySA4_v1.4-235-gea71dfd\r\n"),
        Step::text("deviceid", "synthetic\r\n"),
    ]);
    let mut adapter = TinySa::new(wire, receive(), IoLimits::default()).unwrap();
    assert!(matches!(
        adapter.prepare().await,
        Err(InstrumentError::UnsupportedProfile(_))
    ));
    assert!(matches!(
        adapter.prepare().await,
        Err(InstrumentError::Tainted)
    ));
    assert_eq!(sent(&audit).len(), 3);
    assert_eq!(adapter.state().device_mode, DeviceMode::Unknown);
}

#[test]
fn invalid_receive_and_receiver_requests_are_rejected_before_io() {
    for config in [
        ReceiveConfig {
            rbw_hz: 20_000,
            ..receive()
        },
        ReceiveConfig {
            stop_hz: 800_000_001,
            ..receive()
        },
        ReceiveConfig {
            points: 291,
            ..receive()
        },
        ReceiveConfig {
            start_hz: 101_000_000,
            ..receive()
        },
    ] {
        let (wire, audit) = Scripted::new(vec![]);
        assert!(TinySa::new(wire, config, IoLimits::default()).is_err());
        assert!(sent(&audit).is_empty());
    }
    assert!("TETRA".parse::<ReceiverMode>().is_err());
    let (wire, audit) = Scripted::new(vec![]);
    assert!(
        ArDv1::new(
            wire,
            ReceiverConfig {
                mode: ReceiverMode::Dmr,
                ..receiver()
            },
            IoLimits::default()
        )
        .is_err()
    );
    assert!(sent(&audit).is_empty());
}

// Synthetic text with the byte counts seen in the Windows qualification runs.
// A matching length alone cannot establish whether the last fragment was lost.
fn split_scan(points: u32, tail_delay: Duration) -> (ReceiveConfig, Step) {
    let config = ReceiveConfig {
        start_hz: 123_450_000,
        stop_hz: 123_450_000 + u64::from(points - 1) * 10_000,
        points,
        rbw_hz: 10_000,
    };
    let command = format!("scan 123450k {}k {points} 3", config.stop_hz / 1000);
    let echo = format!("{command}\r\n").into_bytes();
    let mut body = Vec::new();
    for i in 0..points {
        let row = format!("{} -91 0", config.start_hz + u64::from(i) * 10_000);
        body.extend_from_slice(format!("{row:<36}\r\n").as_bytes());
    }
    body.extend_from_slice(b"ch> ");
    let full = match points {
        106 => 4060,
        111 => 4250,
        112 => 4288,
        _ => unreachable!(),
    };
    assert_eq!(echo.len() + body.len(), full);
    let tail = body.split_off(body.len() - 128);
    let step = Step {
        command,
        fragments: vec![
            (Duration::ZERO, echo),
            (Duration::from_millis(360), body),
            (tail_delay, tail),
        ],
        eof: false,
    };
    (config, step)
}

#[tokio::test(start_paused = true)]
async fn split_scan_accepts_complete_delayed_tail_inside_deadline() {
    for points in [106, 111, 112] {
        let (config, step) = split_scan(points, Duration::from_secs(28));
        let mut steps = setup();
        steps.push(step);
        let (wire, audit) = Scripted::new(steps);
        let mut adapter = TinySa::new(wire, config, IoLimits::default()).unwrap();
        let result = adapter.poll_spectrum().await.unwrap();
        assert_eq!(result.levels, vec![-91.0; points as usize]);
        assert_eq!(
            result.frequencies_hz,
            (config.start_hz..=config.stop_hz)
                .step_by(10_000)
                .collect::<Vec<_>>()
        );
        assert!(!adapter.state().restart_required);
        assert_drained(&audit);
    }
}

#[tokio::test(start_paused = true)]
async fn split_scan_rejects_late_tail_and_requires_reconnect() {
    for points in [106, 111, 112] {
        let (config, step) = split_scan(points, Duration::from_secs(91));
        let mut steps = setup();
        steps.push(step);
        let (wire, audit) = Scripted::new(steps);
        let mut adapter = TinySa::new(wire, config, IoLimits::default()).unwrap();
        adapter.prepare().await.unwrap();
        let before = tokio::time::Instant::now();
        assert!(matches!(
            adapter.poll_spectrum().await,
            Err(InstrumentError::Timeout)
        ));
        assert!(before.elapsed() >= Duration::from_secs(90));
        assert!(before.elapsed() < Duration::from_millis(90_360));
        assert!(adapter.state().restart_required);
        let commands = sent(&audit);
        tokio::time::advance(Duration::from_secs(2)).await;
        assert!(matches!(
            adapter.poll_spectrum().await,
            Err(InstrumentError::Tainted)
        ));
        assert_eq!(sent(&audit), commands);
        assert_drained(&audit);
    }
}

#[tokio::test(start_paused = true)]
async fn split_scan_cancel_cannot_publish_partial_frame_or_reuse_connection() {
    let (config, step) = split_scan(112, Duration::from_secs(29));
    let mut steps = setup();
    steps.push(step);
    let (wire, audit) = Scripted::new(steps);
    let mut adapter = TinySa::new(wire, config, IoLimits::default()).unwrap();
    adapter.prepare().await.unwrap();
    let cancel = adapter.cancellation_handle();
    let (result, ()) = tokio::join!(adapter.poll_spectrum(), async {
        tokio::time::sleep(Duration::from_secs(28)).await;
        cancel.cancel();
    });
    assert!(matches!(result, Err(InstrumentError::Cancelled)));
    assert!(adapter.state().restart_required);
    let commands = sent(&audit);
    assert!(matches!(
        adapter.poll_spectrum().await,
        Err(InstrumentError::Tainted)
    ));
    assert_eq!(sent(&audit), commands);
    assert_drained(&audit);
}

#[tokio::test(start_paused = true)]
async fn prompt_fragments_and_silent_measurement_gap_are_not_terminators() {
    let mut steps = setup();
    steps.push(Step {
        command: "scan 100M 101M 3 3".into(),
        fragments: vec![
            (Duration::ZERO, b"scan 100M 101M 3 3\r\n".to_vec()),
            (
                Duration::from_secs(2),
                b"100000000 -90 0\r\n100500000 -80 0\r\n101000000 -70 0\r\nc".to_vec(),
            ),
            (Duration::from_secs(1), b"h> ".to_vec()),
        ],
        eof: false,
    });
    let (wire, _) = Scripted::new(steps);
    let mut adapter = TinySa::new(wire, receive(), IoLimits::default()).unwrap();
    assert_eq!(
        adapter.poll_spectrum().await.unwrap().levels,
        [-90.0, -80.0, -70.0]
    );
}

#[tokio::test]
async fn malformed_text_frames_and_scans_taint_without_followup() {
    for bytes in [
        b"info\r\ntinySA Ultra ZS405\r\nch> ch> ".to_vec(),
        b"info\r\n\xff\r\nch> ".to_vec(),
        vec![b'x'; 1025],
    ] {
        let (wire, audit) = Scripted::new(vec![Step::bytes("info", bytes)]);
        let mut adapter = TinySa::new(
            wire,
            receive(),
            IoLimits {
                max_text_bytes: 1024,
                ..IoLimits::default()
            },
        )
        .unwrap();
        assert!(adapter.prepare().await.is_err());
        assert!(adapter.state().restart_required);
        assert!(matches!(
            adapter.prepare().await,
            Err(InstrumentError::Tainted)
        ));
        assert_eq!(sent(&audit).len(), 1);
    }
    for body in [
        "100000000 -90\r\n101000000 -80\r\n",
        "100000001 -90\r\n100500000 -80\r\n101000000 -70\r\n",
        "100000000 -90\r\n100500000 NaN\r\n101000000 -70\r\n",
        "100000000 -90dBmdBm\r\n100500000 -80\r\n101000000 -70\r\n",
    ] {
        let mut steps = setup();
        steps.push(Step::text("scan 100M 101M 3 3", body));
        let (wire, _) = Scripted::new(steps);
        let mut adapter = TinySa::new(wire, receive(), IoLimits::default()).unwrap();
        assert!(adapter.poll_spectrum().await.is_err());
        assert!(adapter.state().restart_required);
    }
}

#[tokio::test(start_paused = true)]
async fn timed_out_or_dropped_exchange_cannot_consume_late_ack() {
    let slow = Step {
        command: "info".into(),
        fragments: vec![(
            Duration::from_secs(20),
            b"tinySA Ultra ZS405\r\nch> ".to_vec(),
        )],
        eof: false,
    };
    let (wire, audit) = Scripted::new(vec![slow.clone()]);
    let mut adapter = TinySa::new(
        wire,
        receive(),
        IoLimits {
            text_timeout: Duration::from_millis(10),
            ..IoLimits::default()
        },
    )
    .unwrap();
    assert!(matches!(
        adapter.prepare().await,
        Err(InstrumentError::Timeout)
    ));
    assert!(matches!(
        adapter.prepare().await,
        Err(InstrumentError::Tainted)
    ));
    assert_eq!(sent(&audit), ["info\r"]);
    let (wire, audit) = Scripted::new(vec![slow]);
    let mut adapter = TinySa::new(wire, receive(), IoLimits::default()).unwrap();
    assert!(
        tokio::time::timeout(Duration::from_millis(10), adapter.prepare())
            .await
            .is_err()
    );
    assert!(adapter.state().restart_required);
    assert!(matches!(
        adapter.prepare().await,
        Err(InstrumentError::Tainted)
    ));
    assert_eq!(sent(&audit), ["info\r"]);
}

#[tokio::test]
async fn raw_binary_uses_exact_echo_length_little_endian_and_open_grid() {
    let mut steps = setup();
    steps.push(help());
    steps.push(Step::text("zero", "usage: zero {level}\r\n174dBm\r\n"));
    steps.push(Step::binary(
        "scanraw 100000000 101000000 3 0",
        b"{x\x80\x0ax\x00\x0bx\x80\x0b}",
    ));
    let (wire, audit) = Scripted::new(steps);
    let mut adapter = TinySa::new(wire, receive(), IoLimits::default()).unwrap();
    adapter.prepare().await.unwrap();
    let sample = adapter
        .acquire_raw(RawScanConfig {
            start_hz: 100_000_000,
            stop_hz: 101_000_000,
            points: 3,
        })
        .await
        .unwrap();
    assert_eq!(
        sample.frequencies_hz,
        [100_000_000, 100_333_333, 100_666_666]
    );
    assert_eq!(sample.levels, [-90.0, -86.0, -82.0]);
    assert_eq!(sample.wire, b"{x\x80\x0ax\x00\x0bx\x80\x0b}");
    assert_eq!(sample.zero_db, 174);
    assert_eq!(sample.settings["stop_is_inclusive"], false);
    assert_drained(&audit);
}

#[tokio::test]
async fn rf_off_preserves_output_and_unknown_modes_until_explicit_resume() {
    let mut steps = setup();
    steps.push(help());
    steps.push(Step::ack("pause"));
    steps.extend(safe_off());
    steps.extend([
        Step::ack("output off"),
        Step::ack("mode output"),
        Step::ack("output off"),
        Step::ack("freq 30000000"),
    ]);
    steps.extend(safe_off());
    steps.extend(resume());
    steps.push(Step::text("zero", "zero {level}\r\n174dBm\r\n"));
    steps.push(Step::binary(
        "scanraw 100000000 101000000 3 0",
        b"{x\0\x10x\0\x10x\0\x10}",
    ));
    let (wire, audit) = Scripted::new(steps);
    let mut adapter = TinySa::new(wire, receive(), IoLimits::default()).unwrap();
    adapter.prepare().await.unwrap();
    adapter.execute(TinySaControl::EnterLab).await.unwrap();
    adapter
        .execute(TinySaControl::Set(Setting::OutputHz(30_000_000)))
        .await
        .unwrap();
    adapter.execute(TinySaControl::OutputOff).await.unwrap();
    assert_eq!(adapter.state().device_mode, DeviceMode::Output);
    let count = sent(&audit).len();
    let raw = RawScanConfig {
        start_hz: 100_000_000,
        stop_hz: 101_000_000,
        points: 3,
    };
    assert!(matches!(
        adapter.acquire_raw(raw).await,
        Err(InstrumentError::UnsafeState(_))
    ));
    assert!(matches!(
        adapter
            .acquire_raw(RawScanConfig {
                stop_hz: 100_000_000,
                ..raw
            })
            .await,
        Err(InstrumentError::UnsafeState(_))
    ));
    assert_eq!(sent(&audit).len(), count);
    adapter
        .execute(TinySaControl::ResumeMonitoring)
        .await
        .unwrap();
    assert_eq!(adapter.state().device_mode, DeviceMode::Input);
    assert!(adapter.acquire_raw(raw).await.is_ok());
    assert_drained(&audit);
}

#[tokio::test]
async fn menu_recall_selftest_invalidate_mode_and_failed_transition_taints() {
    for (control, mut commands) in [
        (
            TinySaControl::Touch { x: 1, y: 2 },
            vec![Step::ack("touch 1 2")],
        ),
        (
            TinySaControl::LoadPreset {
                slot: 0,
                confirmed: true,
            },
            vec![Step::ack("recall 0")],
        ),
        (
            TinySaControl::SelfTest {
                test: 1,
                confirmed: true,
            },
            {
                let mut s = safe_off();
                s.push(Step::ack("selftest 1"));
                s
            },
        ),
    ] {
        let mut steps = setup();
        steps.push(help());
        steps.push(Step::ack("pause"));
        steps.extend(safe_off());
        steps.append(&mut commands);
        steps.extend(safe_off());
        let (wire, audit) = Scripted::new(steps);
        let mut adapter = TinySa::new(wire, receive(), IoLimits::default()).unwrap();
        adapter.prepare().await.unwrap();
        adapter.execute(TinySaControl::EnterLab).await.unwrap();
        adapter.execute(control).await.unwrap();
        adapter.execute(TinySaControl::OutputOff).await.unwrap();
        assert_eq!(adapter.state().device_mode, DeviceMode::Unknown);
        let count = sent(&audit).len();
        assert!(matches!(
            adapter.poll_spectrum().await,
            Err(InstrumentError::UnsafeState(_))
        ));
        assert_eq!(sent(&audit).len(), count);
    }
    let mut steps = setup();
    steps.push(help());
    steps.push(Step::ack("pause"));
    steps.extend(safe_off());
    steps.extend(safe_off());
    steps.push(Step::text("mode input", "ERROR invalid\r\n"));
    let (wire, _) = Scripted::new(steps);
    let mut adapter = TinySa::new(wire, receive(), IoLimits::default()).unwrap();
    adapter.prepare().await.unwrap();
    adapter.execute(TinySaControl::EnterLab).await.unwrap();
    assert!(
        adapter
            .execute(TinySaControl::ResumeMonitoring)
            .await
            .is_err()
    );
    assert!(adapter.state().restart_required);
    assert_eq!(adapter.state().device_mode, DeviceMode::Unknown);
}

#[tokio::test]
async fn binary_prompt_payload_is_not_text_and_truncation_taints() {
    let mut steps = setup();
    steps.push(help());
    let pixels = vec![b'c'; 480 * 320 * 2];
    let mut expected = pixels.clone();
    expected[100..104].copy_from_slice(b"ch> ");
    let mut step = Step::binary("capture", &expected);
    step.fragments[0].1.shrink_to_fit();
    steps.push(step);
    let (wire, _) = Scripted::new(steps);
    let mut adapter = TinySa::new(wire, receive(), IoLimits::default()).unwrap();
    adapter.prepare().await.unwrap();
    let image = adapter.capture_screen().await.unwrap();
    assert_eq!(image, expected);
    let mut steps = setup();
    steps.push(help());
    let mut bad = Step::bytes("capture", b"capture\r\n123".to_vec());
    bad.eof = true;
    steps.push(bad);
    let (wire, _) = Scripted::new(steps);
    let mut adapter = TinySa::new(wire, receive(), IoLimits::default()).unwrap();
    adapter.prepare().await.unwrap();
    assert!(adapter.capture_screen().await.is_err());
    assert!(adapter.state().restart_required);
}

#[test]
fn scanraw_decoder_preserves_firmware_f32_grid_and_rejects_partial_frames() {
    let (hz, levels) =
        decode_scanraw(b"{x\x80\x0ax\x00\x0bx\x80\x0bx\x00\x0c}", 100, 111, 4, 174).unwrap();
    assert_eq!(hz, [100, 102, 104, 106]);
    assert_eq!(levels, [-90.0, -86.0, -82.0, -78.0]);
    assert_eq!(
        decode_scanraw(b"{x\0\x10}", 100, 100, 1, 128).unwrap(),
        (vec![100], vec![0.0])
    );
    assert!(decode_scanraw(b"{x\0\0}", 100, 200, 2, 174).is_err());
    assert!(decode_scanraw(b"{q\0\0x\0\0}", 100, 200, 2, 174).is_err());
}

#[tokio::test]
async fn ardv1_tune_and_lm_preserve_exact_commands_raw_count_and_no_readback() {
    let mut steps = receiver_setup("1805A");
    steps.extend([
        Step::line("VFA", "20"),
        Step::line("MD0F0", "20"),
        Step::line("RF0433.07500", "20"),
        Step::line("LM", "20LM0551"),
        Step::line("EX", "20"),
    ]);
    let (wire, audit) = Scripted::new(steps);
    let mut adapter = ArDv1::new(wire, receiver(), IoLimits::default()).unwrap();
    adapter.tune(433_075_000, ReceiverMode::Fm).await.unwrap();
    let sample = adapter.poll_receiver().await.unwrap();
    assert_eq!(sample.frequency_hz, 433_075_000);
    assert_eq!(sample.mode, ReceiverMode::Fm);
    assert_eq!(sample.level, 55);
    assert_eq!(sample.level_unit, "s_meter_count");
    assert_eq!(sample.raw_squelch_status, 1);
    assert!(sample.squelch_open);
    assert!(sample.decoded_mode.is_none());
    assert_eq!(sample.metadata["frequency_readback"], false);
    adapter.close().await.unwrap();
    assert_eq!(
        sent(&audit),
        [
            "RE1\r",
            "VR\r",
            "RN\r",
            "VFA\r",
            "MD0F0\r",
            "RF0433.07500\r",
            "LM\r",
            "EX\r"
        ]
    );
    assert_drained(&audit);
}

#[tokio::test]
async fn ardv1_auto_profile_requires_firmware_and_retains_decoder_evidence() {
    let config = ReceiverConfig {
        profile: ReceiverProfile::MonitorV1,
        mode: ReceiverMode::Auto,
        ..receiver()
    };
    let mut steps = receiver_setup("2504A");
    steps.extend([
        Step::line("VFA", "10"),
        Step::line("MD000", "20"),
        Step::line("RF0145.50000", "20"),
        Step::line("LM", "20LM1043"),
        Step::line("MD", "20MD700"),
    ]);
    let (wire, audit) = Scripted::new(steps);
    let mut adapter = ArDv1::new(wire, config.clone(), IoLimits::default()).unwrap();
    let sample = adapter.poll_receiver().await.unwrap();
    assert_eq!(sample.level, 104);
    assert_eq!(sample.raw_squelch_status, 3);
    assert_eq!(sample.decoded_mode.as_deref(), Some("DMR"));
    assert_eq!(sample.raw_mode_status.as_deref(), Some("MD700"));
    assert_eq!(sample.metadata["decoder_source"], "receiver_MD");
    assert_drained(&audit);
    let (wire, audit) = Scripted::new(vec![Step::line("RE1", "20"), Step::line("VR", "20VR1805A")]);
    let mut adapter = ArDv1::new(wire, config, IoLimits::default()).unwrap();
    assert!(matches!(
        adapter.poll_receiver().await,
        Err(InstrumentError::UnsupportedProfile(_))
    ));
    assert_eq!(sent(&audit), ["RE1\r", "VR\r"]);
}

#[tokio::test(start_paused = true)]
async fn checked_readback_requires_the_terminal_vfo_mode_and_original_lm_count() {
    for status in [
        "10RX VFA RF0145.50000 ST010.00 MD0F0 LM1231",
        "RX VFA RF0145.50000 ST010.00 MD0F0 LM1231",
        "20RX VFB RF0145.50000 ST010.00 MD0F0 LM1231",
        "20RX VFA RF0145.50000 ST010.00 MD0F1 LM1231",
        "20RX VFA RF0145.50000 ST010.00 MD0F0 LM1237",
    ] {
        let mut steps = receiver_setup("2504A");
        steps.extend([
            Step::line("VFA", "20"),
            Step::line("MD0F0", "20"),
            Step::line("RF0145.50000", "20"),
            Step::line("RX", "20RX VFA RF0145.50000 ST010.00 MD0F0 LM655353"),
            Step::line("RX", status),
        ]);
        let (wire, audit) = Scripted::new(steps);
        let config = ReceiverConfig {
            profile: ReceiverProfile::MonitorV1,
            ..receiver()
        };
        let mut adapter = ArDv1::new(wire, config, IoLimits::default())
            .unwrap()
            .with_frequency_readback()
            .unwrap();
        let sample = adapter.poll_receiver().await.unwrap();
        assert_eq!(sample.level, 65_535);
        assert_eq!(sample.raw_squelch_status, 3);
        assert_eq!(sample.metadata["observed_frequency_hz"], 145_500_000);
        assert_eq!(sample.metadata["requested_mode"], "FM");
        assert!(adapter.poll_receiver().await.is_err());
        assert!(adapter.state().observed_mode.is_none());
        assert!(adapter.state().restart_required);
        assert_drained(&audit);
    }
}

#[test]
fn receiver_segment_limits_include_the_final_off_grid_point() {
    for (start, end, step) in [
        (100_000, 100_000, 10),
        (100_000, 100_011, 10),
        (100_000, 110_000, 10),
        (100_000, 1_300_000_010, 1_000_000),
        (100_000, 100_200, 0),
        (100_000, 100_200, 11),
    ] {
        assert!(ReceiverScope::new(start, end, step, Duration::ZERO, false).is_err());
    }
    assert_eq!(
        ReceiverScope::new(100_000, 109_990, 10, Duration::ZERO, false)
            .unwrap()
            .points(),
        1000
    );
    assert_eq!(
        ReceiverScope::new(100_000, 100_030, 100, Duration::ZERO, false)
            .unwrap()
            .points(),
        2
    );
}

#[tokio::test(start_paused = true)]
async fn armed_readback_polls_settled_rx_and_fails_closed_on_wrong_frequency() {
    let config = ReceiverConfig {
        profile: ReceiverProfile::MonitorV1,
        mode: ReceiverMode::Auto,
        ..receiver()
    };
    let mut steps = receiver_setup("2504A");
    steps.extend([
        Step::line("VFA", "20"),
        Step::line("MD000", "20"),
        Step::line("RF0145.50000", "20"),
        Step::line("RX", "20RX VFA RF0145.50000 ST010.00 MD700 LM1043"),
        Step::line("RX", "20RX VFA RF0145.50010 ST010.00 MD700 LM1803"),
    ]);
    let (wire, audit) = Scripted::new(steps);
    let mut adapter = ArDv1::new(wire, config, IoLimits::default())
        .unwrap()
        .with_frequency_readback()
        .unwrap();
    adapter.tune(145_500_000, ReceiverMode::Auto).await.unwrap();
    assert!(!adapter.state().frequency_readback);
    let tuned = tokio::time::Instant::now();
    let sample = adapter.poll_receiver().await.unwrap();
    assert!(tuned.elapsed() >= Duration::from_millis(25));
    assert_eq!(sample.frequency_hz, 145_500_000);
    assert_eq!(sample.level, 104);
    assert_eq!(sample.level_unit, "s_meter_count");
    assert_eq!(sample.raw_squelch_status, 3);
    assert_eq!(sample.decoded_mode.as_deref(), Some("DMR"));
    assert_eq!(sample.metadata["frequency_readback"], true);
    assert_eq!(sample.metadata["frequency_source"], "receiver_RX");
    assert_eq!(
        sample.metadata["raw_receiver_status"],
        "RX VFA RF0145.50000 ST010.00 MD700 LM1043"
    );
    assert!(adapter.state().frequency_readback);
    assert!(matches!(
        adapter.poll_receiver().await,
        Err(InstrumentError::Protocol(_))
    ));
    assert!(adapter.state().frequency_hz.is_none());
    assert!(!adapter.state().frequency_readback);
    assert!(adapter.state().restart_required);
    assert!(adapter.tune(145_500_000, ReceiverMode::Auto).await.is_err());
    assert_drained(&audit);
}

#[tokio::test]
async fn ardv1_rejected_tune_or_lm_invalidates_frequency_and_never_sends_followup() {
    for bad in ["20RF0145.50000", "20LM0551", "21", "50", "?", "", "20MD000"] {
        let mut steps = receiver_setup("1805A");
        steps.push(Step::line("VFA", bad));
        let (wire, audit) = Scripted::new(steps);
        let mut adapter = ArDv1::new(wire, receiver(), IoLimits::default()).unwrap();
        assert!(adapter.poll_receiver().await.is_err());
        assert!(adapter.state().frequency_hz.is_none());
        assert!(matches!(
            adapter.poll_receiver().await,
            Err(InstrumentError::Tainted)
        ));
        assert_eq!(sent(&audit).len(), 4);
    }
    for bad in [
        "20LM+551",
        "20LM-551",
        "20LM5554",
        "21LM0551",
        "50",
        "20",
        "20LM５５1",
    ] {
        let mut steps = receiver_setup("1805A");
        steps.extend([
            Step::line("VFA", "20"),
            Step::line("MD0F0", "20"),
            Step::line("RF0145.50000", "20"),
            Step::line("LM", bad),
        ]);
        let (wire, _) = Scripted::new(steps);
        let mut adapter = ArDv1::new(wire, receiver(), IoLimits::default()).unwrap();
        assert!(adapter.poll_receiver().await.is_err());
        assert!(adapter.state().frequency_hz.is_none());
    }
}

#[tokio::test(start_paused = true)]
async fn independent_bounded_actors_allow_analyzer_progress_while_receiver_is_busy() {
    let mut steps = receiver_setup("1805A");
    steps[0].fragments[0].0 = Duration::from_secs(10);
    let (wire, _) = Scripted::new(steps);
    let receiver = ArDv1Actor::spawn(
        ArDv1::new(wire, receiver(), IoLimits::default()).unwrap(),
        1,
    )
    .unwrap();
    let first = receiver.enqueue(ArDv1Request::Poll).unwrap();
    tokio::task::yield_now().await;
    let second = receiver.enqueue(ArDv1Request::Poll).unwrap();
    assert!(matches!(
        receiver.enqueue(ArDv1Request::Poll),
        Err(InstrumentError::QueueFull)
    ));
    let mut steps = setup();
    steps.push(Step::text(
        "scan 100M 101M 3 3",
        "100000000 -90\r\n100500000 -80\r\n101000000 -70\r\n",
    ));
    let (wire, _) = Scripted::new(steps);
    let analyzer = TinySaActor::spawn(
        TinySa::new(wire, receive(), IoLimits::default()).unwrap(),
        1,
    )
    .unwrap();
    let start = tokio::time::Instant::now();
    let reply = analyzer
        .enqueue(TinySaRequest::Poll)
        .unwrap()
        .result()
        .await
        .unwrap();
    assert!(matches!(reply, TinySaReply::Spectrum(_)));
    assert!(start.elapsed() < Duration::from_secs(1));
    receiver.cancel();
    assert!(matches!(
        first.result().await,
        Err(InstrumentError::Cancelled)
    ));
    assert!(second.result().await.is_err());
}

#[test]
fn setting_allowlist_emits_existing_wire_units_and_rejects_invalid_values() {
    for (setting, expected, lab) in [
        (Setting::StartHz(100_000), "sweep start 100000", false),
        (Setting::Points(450), "sweep 450", false),
        (Setting::RbwHz(Rbw::Hz(200)), "rbw 0.2", false),
        (Setting::RbwHz(Rbw::Hz(30_000)), "rbw 30", false),
        (Setting::RbwHz(Rbw::Auto), "rbw auto", false),
        (
            Setting::AttenuationDb(Attenuation::Auto),
            "attenuate auto",
            false,
        ),
        (Setting::Lna(true), "lna on", false),
        (Setting::TraceUnit(TraceUnit::Dbuv), "trace dBuV", false),
        (Setting::SweepSeconds(0.003), "sweeptime 0.003", false),
        (Setting::OutputHz(30_000_000), "freq 30000000", true),
        (Setting::OutputDbm(-30.0), "level -30", true),
        (Setting::OutputEnabled(true), "output on", true),
        (Setting::Modulation(Modulation::Fm), "modulation fm", true),
        (Setting::CalOutputMhz(None), "caloutput off", true),
    ] {
        let command = setting_command(&setting).unwrap();
        assert_eq!(command.wire, expected);
        assert_eq!(command.requires_lab, lab);
    }
    for setting in [
        Setting::RbwHz(Rbw::Hz(20_000)),
        Setting::OutputDbm(f64::NAN),
        Setting::OutputDbm(-18.0),
        Setting::ModulationHz(5001),
        Setting::Points(451),
        Setting::CalOutputMhz(Some(5)),
    ] {
        assert!(setting_command(&setting).is_err());
    }
}

#[tokio::test]
async fn explicit_rf_enable_requires_lab_and_current_explicit_frequency_and_level() {
    let mut steps = setup();
    steps.push(help());
    steps.push(Step::ack("pause"));
    steps.extend(safe_off());
    steps.extend([
        Step::ack("output off"),
        Step::ack("mode output"),
        Step::ack("output off"),
        Step::ack("freq 30000000"),
        Step::ack("level -30"),
        Step::ack("output on"),
    ]);
    steps.extend(safe_off());
    let (wire, audit) = Scripted::new(steps);
    let mut adapter = TinySa::new(wire, receive(), IoLimits::default()).unwrap();
    adapter.prepare().await.unwrap();
    let count = sent(&audit).len();
    assert!(
        adapter
            .execute(TinySaControl::Set(Setting::OutputEnabled(true)))
            .await
            .is_err()
    );
    assert_eq!(sent(&audit).len(), count);
    adapter.execute(TinySaControl::EnterLab).await.unwrap();
    let count = sent(&audit).len();
    assert!(
        adapter
            .execute(TinySaControl::Set(Setting::OutputEnabled(true)))
            .await
            .is_err()
    );
    assert_eq!(sent(&audit).len(), count);
    adapter
        .execute(TinySaControl::Set(Setting::OutputHz(30_000_000)))
        .await
        .unwrap();
    adapter
        .execute(TinySaControl::Set(Setting::OutputDbm(-30.0)))
        .await
        .unwrap();
    adapter
        .execute(TinySaControl::Set(Setting::OutputEnabled(true)))
        .await
        .unwrap();
    adapter.execute(TinySaControl::OutputOff).await.unwrap();
    let count = sent(&audit).len();
    assert!(
        adapter
            .execute(TinySaControl::Set(Setting::OutputEnabled(true)))
            .await
            .is_err()
    );
    assert_eq!(sent(&audit).len(), count);
    assert_drained(&audit);
}

#[tokio::test]
async fn setting_range_points_and_rbw_follow_existing_receive_commands() {
    let mut steps = setup();
    steps.push(help());
    steps.extend([
        Step::ack("sweep start 99000000"),
        Step::ack("sweep 99000000 101000000 4"),
        Step::ack("rbw 30"),
    ]);
    steps.push(Step::text(
        "scan 99M 101M 4 3",
        "99000000 -90\r\n99500000 -80\r\n100500000 -70\r\n101000000 -60\r\n",
    ));
    let (wire, audit) = Scripted::new(steps);
    let mut adapter = TinySa::new(wire, receive(), IoLimits::default()).unwrap();
    adapter.prepare().await.unwrap();
    adapter
        .execute(TinySaControl::Set(Setting::StartHz(99_000_000)))
        .await
        .unwrap();
    adapter
        .execute(TinySaControl::Set(Setting::Points(4)))
        .await
        .unwrap();
    adapter
        .execute(TinySaControl::Set(Setting::RbwHz(Rbw::Hz(30_000))))
        .await
        .unwrap();
    let sample = adapter.poll_spectrum().await.unwrap();
    assert_eq!(
        sample.frequencies_hz,
        [99_000_000, 99_500_000, 100_500_000, 101_000_000]
    );
    assert_eq!(sample.settings["rbw_requested_hz"], 30_000);
    assert_drained(&audit);
}

#[tokio::test]
async fn manual_numeric_text_is_validated_before_io_and_invalidation_blocks_raw() {
    let mut steps = setup();
    steps.push(help());
    steps.push(Step::ack("pause"));
    steps.extend(safe_off());
    steps.push(Step::ack("text -12.5M"));
    let (wire, audit) = Scripted::new(steps);
    let mut adapter = TinySa::new(wire, receive(), IoLimits::default()).unwrap();
    adapter.prepare().await.unwrap();
    adapter.execute(TinySaControl::EnterLab).await.unwrap();
    let count = sent(&audit).len();
    for text in ["1\routput on", "1e3", "hello", "1234567890123"] {
        assert!(
            adapter
                .execute(TinySaControl::Keypad { text: text.into() })
                .await
                .is_err()
        );
    }
    assert_eq!(sent(&audit).len(), count);
    adapter
        .execute(TinySaControl::Keypad {
            text: "-12.5M".into(),
        })
        .await
        .unwrap();
    assert_eq!(adapter.state().device_mode, DeviceMode::Unknown);
    assert_drained(&audit);
}

#[tokio::test]
async fn sd_read_checks_prefix_size_and_preserves_payload_with_prompt_bytes() {
    let mut steps = setup();
    steps.push(help());
    let mut body = 5u32.to_le_bytes().to_vec();
    body.extend_from_slice(b"a\0ch>");
    steps.push(Step::binary("sd_read A.CSV", &body));
    let (wire, audit) = Scripted::new(steps);
    let mut adapter = TinySa::new(wire, receive(), IoLimits::default()).unwrap();
    assert!(adapter.read_sd("../secret").await.is_err());
    assert!(sent(&audit).is_empty());
    assert_eq!(adapter.read_sd("A.CSV").await.unwrap(), b"a\0ch>");
    assert_drained(&audit);
    let mut steps = setup();
    steps.push(help());
    steps.push(Step::binary("sd_read A.CSV", &9_000_000u32.to_le_bytes()));
    let (wire, _) = Scripted::new(steps);
    let mut adapter = TinySa::new(wire, receive(), IoLimits::default()).unwrap();
    assert!(adapter.read_sd("A.CSV").await.is_err());
    assert!(adapter.state().restart_required);
}

#[tokio::test]
async fn monitoring_processed_trace_retains_unit_and_is_marked_for_artifact_archive() {
    let mut steps = setup();
    steps.push(help());
    steps.push(Step::ack("trace dBuV"));
    steps.push(Step::text(
        "scan 100M 101M 3 3",
        "100000000 1\r\n100500000 2\r\n101000000 3\r\n",
    ));
    let (wire, _) = Scripted::new(steps);
    let mut adapter = TinySa::new(wire, receive(), IoLimits::default()).unwrap();
    adapter.prepare().await.unwrap();
    adapter
        .execute(TinySaControl::Set(Setting::TraceUnit(TraceUnit::Dbuv)))
        .await
        .unwrap();
    let sample = adapter.poll_spectrum().await.unwrap();
    assert_eq!(sample.level_unit, "dBuV");
    assert_eq!(sample.settings["artifact_kind"], "processed_trace");
}

#[test]
fn intervals_serialize_as_utc_microseconds_and_serial_validation_is_pure() {
    let interval: OperationInterval = serde_json::from_str(
        r#"{"started_at":"2026-11-11T12:30:00.123456Z","ended_at":"2026-11-11T12:30:01.000000Z"}"#,
    )
    .unwrap();
    assert_eq!(
        serde_json::to_string(&interval).unwrap(),
        r#"{"started_at":"2026-11-11T12:30:00.123456Z","ended_at":"2026-11-11T12:30:01.000000Z"}"#
    );
    #[cfg(feature = "serial")]
    {
        assert_eq!(
            serial::validate_windows_com_port("\\\\.\\com12").unwrap(),
            "COM12"
        );
        serial::SerialOptions {
            path: "COM3".into(),
            baud: 500_000,
        }
        .validate()
        .expect("RF Explorer 3G Combo connector baud");
        for path in ["COM0", "COM01", "tcp://host", "COM3/other"] {
            assert!(serial::validate_windows_com_port(path).is_err());
        }
        for options in [
            serial::SerialOptions {
                path: "".into(),
                baud: 9600,
            },
            serial::SerialOptions {
                path: "tcp://host".into(),
                baud: 9600,
            },
            serial::SerialOptions {
                path: "COM3".into(),
                baud: 123,
            },
        ] {
            assert!(options.validate().is_err());
        }
    }
}

#[tokio::test]
async fn explicit_generator_sweep_emits_existing_sequence_and_blocks_acquisition() {
    let request = GeneratorSweepConfig {
        start_hz: 30_000_000,
        stop_hz: 31_000_000,
        points: 100,
        seconds: 1.0,
        level_dbm: -30.0,
        delta_db: 0.0,
        confirmed: true,
    };
    let mut steps = setup();
    steps.push(help());
    steps.push(Step::ack("pause"));
    steps.extend(safe_off());
    steps.extend(safe_off());
    steps.extend([
        Step::ack("mode output"),
        Step::ack("output off"),
        Step::ack("sweep 30000000 31000000 100"),
        Step::ack("level -30"),
        Step::ack("levelchange 0"),
        Step::ack("sweeptime 1"),
        Step::ack("output on"),
        Step::ack("sweep go"),
        Step::ack("resume"),
    ]);
    let (wire, audit) = Scripted::new(steps);
    let mut adapter = TinySa::new(wire, receive(), IoLimits::default()).unwrap();
    assert!(
        adapter
            .execute(TinySaControl::GeneratorSweep(request.clone()))
            .await
            .is_err()
    );
    assert!(sent(&audit).is_empty());
    adapter.execute(TinySaControl::EnterLab).await.unwrap();
    let count = sent(&audit).len();
    assert!(
        adapter
            .execute(TinySaControl::GeneratorSweep(GeneratorSweepConfig {
                confirmed: false,
                ..request.clone()
            }))
            .await
            .is_err()
    );
    assert_eq!(sent(&audit).len(), count);
    adapter
        .execute(TinySaControl::GeneratorSweep(request))
        .await
        .unwrap();
    assert_eq!(adapter.state().device_mode, DeviceMode::Output);
    assert!(
        adapter
            .acquire_raw(RawScanConfig {
                start_hz: 100_000_000,
                stop_hz: 101_000_000,
                points: 3
            })
            .await
            .is_err()
    );
    assert_drained(&audit);
}

#[tokio::test]
async fn documented_trace_marker_and_rbw_readbacks_preserve_device_evidence() {
    let mut steps = setup();
    steps.push(help());
    steps.extend([
        Step::ack("trace 1 copy 2"),
        Step::text("trace 1 value", "-90\r\n-80\r\n"),
        Step::text("marker 2 peak", "2 100500000 -42.5\r\n"),
        Step::text("rbw", "rbw {auto|3|10|30}\r\nactual\r\n10000Hz\r\n"),
    ]);
    let (wire, audit) = Scripted::new(steps);
    let mut adapter = TinySa::new(wire, receive(), IoLimits::default()).unwrap();
    adapter.prepare().await.unwrap();
    adapter
        .execute(TinySaControl::Trace(TraceCommand::Copy {
            trace: 1,
            source_trace: 2,
        }))
        .await
        .unwrap();
    let trace = adapter.read_trace(1).await.unwrap();
    assert_eq!(trace.level_unit, "internal_dBm");
    assert_eq!(trace.body, "-90\n-80");
    let marker = adapter
        .marker(MarkerCommand::Peak { marker: 2 })
        .await
        .unwrap();
    assert_eq!(marker.body, "2 100500000 -42.5");
    assert_eq!(marker.level_unit, "dBm");
    assert_eq!(adapter.read_rbw().await.unwrap(), 10000.0);
    assert_drained(&audit);
}

#[tokio::test]
async fn unsupported_required_control_never_claims_rf_off_or_sends_partial_sequence() {
    let mut steps = setup();
    steps.push(Step::text("help", "commands: pause mode\r\n"));
    let (wire, audit) = Scripted::new(steps);
    let mut adapter = TinySa::new(wire, receive(), IoLimits::default()).unwrap();
    adapter.prepare().await.unwrap();
    assert!(matches!(
        adapter.execute(TinySaControl::OutputOff).await,
        Err(InstrumentError::UnsupportedCommand(_))
    ));
    assert!(!adapter.state().restart_required);
    assert_eq!(sent(&audit).last().map(String::as_str), Some("help\r"));
}

#[tokio::test]
async fn unexpected_pending_input_and_partial_binary_terminal_taint_connection() {
    let mut steps = setup();
    steps.push(help());
    steps.push(Step::bytes(
        "capture",
        [b"capture\r\n".as_slice(), &vec![0; 480 * 320 * 2], b"nope"].concat(),
    ));
    let (wire, _) = Scripted::new(steps);
    let mut adapter = TinySa::new(wire, receive(), IoLimits::default()).unwrap();
    adapter.prepare().await.unwrap();
    assert!(adapter.capture_screen().await.is_err());
    assert!(adapter.state().restart_required);
    let (mut wire, audit) = Scripted::new(setup());
    wire.pending.push_back((Duration::ZERO, b"20\r\n".to_vec()));
    let mut adapter = TinySa::new(wire, receive(), IoLimits::default()).unwrap();
    assert!(adapter.prepare().await.is_err());
    assert!(sent(&audit).is_empty());
    assert!(adapter.state().restart_required);
}

#[tokio::test]
async fn every_supported_receiver_mode_uses_profile_command_and_preserves_raw_status() {
    for (mode, command, status) in [
        (ReceiverMode::Auto, "MD000", "20MD000"),
        (ReceiverMode::Dstar, "MD010", "20MD110"),
        (ReceiverMode::Ysf, "MD020", "20MD220"),
        (ReceiverMode::Alinco, "MD030", "20MD330"),
        (ReceiverMode::Nxdn, "MD040", "20MD440"),
        (ReceiverMode::P25, "MD050", "20MD550"),
        (ReceiverMode::Dpmr, "MD060", "20MD660"),
        (ReceiverMode::Dmr, "MD070", "20MD770"),
        (ReceiverMode::Fm, "MD0F0", "20MD0F0"),
        (ReceiverMode::Am, "MD0F1", "20MD0F1"),
    ] {
        let mut steps = receiver_setup("2504A");
        steps.extend([
            Step::line("VFA", "20"),
            Step::line(command, "20"),
            Step::line("RF0145.50000", "20"),
            Step::line("LM", "20LM0000"),
            Step::line("MD", status),
        ]);
        let (wire, audit) = Scripted::new(steps);
        let mut adapter = ArDv1::new(
            wire,
            ReceiverConfig {
                mode,
                profile: ReceiverProfile::MonitorV1,
                ..receiver()
            },
            IoLimits::default(),
        )
        .unwrap();
        let sample = adapter.poll_receiver().await.unwrap();
        assert_eq!(sample.mode, mode);
        assert_eq!(sample.level, 0);
        assert_eq!(sample.raw_mode_status.as_deref(), Some(&status[2..]));
        assert_drained(&audit);
    }
}

#[tokio::test(start_paused = true)]
async fn actor_state_reads_and_invalid_large_commands_never_wait_for_busy_io() {
    let mut steps = setup();
    steps[0].fragments[0].0 = Duration::from_secs(20);
    let (wire, _) = Scripted::new(steps);
    let actor = TinySaActor::spawn(
        TinySa::new(wire, receive(), IoLimits::default()).unwrap(),
        1,
    )
    .unwrap();
    let pending = actor.enqueue(TinySaRequest::Prepare).unwrap();
    tokio::task::yield_now().await;
    let start = tokio::time::Instant::now();
    assert_eq!(actor.state().device_mode, DeviceMode::Unknown);
    assert_eq!(start.elapsed(), Duration::ZERO);
    assert!(matches!(
        actor.enqueue(TinySaRequest::Control(TinySaControl::Keypad {
            text: "1".repeat(1_000_000)
        })),
        Err(InstrumentError::InvalidRequest(_))
    ));
    actor.cancel();
    assert!(actor.state().restart_required);
    assert!(matches!(
        pending.result().await,
        Err(InstrumentError::Cancelled)
    ));
}

#[tokio::test]
async fn cancelled_or_failed_mode_readback_cannot_reuse_old_receiver_frequency() {
    let mut steps = receiver_setup("2504A");
    steps.extend([
        Step::line("VFA", "20"),
        Step::line("MD000", "20"),
        Step::line("RF0145.50000", "20"),
        Step::line("LM", "20LM0551"),
        Step::line("MD", "20MD0F0"),
    ]);
    let (wire, audit) = Scripted::new(steps);
    let mut adapter = ArDv1::new(
        wire,
        ReceiverConfig {
            mode: ReceiverMode::Auto,
            profile: ReceiverProfile::MonitorV1,
            ..receiver()
        },
        IoLimits::default(),
    )
    .unwrap();
    assert!(adapter.poll_receiver().await.is_err());
    assert!(adapter.state().frequency_hz.is_none());
    assert!(adapter.state().restart_required);
    let count = sent(&audit).len();
    assert!(adapter.tune(433_075_000, ReceiverMode::Fm).await.is_err());
    assert_eq!(sent(&audit).len(), count);
}

#[test]
fn all_shared_setting_fixtures_match_python_allowlist_and_units() {
    let fixture: serde_json::Value = serde_json::from_str(include_str!(
        "../../../contracts/fixtures/instruments-tinysa-settings-v1.json"
    ))
    .unwrap();
    for case in fixture["cases"].as_array().unwrap() {
        let setting: Setting = serde_json::from_value(case["setting"].clone()).unwrap();
        let command = setting_command(&setting).unwrap();
        assert_eq!(command.wire, case["expected_wire"], "{setting:?}");
        assert_eq!(command.requires_lab, case["requires_lab"], "{setting:?}");
    }
}

#[tokio::test]
async fn resumed_manual_or_processed_settings_remain_processed_for_monitoring_archive() {
    let mut steps = setup();
    steps.push(help());
    steps.push(Step::ack("trace 1 freeze on"));
    steps.push(Step::ack("pause"));
    steps.extend(safe_off());
    steps.push(Step::ack("touch 1 2"));
    steps.extend(resume());
    steps.push(Step::text(
        "scan 100M 101M 3 3",
        "100000000 -90\r\n100500000 -80\r\n101000000 -70\r\n",
    ));
    let (wire, audit) = Scripted::new(steps);
    let mut adapter = TinySa::new(wire, receive(), IoLimits::default()).unwrap();
    adapter.prepare().await.unwrap();
    adapter
        .execute(TinySaControl::Trace(TraceCommand::Freeze {
            trace: 1,
            enabled: true,
        }))
        .await
        .unwrap();
    adapter.execute(TinySaControl::EnterLab).await.unwrap();
    adapter
        .execute(TinySaControl::Touch { x: 1, y: 2 })
        .await
        .unwrap();
    adapter
        .execute(TinySaControl::ResumeMonitoring)
        .await
        .unwrap();
    let sample = adapter.poll_spectrum().await.unwrap();
    assert_eq!(sample.kind, SpectrumKind::ProcessedTrace);
    assert_eq!(sample.settings["artifact_kind"], "processed_trace");
    assert_drained(&audit);
}

fn fixture_steps(fixture: &serde_json::Value) -> Vec<Step> {
    fixture["transcript"]
        .as_array()
        .unwrap()
        .iter()
        .map(|row| {
            Step::bytes(
                row["write_ascii"]
                    .as_str()
                    .unwrap()
                    .strip_suffix('\r')
                    .unwrap(),
                row["read_ascii"].as_str().unwrap().as_bytes().to_vec(),
            )
        })
        .collect()
}
#[tokio::test]
async fn shared_synthetic_transcripts_are_reusable_contracts_for_real_adapters() {
    let fixture: serde_json::Value = serde_json::from_str(include_str!(
        "../../../contracts/fixtures/instruments-tinysa-receive-v1.json"
    ))
    .unwrap();
    let config: ReceiveConfig = serde_json::from_value(fixture["config"].clone()).unwrap();
    let (wire, audit) = Scripted::new(fixture_steps(&fixture));
    let mut adapter = TinySa::new(wire, config, IoLimits::default()).unwrap();
    let sample = serde_json::to_value(adapter.poll_spectrum().await.unwrap()).unwrap();
    for (key, value) in fixture["expected"].as_object().unwrap() {
        assert_eq!(&sample[key], value, "{key}");
    }
    assert_drained(&audit);
    let fixture: serde_json::Value = serde_json::from_str(include_str!(
        "../../../contracts/fixtures/instruments-ardv1-monitor-v1.json"
    ))
    .unwrap();
    let config: ReceiverConfig = serde_json::from_value(fixture["config"].clone()).unwrap();
    let (wire, audit) = Scripted::new(fixture_steps(&fixture));
    let mut adapter = ArDv1::new(wire, config, IoLimits::default()).unwrap();
    let sample = serde_json::to_value(adapter.poll_receiver().await.unwrap()).unwrap();
    for (key, value) in fixture["expected"].as_object().unwrap() {
        assert_eq!(
            if key == "frequency_readback" {
                &sample["metadata"][key]
            } else {
                &sample[key]
            },
            value,
            "{key}"
        );
    }
    assert_drained(&audit);
}

#[tokio::test]
async fn lab_mode_pauses_zero_span_monitor_poll_without_sending_raw_commands() {
    let mut steps = setup();
    steps.push(help());
    steps.push(Step::ack("sweep span 0"));
    steps.push(Step::ack("pause"));
    steps.extend(safe_off());
    let (wire, audit) = Scripted::new(steps);
    let mut adapter = TinySa::new(wire, receive(), IoLimits::default()).unwrap();
    adapter.prepare().await.unwrap();
    adapter
        .execute(TinySaControl::Set(Setting::SpanHz(0)))
        .await
        .unwrap();
    adapter.execute(TinySaControl::EnterLab).await.unwrap();
    let count = sent(&audit).len();
    assert!(matches!(
        adapter.poll_spectrum().await,
        Err(InstrumentError::UnsafeState(_))
    ));
    assert_eq!(sent(&audit).len(), count);
    assert_drained(&audit);
}

#[tokio::test]
async fn orderly_lab_close_sends_rf_off_before_transport_shutdown_and_rejects_reuse() {
    let mut steps = setup();
    steps.push(help());
    steps.push(Step::ack("pause"));
    steps.extend(safe_off());
    steps.extend(safe_off());
    let (wire, audit) = Scripted::new(steps);
    let mut adapter = TinySa::new(wire, receive(), IoLimits::default()).unwrap();
    adapter.execute(TinySaControl::EnterLab).await.unwrap();
    adapter.close().await.unwrap();
    assert!(adapter.state().closed);
    assert_eq!(adapter.state().device_mode, DeviceMode::Unknown);
    assert!(matches!(
        adapter.poll_spectrum().await,
        Err(InstrumentError::Closed)
    ));
    assert_eq!(
        &sent(&audit)[sent(&audit).len() - 3..],
        ["output off\r", "caloutput off\r", "release\r"]
    );
    assert_drained(&audit);
}

#[tokio::test(start_paused = true)]
async fn late_receiver_level_after_timeout_is_never_retimestamped_or_followed_by_ex() {
    let mut steps = receiver_setup("1805A");
    steps.extend([
        Step::line("VFA", "20"),
        Step::line("MD0F0", "20"),
        Step::line("RF0145.50000", "20"),
    ]);
    let mut level = Step::line("LM", "20LM0551");
    level.fragments[0].0 = Duration::from_secs(2);
    steps.push(level);
    let (wire, audit) = Scripted::new(steps);
    let mut adapter = ArDv1::new(wire, receiver(), IoLimits::default()).unwrap();
    assert!(matches!(
        adapter.poll_receiver().await,
        Err(InstrumentError::Timeout)
    ));
    assert!(adapter.state().frequency_hz.is_none());
    let count = sent(&audit).len();
    tokio::time::advance(Duration::from_secs(10)).await;
    assert!(matches!(
        adapter.poll_receiver().await,
        Err(InstrumentError::Tainted)
    ));
    adapter.close().await.unwrap();
    assert_eq!(sent(&audit).len(), count);
}

#[tokio::test]
async fn sd_directory_delete_and_preset_save_require_exact_existing_responses() {
    let mut steps = setup();
    steps.push(help());
    steps.push(Step::text("sd_list", "A.CSV\r\n"));
    steps.push(Step::ack("pause"));
    steps.extend(safe_off());
    steps.extend([
        Step::ack("save 2"),
        Step::text("sd_delete A.CSV", "delete: A.CSV OK\r\n"),
    ]);
    let (wire, audit) = Scripted::new(steps);
    let mut adapter = TinySa::new(wire, receive(), IoLimits::default()).unwrap();
    assert_eq!(adapter.list_sd().await.unwrap(), "A.CSV");
    assert!(
        adapter
            .execute(TinySaControl::DeleteSd {
                filename: "A.CSV".into(),
                confirmed: true
            })
            .await
            .is_err()
    );
    adapter.execute(TinySaControl::EnterLab).await.unwrap();
    adapter
        .execute(TinySaControl::SavePreset {
            slot: 2,
            confirmed: true,
        })
        .await
        .unwrap();
    adapter
        .execute(TinySaControl::DeleteSd {
            filename: "A.CSV".into(),
            confirmed: true,
        })
        .await
        .unwrap();
    assert_drained(&audit);
}

struct BrokenWriter {
    inner: Scripted,
    remaining: usize,
}
impl AsyncRead for BrokenWriter {
    fn poll_read(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &mut ReadBuf<'_>,
    ) -> Poll<io::Result<()>> {
        Pin::new(&mut self.get_mut().inner).poll_read(cx, buf)
    }
}
impl AsyncWrite for BrokenWriter {
    fn poll_write(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        bytes: &[u8],
    ) -> Poll<io::Result<usize>> {
        let this = self.get_mut();
        if this.remaining == 0 {
            return Poll::Ready(Err(io::ErrorKind::BrokenPipe.into()));
        }
        let count = bytes.len().min(this.remaining);
        let result = Pin::new(&mut this.inner).poll_write(cx, &bytes[..count]);
        if let Poll::Ready(Ok(written)) = &result {
            this.remaining -= written;
        }
        result
    }
    fn poll_flush(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.get_mut().inner).poll_flush(cx)
    }
    fn poll_shutdown(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.get_mut().inner).poll_shutdown(cx)
    }
}
#[tokio::test]
async fn partial_write_failure_taints_connection_before_any_retry() {
    let (wire, audit) = Scripted::new(setup());
    let mut adapter = TinySa::new(
        BrokenWriter {
            inner: wire,
            remaining: 2,
        },
        receive(),
        IoLimits::default(),
    )
    .unwrap();
    assert!(matches!(
        adapter.prepare().await,
        Err(InstrumentError::Io(_))
    ));
    assert!(adapter.state().restart_required);
    assert!(matches!(
        adapter.prepare().await,
        Err(InstrumentError::Tainted)
    ));
    assert!(sent(&audit).is_empty());
}

#[tokio::test(start_paused = true)]
async fn terminal_prompt_space_fragment_must_be_consumed_before_next_command() {
    let mut steps = setup();
    steps[0].fragments = vec![
        (
            Duration::ZERO,
            b"info\r\ntinySA Ultra ZS405\r\nch>".to_vec(),
        ),
        (Duration::from_millis(1), b" ".to_vec()),
    ];
    let (wire, audit) = Scripted::new(steps);
    let mut adapter = TinySa::new(wire, receive(), IoLimits::default()).unwrap();
    adapter.prepare().await.unwrap();
    assert_drained(&audit);
}

#[tokio::test]
async fn malformed_rbw_readbacks_cannot_claim_applied_bandwidth() {
    for value in [".5Hz", "10000.Hz", "1e4Hz", "unknown"] {
        let mut steps = setup();
        steps.push(help());
        steps.push(Step::text(
            "rbw",
            &format!("rbw {{auto|3|10|30}}\r\n{value}\r\n"),
        ));
        let (wire, _) = Scripted::new(steps);
        let mut adapter = TinySa::new(wire, receive(), IoLimits::default()).unwrap();
        assert!(adapter.read_rbw().await.is_err());
        assert!(adapter.state().restart_required);
    }
}

#[tokio::test(start_paused = true)]
async fn core_execution_guard_rechecks_queued_lease_immediately_before_device_io() {
    use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
    let mut steps = setup();
    steps[0].fragments[0].0 = Duration::from_millis(100);
    let (wire, audit) = Scripted::new(steps);
    let actor = TinySaActor::spawn(
        TinySa::new(wire, receive(), IoLimits::default()).unwrap(),
        1,
    )
    .unwrap();
    let first = actor.enqueue(TinySaRequest::Prepare).unwrap();
    tokio::task::yield_now().await;
    let valid = Arc::new(AtomicBool::new(true));
    let checks = Arc::new(AtomicUsize::new(0));
    let lease = valid.clone();
    let guard_checks = checks.clone();
    let second = actor
        .enqueue_guarded(
            TinySaRequest::Control(TinySaControl::OutputOff),
            move || {
                guard_checks.fetch_add(1, Ordering::SeqCst);
                if lease.load(Ordering::SeqCst) {
                    Ok(())
                } else {
                    Err(InstrumentError::UnsafeState(
                        "lease expired before dispatch".into(),
                    ))
                }
            },
        )
        .unwrap();
    assert_eq!(checks.load(Ordering::SeqCst), 0);
    valid.store(false, Ordering::SeqCst);
    first.result().await.unwrap();
    assert!(matches!(
        second.result().await,
        Err(InstrumentError::PolicyDenied)
    ));
    assert_eq!(checks.load(Ordering::SeqCst), 1);
    assert_eq!(sent(&audit).len(), 9);
    assert!(!actor.state().restart_required);
    assert_drained(&audit);
}

#[tokio::test(start_paused = true)]
async fn receiver_guard_denies_stale_generation_without_tune_bytes_or_token_details() {
    let mut steps = receiver_setup("1805A");
    steps[0].fragments[0].0 = Duration::from_millis(100);
    let (wire, audit) = Scripted::new(steps);
    let actor = ArDv1Actor::spawn(
        ArDv1::new(wire, receiver(), IoLimits::default()).unwrap(),
        1,
    )
    .unwrap();
    let first = actor.enqueue(ArDv1Request::Prepare).unwrap();
    tokio::task::yield_now().await;
    let second = actor
        .enqueue_guarded(
            ArDv1Request::Tune {
                frequency_hz: 433_075_000,
                mode: ReceiverMode::Fm,
            },
            || {
                Err(InstrumentError::InvalidRequest(
                    "private-client-token must never appear".into(),
                ))
            },
        )
        .unwrap();
    first.result().await.unwrap();
    let error = second.result().await.unwrap_err();
    assert!(matches!(error, InstrumentError::PolicyDenied));
    assert_eq!(
        error.to_string(),
        "operation denied by current core control policy"
    );
    assert_eq!(sent(&audit), ["RE1\r", "VR\r", "RN\r"]);
    assert!(!actor.state().restart_required);
    assert_drained(&audit);
}

#[tokio::test]
async fn scan_band_switch_preserves_input_and_uses_only_required_receive_commands() {
    let mut steps = setup();
    steps.push(Step::text(
        "scan 100M 101M 3 3",
        "100000000 -90\r\n100500000 -80\r\n101000000 -90\r\n",
    ));
    steps.push(Step::ack("rbw 30"));
    steps.push(Step::text(
        "scan 200M 201M 3 3",
        "200000000 -90\r\n200500000 -70\r\n201000000 -90\r\n",
    ));
    let (wire, audit) = Scripted::new(steps);
    let mut adapter = TinySa::new(wire, receive(), IoLimits::default()).unwrap();
    adapter.prepare().await.unwrap();
    let first = adapter.poll_band(receive()).await.unwrap();
    assert_eq!(first.frequencies_hz, vec![100000000, 100500000, 101000000]);
    let next = ReceiveConfig {
        start_hz: 200000000,
        stop_hz: 201000000,
        points: 3,
        rbw_hz: 30000,
    };
    let second = adapter.poll_band(next).await.unwrap();
    assert_eq!(second.frequencies_hz, vec![200000000, 200500000, 201000000]);
    assert_eq!(second.levels, vec![-90., -70., -90.]);
    assert_eq!(adapter.state().device_mode, DeviceMode::Input);
    assert_eq!(adapter.state().settings["rbw_hz"], 30000);
    adapter.invalidate_device_knowledge();
    assert!(adapter.poll_band(receive()).await.is_err());
    assert_drained(&audit);
}

#[tokio::test]
async fn failed_band_switch_taints_connection_and_never_scans_new_range() {
    let mut steps = setup();
    steps.push(Step::text("rbw 30", "invalid\r\n"));
    let (wire, audit) = Scripted::new(steps);
    let mut adapter = TinySa::new(wire, receive(), IoLimits::default()).unwrap();
    adapter.prepare().await.unwrap();
    let next = ReceiveConfig {
        start_hz: 200000000,
        stop_hz: 201000000,
        points: 3,
        rbw_hz: 30000,
    };
    assert!(adapter.poll_band(next).await.is_err());
    assert_eq!(adapter.state().device_mode, DeviceMode::Unknown);
    assert!(adapter.poll_spectrum().await.is_err());
    assert_drained(&audit);
}

#[tokio::test]
async fn scan_plan_requires_explicit_receive_preparation_before_any_wire_command() {
    let (wire, audit) = Scripted::new(vec![
        Step::text("info", "tinySA Ultra ZS405\r\n"),
        Step::text("version", "unsupported firmware\r\n"),
        Step::text("deviceid", "SYNTHETIC\r\n"),
    ]);
    let mut adapter = TinySa::new(wire, receive(), IoLimits::default()).unwrap();
    assert!(adapter.poll_band(receive()).await.is_err());
    assert!(audit.lock().unwrap().sent.is_empty());
}

#[test]
fn cyclic_receiver_grid_accepts_the_full_envelope_with_bounded_distinct_segments() {
    for (stop, step, expected) in [
        (100_010, 10, 2usize),
        (109_990, 10, 1000),
        (110_000, 10, 1001),
        (120_000, 10, 2001),
        (19_995_010, 10_000, 1991),
        (1_300_000_000, 10_000, 129_991),
    ] {
        let scan =
            CyclicReceiverScope::new(100_000, stop, step, Duration::from_millis(15), true).unwrap();
        assert_eq!(scan.points(), expected);
        assert_eq!(scan.frequency_at(expected - 1), Some(stop));
        let mut segment_sizes = vec![0; expected.div_ceil(1000)];
        let mut previous = None;
        for index in 0..expected {
            let hz = scan.frequency_at(index).unwrap();
            assert!(previous.is_none_or(|last| last < hz && hz - last <= step));
            previous = Some(hz);
            segment_sizes[scan.segment_index(index).unwrap()] += 1;
        }
        assert!(segment_sizes.iter().all(|size| (2..=1000).contains(size)));
        assert_eq!(scan.frequency_at(expected), None);
        assert_eq!(scan.segment_index(expected), None);
    }
    for (start, stop, step) in [
        (100_000, 1_399_910, 10), // 129,992 points
        (99_990, 200_000, 10_000),
        (100_001, 120_000, 10_000),
        (100_000, 200_001, 10_000),
        (100_000, 200_000, 1001),
        (100_000, 1_300_000_010, 10_000),
        (100_000, 100_000, 10),
    ] {
        assert!(CyclicReceiverScope::new(start, stop, step, Duration::ZERO, true).is_err());
    }
}

#[tokio::test(start_paused = true)]
async fn cyclic_scope_restores_raster_on_hold_and_explicitly_tunes_a_resumed_off_grid_point() {
    let steps = vec![
        Step::line("RE1", "20"),
        Step::line("VR", "20VR2504A"),
        Step::line("RN", "20RN09521111"),
        // Resume in the middle of the segment. Select and confirm the actual VFO before ZK.
        Step::line("VFA", "20"),
        Step::line("ST", "20ST025.00"),
        Step::line("SH", "20SH010.00"),
        Step::line("VFA RF0088.10000 ST100.00 SH000.00 MD0F0", "20"),
        Step::line("SH", "20SH000.00"),
        Step::line("RX", "20RX VFA RF0088.10000 ST100.00 MD0F0 LM1371"),
        Step::line("VFA ST025.00 SH010.00", "20"),
        Step::line("ST", "20ST025.00"),
        Step::line("SH", "20SH010.00"),
        // Returning to the last, off-raster point must use absolute RF and retain the restored raster.
        Step::line("VFA", "20"),
        Step::line("MD0F0", "20"),
        Step::line("RF0088.15000", "20"),
        Step::line("RX", "20RX VFA RF0088.15000 ST025.00 MD0F0 LM1351"),
        Step::line("EX", "20"),
    ];
    let (wire, audit) = Scripted::new(steps);
    let config = ReceiverConfig {
        frequency_hz: 88_000_000,
        mode: ReceiverMode::Fm,
        profile: ReceiverProfile::MonitorV1,
    };
    let plan = CyclicReceiverScope::new(
        88_000_000,
        88_150_000,
        100_000,
        Duration::from_millis(15),
        true,
    )
    .unwrap();
    let mut receiver = ArDv1::new(wire, config, IoLimits::default())
        .unwrap()
        .with_cyclic_scope(plan)
        .unwrap();
    assert_eq!(
        receiver.poll_cyclic_point(1).await.unwrap().frequency_hz,
        88_100_000
    );
    receiver.hold_cyclic_scope().await.unwrap();
    let sample = receiver.poll_cyclic_point(2).await.unwrap();
    assert_eq!(sample.metadata["scan_tune_command"], "RF");
    assert_eq!(sample.frequency_hz, 88_150_000);
    receiver.close().await.unwrap();
    assert_drained(&audit);
}

#[tokio::test]
async fn zs405_rejects_multiple_models_before_any_setup() {
    for info in [
        "tinySA Ultra ZS405\r\ntinySA ULTRA+ ZS407\r\n",
        "tinySA ULTRA+ ZS407\r\ntinySA Ultra ZS405\r\n",
        "tinySA Ultra ZS405\r\ntinySA Ultra ZS405\r\n",
    ] {
        let mut steps = setup();
        steps[0] = Step::text("info", info);
        steps.truncate(3);
        let (wire, audit) = Scripted::new(steps);
        let mut adapter = TinySa::new(wire, receive(), IoLimits::default()).unwrap();
        assert!(matches!(
            adapter.prepare().await,
            Err(InstrumentError::UnsupportedProfile(_))
        ));
        assert_eq!(sent(&audit).len(), 3);
        assert_drained(&audit);
    }
}

fn zs407_steps() -> Vec<Step> {
    let mut steps = setup();
    steps[0] = Step::text("info", "tinySA ULTRA+ ZS407\r\n");
    steps[1] = Step::text(
        "version",
        "tinySA4_v1.4-217-gc5dd31f\r\nHW Version:V0.5.4 max2871\r\n",
    );
    steps
}

#[tokio::test]
async fn zs407_requires_opt_in_and_exact_hardware_before_setup() {
    for (i, mut steps) in (0..12).map(|i| (i, zs407_steps())) {
        match i {
            0 => (),
            1 => steps[0] = setup()[0].clone(),
            2 => steps[1] = setup()[1].clone(),
            3 => steps[1] = Step::text("version", "tinySA4_v1.4-217-gc5dd31f\r\n"),
            4 => steps[0] = Step::text("info", "tinySA ULTRA+ ZS407\r\ntinySA Ultra ZS405\r\n"),
            5 => {
                steps[1] = Step::text(
                    "version",
                    "tinySA4_v1.4-347-gb87432b\r\nHW Version:V0.4.5.1\r\n",
                )
            }
            6 => {
                steps[1] = Step::text(
                    "version",
                    "tinySA4_v1.4-347-gb87432c\r\nHW Version:V0.5.4 max2871\r\n",
                )
            }
            7 => {
                steps[1] = Step::text(
                    "version",
                    "tinySA4_v1.4-347-gb87432b\r\nHW Version:V0.5.4 max2871\r\nextra\r\n",
                )
            }
            8 => steps[1] = Step::text("version", "tinySA4_v1.5-10-g8b38005\r\n"),
            9 => {
                steps[1] = Step::text(
                    "version",
                    "tinySA4_v1.5-10-g8b38005\r\nHW Version:V0.4.5.1\r\n",
                )
            }
            10 => {
                steps[1] = Step::text(
                    "version",
                    "tinySA4_v1.5-10-g8b38006\r\nHW Version:V0.5.4 max2871\r\n",
                )
            }
            _ => steps[2] = Step::text("deviceid", "\r\n"),
        }
        steps.truncate(3);
        let (wire, audit) = Scripted::new(steps);
        let mut adapter = if i == 0 {
            TinySa::new(wire, receive(), IoLimits::default())
        } else {
            TinySa::new_zs407_receive(wire, receive(), IoLimits::default())
        }
        .unwrap();
        assert!(matches!(
            adapter.prepare().await,
            Err(InstrumentError::UnsupportedProfile(_))
        ));
        assert!(adapter.state().restart_required);
        assert_eq!(sent(&audit).len(), 3);
        assert_drained(&audit);
    }
}

#[tokio::test]
async fn zs407_only_archives_its_own_receive_profile_and_denies_control() {
    for build in [
        "tinySA4_v1.4-217-gc5dd31f",
        "tinySA4_v1.4-347-gb87432b",
        "tinySA4_v1.5-10-g8b38005",
    ] {
        check_zs407_receive(build).await;
    }
}

async fn check_zs407_receive(build: &str) {
    let mut steps = zs407_steps();
    steps[1] = Step::text(
        "version",
        &format!("{build}\r\nHW Version:V0.5.4 max2871\r\n"),
    );
    steps.push(Step::text(
        "scan 100M 101M 3 3",
        "100000000 -90 0\r\n100500000 -42 0\r\n101000000 -80 0\r\n",
    ));
    let (wire, audit) = Scripted::new(steps);
    let mut adapter = TinySa::new_zs407_receive(wire, receive(), IoLimits::default()).unwrap();
    assert!(adapter.inspect().await.is_err());
    assert!(adapter.execute(TinySaControl::EnterLab).await.is_err());
    assert!(sent(&audit).is_empty());
    let mut sample = adapter.poll_spectrum().await.unwrap();
    assert_eq!(sample.settings["receive_profile"], ZS407_RECEIVE_PROFILE);
    let settings = legacy_monitoring_settings(&sample, &adapter.state(), None).unwrap();
    assert_eq!(settings["receive_profile"], ZS407_RECEIVE_PROFILE);
    assert_eq!(
        settings["device_identity"]["firmware"],
        format!("{build}\nHW Version:V0.5.4 max2871")
    );
    assert!(settings["device_identity"].get("deviceid").is_none());
    assert!(!acknowledged_tinysa_receive(
        &settings,
        &sample.frequencies_hz
    ));
    sample.settings["receive_profile"] = RECEIVE_PROFILE.into();
    assert!(legacy_monitoring_settings(&sample, &adapter.state(), None).is_err());
    assert!(adapter.inspect().await.is_err());
    assert!(adapter.execute(TinySaControl::EnterLab).await.is_err());
    assert!(adapter.poll_band(receive()).await.is_err());
    assert_eq!(sent(&audit).len(), 10);
    assert_drained(&audit);
}

fn zs407_timeout_limits() -> IoLimits {
    IoLimits {
        write_timeout: Duration::from_millis(10),
        text_timeout: Duration::from_millis(30),
        scan_timeout: Duration::from_millis(200),
        ..IoLimits::default()
    }
}

#[tokio::test(start_paused = true)]
async fn zs407_rx_timeout_distinguishes_stale_scan_tail_from_partial_identity_reply() {
    for (fragment, stage) in [
        ("800000000 -92 0\r\nch> ", TinySaRxTimeout::IdentityEcho),
        (
            "info\r\ntinySA ULTRA+ ZS407\r\nch>",
            TinySaRxTimeout::IdentityReply,
        ),
    ] {
        let (wire, audit) = Scripted::new(vec![Step::bytes("info", fragment.as_bytes().to_vec())]);
        let limits = zs407_timeout_limits();
        let mut adapter = TinySa::new_zs407_receive(wire, receive(), limits.clone()).unwrap();
        let started = tokio::time::Instant::now();
        assert!(matches!(
            adapter.poll_spectrum().await,
            Err(InstrumentError::Timeout)
        ));
        // After a first byte the startup deadline allows an interrupted scan to drain.
        assert!(started.elapsed() >= limits.scan_timeout);
        assert_eq!(adapter.rx_timeout(), Some(stage));
        assert!(adapter.state().restart_required);
        assert!(matches!(
            adapter.poll_spectrum().await,
            Err(InstrumentError::Tainted)
        ));
        assert_eq!(sent(&audit), ["info\r"]);
        assert_drained(&audit);
    }
}

#[tokio::test(start_paused = true)]
async fn zs407_rx_timeout_identifies_silent_commands_before_the_first_sweep() {
    for (command, stage) in [
        ("info", TinySaRxTimeout::IdentityEcho),
        ("version", TinySaRxTimeout::Firmware),
        ("deviceid", TinySaRxTimeout::DeviceId),
        ("rbw 10", TinySaRxTimeout::Setup),
    ] {
        let mut steps = zs407_steps();
        let index = steps.iter().position(|s| s.command == command).unwrap();
        steps.truncate(index + 1);
        steps[index].fragments.clear(); // open connection, no reply
        let (wire, audit) = Scripted::new(steps);
        let limits = zs407_timeout_limits();
        let mut adapter = TinySa::new_zs407_receive(wire, receive(), limits.clone()).unwrap();
        let started = tokio::time::Instant::now();
        assert!(matches!(
            adapter.prepare().await,
            Err(InstrumentError::Timeout)
        ));
        assert!((limits.text_timeout..limits.scan_timeout).contains(&started.elapsed()));
        assert_eq!(adapter.rx_timeout(), Some(stage));
        assert_drained(&audit);
    }
}

#[tokio::test(start_paused = true)]
async fn zs407_rx_timeout_distinguishes_blocked_write_from_missing_echo() {
    // Leave the peer open, with no space for the remainder of "info\r".
    let (wire, _peer) = tokio::io::duplex(1);
    let mut adapter = TinySa::new_zs407_receive(wire, receive(), zs407_timeout_limits()).unwrap();
    assert!(matches!(
        adapter.prepare().await,
        Err(InstrumentError::Timeout)
    ));
    assert_eq!(adapter.rx_timeout(), Some(TinySaRxTimeout::Write));
    assert!(matches!(
        adapter.prepare().await,
        Err(InstrumentError::Tainted)
    ));
}

fn zs407_timeout_survey_steps() -> Vec<Step> {
    let mut steps = zs407_steps();
    *steps.iter_mut().find(|s| s.command == "rbw 10").unwrap() = Step::ack("rbw 30");
    steps.push(Step::ack("ultra off"));
    let rows: String = (100..=245)
        .map(|mhz| format!("{} -80 0\r\n", mhz * 1_000_000))
        .collect();
    steps.push(Step::text("scan 100M 245M 146 3", &rows));
    steps
}

fn zs407_timeout_survey(wire: Scripted) -> TinySa<Scripted> {
    TinySa::new_zs407_survey(
        wire,
        100_000_000,
        390_000_000,
        1_000_000,
        30_000,
        false,
        zs407_timeout_limits(),
    )
    .unwrap()
}

#[tokio::test(start_paused = true)]
async fn zs407_rx_timeout_names_second_window_and_recovers_only_on_fresh_transport() {
    let mut steps = zs407_timeout_survey_steps();
    steps.push(Step {
        command: "scan 246M 390M 145 3".into(),
        fragments: vec![],
        eof: false,
    });
    let (wire, audit) = Scripted::new(steps);
    let mut adapter = zs407_timeout_survey(wire);
    let first = adapter.poll_spectrum().await.unwrap();
    assert_eq!(adapter.rx_timeout(), None);
    assert!(matches!(
        adapter.poll_spectrum().await,
        Err(InstrumentError::Timeout)
    ));
    assert_eq!(
        adapter.rx_timeout(),
        Some(TinySaRxTimeout::Sweep {
            pass: 1,
            window: 2,
            total: 2
        })
    );
    let before = sent(&audit);
    assert!(matches!(
        adapter.poll_spectrum().await,
        Err(InstrumentError::Tainted)
    ));
    adapter.close().await.unwrap();
    assert_eq!(sent(&audit), before);
    assert_drained(&audit);

    // The old response finishes after reopening. Synchronize only at our
    // own info echo, even when it arrives later than the short text deadline.
    let mut steps = zs407_timeout_survey_steps();
    steps[0].fragments[0].0 = Duration::from_millis(60);
    steps[0]
        .fragments
        .insert(0, (Duration::ZERO, b"390000000 -95 0\r\nch> ".to_vec()));
    let (wire, audit) = Scripted::new(steps);
    let mut fresh = zs407_timeout_survey(wire);
    let recovered = fresh.poll_spectrum().await.unwrap();
    assert_eq!(fresh.rx_timeout(), None);
    assert_eq!(recovered.settings["scan_index"], 0);
    assert_eq!(recovered.settings["scan_pass"], 1);
    assert_eq!(recovered.frequencies_hz, first.frequencies_hz);
    assert_eq!(recovered.levels, first.levels);
    assert_drained(&audit);
}

#[test]
fn zs407_survey_public_windows_validate_plan_and_zero_based_index() {
    let window =
        |index| zs407_survey_window(100_000_000, 390_000_000, 1_000_000, 30_000, false, index);
    let (first, total) = window(0).unwrap();
    assert_eq!(total, 2);
    assert_eq!(
        (first.start_hz, first.stop_hz, first.points),
        (100_000_000, 245_000_000, 146)
    );
    let (last, count) = window(1).unwrap();
    assert_eq!(count, total);
    assert_eq!(
        (last.start_hz, last.stop_hz, last.points),
        (246_000_000, 390_000_000, 145)
    );
    assert_eq!(last.rbw_hz, 30_000);
    assert!(window(total).is_err());
    assert!(window(u64::MAX).is_err());
    let high =
        |step, rbw, ultra| zs407_survey_window(5_998_000_000, 6_000_000_000, step, rbw, ultra, 0);
    assert_eq!(
        high(1_000_000, 30_000, true).unwrap().0.stop_hz,
        6_000_000_000
    );
    assert!(high(1_000_000, 30_000, false).is_err());
    assert!(high(1_000_000, 10_000, true).is_err());
    assert!(high(30_000, 30_000, true).is_err());
    assert!(high(0, 30_000, true).is_err());
}

#[tokio::test]
async fn zs407_survey_projection_preserves_window_and_recovery_but_no_unit_identifier() {
    use serde_json::json;
    let mut steps = zs407_steps();
    steps[0] = Step::text("info", "tinySA ULTRA+ ZS407\r\nprivate unit detail\r\n");
    *steps.iter_mut().find(|s| s.command == "rbw 10").unwrap() = Step::ack("rbw 30");
    steps.push(Step::ack("ultra on"));
    let scan = "scan 5998M 6G 3 3";
    steps.push(Step::text(scan, "5998M -40\r\n6G -50\r\n"));
    let full = Step::text(scan, "5998M -85\r\n5999M -81\r\n6G -90\r\n");
    steps.extend([full.clone(), full]);
    let (wire, audit) = Scripted::new(steps);
    let mut adapter = TinySa::new_zs407_survey(
        wire,
        5_998_000_000,
        6_000_000_000,
        1_000_000,
        30_000,
        true,
        IoLimits::default(),
    )
    .unwrap();
    let sample = adapter.poll_spectrum().await.unwrap();
    let state = adapter.state();
    let projected = legacy_monitoring_settings(&sample, &state, None).unwrap();
    assert_eq!(projected["device_identity"]["info"], "tinySA ULTRA+ ZS407");
    assert!(!projected.to_string().contains("synthetic-only"));
    assert!(!projected.to_string().contains("private unit detail"));
    assert!(projected["device_identity"].get("deviceid").is_none());
    assert_eq!(projected["instrument_settings"], state.settings);
    assert_eq!(projected["scan_recovery"]["received"], 2);
    assert_eq!(projected["scan_recovery"]["expected"], 3);
    for key in [
        "scan_start_hz",
        "scan_stop_hz",
        "scan_step_hz",
        "scan_index",
        "scan_total",
        "scan_pass",
        "scan_recovery",
    ] {
        assert_eq!(projected[key], sample.settings[key]);
    }
    for (key, value) in [
        ("scan_index", json!(1)),
        ("scan_total", json!(2)),
        ("scan_pass", json!(2)),
        ("sequence", json!(u64::MAX)),
        ("scan_start_hz", json!(5_997_000_000u64)),
        ("scan_stop_hz", json!(6_000_000_001u64)),
        ("scan_step_hz", json!(100_000)),
        ("scan_recovery", json!(null)),
        ("scan_rx_evidence", json!({})),
        ("unexpected", json!(true)),
    ] {
        let mut bad = sample.clone();
        bad.settings[key] = value;
        assert!(
            legacy_monitoring_settings(&bad, &state, None).is_err(),
            "{key}"
        );
    }
    for (key, value) in [
        ("reason", json!("other")),
        ("expected", json!(4)),
        ("received", json!(3)),
        ("received", json!(0)),
        ("started_at", json!("not a timestamp")),
        ("ended_at", json!("2000-01-01T00:00:00Z")),
        ("ended_at", json!("9999-01-01T00:00:00Z")),
        ("deviceid", json!("unexpected")),
    ] {
        let mut bad = sample.clone();
        bad.settings["scan_recovery"][key] = value;
        assert!(
            legacy_monitoring_settings(&bad, &state, None).is_err(),
            "{key}"
        );
    }
    for (key, value) in [
        ("ultra", json!(false)),
        ("lna", json!(true)),
        ("deviceid", json!("unexpected")),
    ] {
        let mut bad = sample.clone();
        let mut altered = state.clone();
        altered.settings[key] = value;
        bad.settings["instrument_settings"] = altered.settings.clone();
        assert!(
            legacy_monitoring_settings(&bad, &altered, None).is_err(),
            "{key}"
        );
    }
    let mut bad = sample.clone();
    bad.frequencies_hz[1] += 1;
    assert!(legacy_monitoring_settings(&bad, &state, None).is_err());
    let mut bad = sample.clone();
    bad.settings["receive_profile"] = json!(RECEIVE_PROFILE);
    bad.settings["device_identity"] =
        json!({"info":"tinySA Ultra ZS405","firmware":FIRMWARE,"deviceid":"fixture"});
    assert!(legacy_monitoring_settings(&bad, &state, None).is_err());

    let next = adapter.poll_spectrum().await.unwrap();
    let settings = legacy_monitoring_settings(&next, &adapter.state(), None).unwrap();
    assert_eq!(settings["scan_pass"], 2);
    assert!(settings.get("scan_recovery").is_none());
    assert_drained(&audit);
}

#[test]
fn zs407_fast_rbw_requires_one_mhz_steps_for_custom_ranges() {
    for step in [30_000, 100_000, 1_000_000] {
        // The 300 MHz span aligns with all three candidate steps.
        let window =
            |rbw, index| zs407_survey_window(100_000_000, 400_000_000, step, rbw, false, index);
        let (narrow, count) = window(30_000, 0).unwrap();
        assert_eq!(narrow.rbw_hz, 30_000);
        for rbw in [849_999, 850_001] {
            assert!(window(rbw, 0).is_err());
        }
        if step != 1_000_000 {
            assert!(window(850_000, 0).is_err());
            continue;
        }
        for index in 0..count {
            let (fast, total) = window(850_000, index).unwrap();
            let (regular, _) = window(30_000, index).unwrap();
            assert_eq!(total, count);
            assert_eq!(fast.rbw_hz, 850_000);
            assert_eq!(fast.start_hz, regular.start_hz);
            assert_eq!(fast.stop_hz, regular.stop_hz);
            assert_eq!(fast.points, regular.points);
        }
    }
    let config = ReceiveConfig {
        rbw_hz: 850_000,
        ..receive()
    };
    let wire = || Scripted::new(vec![]).0;
    assert!(TinySa::new_zs407_receive(wire(), config, IoLimits::default()).is_err());
    assert!(TinySa::new(wire(), config, IoLimits::default()).is_err());
    assert!(TinySa::new_for_grid(wire(), config, IoLimits::default(), true).is_err());
}

#[tokio::test]
async fn zs407_fast_rbw_is_acknowledged_and_archived_only_with_a_valid_survey() {
    let mut steps = zs407_steps();
    *steps.iter_mut().find(|s| s.command == "rbw 10").unwrap() = Step::ack("rbw 850");
    steps.push(Step::ack("ultra on"));
    steps.push(Step::text(
        "scan 5998M 6G 3 3",
        "5998M -82\r\n5999M -81\r\n6G -80\r\n",
    ));
    let (wire, audit) = Scripted::new(steps);
    let mut adapter = TinySa::new_zs407_survey(
        wire,
        5_998_000_000,
        6_000_000_000,
        1_000_000,
        850_000,
        true,
        IoLimits::default(),
    )
    .unwrap();
    let sample = adapter.poll_spectrum().await.unwrap();
    let state = adapter.state();
    let projected = legacy_monitoring_settings(&sample, &state, None).unwrap();
    assert_eq!(projected["rbw_hz"], 850_000);
    assert_eq!(projected["rbw_requested_hz"], 850_000);
    assert_eq!(projected["instrument_settings"]["rbw_hz"], 850_000);
    assert_eq!(projected["rbw_applied_state"], "unknown");
    assert_eq!(projected["scan_step_hz"], 1_000_000);
    let mut mismatched = sample.clone();
    mismatched.settings["rbw_requested_hz"] = 30_000.into();
    assert!(legacy_monitoring_settings(&mismatched, &state, None).is_err());
    let mut missing_plan = sample;
    missing_plan
        .settings
        .as_object_mut()
        .unwrap()
        .retain(|key, _| !key.starts_with("scan_"));
    assert!(legacy_monitoring_settings(&missing_plan, &state, None).is_err());
    assert_drained(&audit);
}

#[test]
fn zs407_fast_rbw_overview_spans_both_endpoints_in_exactly_35_windows() {
    let start = 100_000u64;
    let stop = 6_000_000_000u64;
    let step = 599_990u64;
    let mut next = start;
    let mut points = 0;
    for index in 0..35 {
        let (window, total) = zs407_survey_window(start, stop, step, 850_000, true, index).unwrap();
        assert_eq!(total, 35);
        assert_eq!(window.rbw_hz, 850_000);
        assert_eq!(window.points, if index < 26 { 286 } else { 285 });
        assert_eq!(window.start_hz, next);
        for offset in 0..window.points {
            assert_eq!(window.start_hz + u64::from(offset) * step, next);
            next += step;
            points += 1;
        }
        assert_eq!(window.stop_hz, next - step);
    }
    assert_eq!(points, 10_001);
    assert_eq!(next - step, stop);
    assert!(zs407_survey_window(start, stop, step, 850_000, true, 35).is_err());
    for (a, b, spacing, rbw, ultra) in [
        (start + step, stop, step, 850_000, true),
        (start, stop - step, step, 850_000, true),
        (start, stop, step * 2, 850_000, true),
        (start, stop, step, 30_000, true),
        (start, stop, step, 850_000, false),
    ] {
        assert!(zs407_survey_window(a, b, spacing, rbw, ultra, 0).is_err());
    }
}

fn priority_adapter(wire: Scripted) -> TinySa<Scripted> {
    TinySa::new_zs407_survey(
        wire,
        100_000,
        6_000_000_000,
        599_990,
        850_000,
        true,
        IoLimits::default(),
    )
    .unwrap()
}

fn priority_scan_step(index: u64, level: i32) -> Step {
    use std::fmt::Write;
    let token = |hz: u64| match hz {
        100_000 => "100k".to_owned(),
        6_000_000_000 => "6G".to_owned(),
        _ if hz.is_multiple_of(1000) => format!("{}k", hz / 1000),
        _ => hz.to_string(),
    };
    let (w, _) =
        zs407_survey_window(100_000, 6_000_000_000, 599_990, 850_000, true, index).unwrap();
    let command = format!(
        "scan {} {} {} 3",
        token(w.start_hz),
        token(w.stop_hz),
        w.points
    );
    let mut body = String::new();
    for i in 0..w.points {
        let hz = w.start_hz + u64::from(i) * 599_990;
        write!(body, "{hz} {level}\r\n").unwrap();
    }
    Step::text(&command, &body)
}

fn overview_setup() -> Vec<Step> {
    let mut steps = zs407_steps();
    *steps.iter_mut().find(|s| s.command == "rbw 10").unwrap() = Step::ack("rbw 850");
    steps.push(Step::ack("ultra on"));
    steps
}

fn priority_first_pass() -> Vec<Step> {
    let mut steps = overview_setup();
    steps.extend((0..35).map(|i| priority_scan_step(i, -80)));
    steps
}

#[tokio::test]
async fn zs407_priority_rechecks_do_not_displace_regular_windows_or_leak_identity() {
    use serde_json::json;
    let mut steps = priority_first_pass();
    for i in 0..35 {
        if matches!(i, 8 | 17 | 26) {
            let extra = priority_scan_step(34, -50);
            if i == 8 {
                steps.push(Step::text(&extra.command, "6G -59\r\n"));
            }
            steps.push(extra);
        }
        steps.push(priority_scan_step(i, -90));
    }
    let (wire, audit) = Scripted::new(steps);
    let mut adapter = priority_adapter(wire)
        .with_survey_priority(Some(6_000_000_000), 1)
        .unwrap();
    for i in 0..70 {
        let sample = adapter.poll_spectrum().await.unwrap();
        let state = adapter.state();
        let projected = legacy_monitoring_settings(&sample, &state, None).unwrap();
        assert_eq!(projected["sequence"], i + 1);
        assert_eq!(projected["scan_pass"], i / 35 + 1);
        assert_eq!(projected["scan_index"], i % 35);
        assert_eq!(sample.levels[0], if i < 35 { -80.0 } else { -90.0 });
        if !matches!(i, 43 | 52 | 61) {
            assert!(projected.get("priority_scan").is_none());
            continue;
        }
        let extra = &projected["priority_scan"];
        assert_eq!(extra["index"], 34);
        assert_eq!(extra["frequencies_hz"][284], 6_000_000_000u64);
        assert_eq!(extra["levels"][284], -50.0);
        assert_eq!(extra.get("scan_recovery").is_some(), i == 43);
        assert!(projected.get("scan_recovery").is_none());
        assert!(!projected.to_string().contains("synthetic-only"));
        for (field, bad) in [
            ("target_hz", json!(100_000)),
            ("index", json!(u64::MAX)),
            ("after_pass", json!(2)),
            ("frequencies_hz", json!([1, 2])),
            ("levels", json!([1, 2])),
            ("level_unit", json!("V")),
            ("device_identity", json!({})),
            ("instrument_settings", json!({})),
            ("interval", json!({})),
            ("scan_recovery", json!(null)),
        ] {
            let mut forged = sample.clone();
            forged.settings["priority_scan"][field] = bad;
            assert!(
                legacy_monitoring_settings(&forged, &state, None).is_err(),
                "{field}"
            );
        }
    }
    assert_drained(&audit);
}

#[tokio::test]
async fn zs407_priority_fails_closed_on_invalid_input() {
    for (hz, after) in [(99_999, 1), (6_000_000_001, 1), (100_000, 0)] {
        let (wire, audit) = Scripted::new(vec![]);
        assert!(
            priority_adapter(wire)
                .with_survey_priority(Some(hz), after)
                .is_err()
        );
        assert_drained(&audit);
    }
    let (wire, audit) = Scripted::new(vec![]);
    assert!(
        zs407_timeout_survey(wire)
            .with_survey_priority(Some(100_000_000), 1)
            .is_err()
    );
    assert_drained(&audit);
    let mut steps = priority_first_pass();
    // At offset 9 this extra response is out of range. The normal window
    // must never be requested or returned as if the extra check succeeded.
    steps.extend((0..9).map(|i| priority_scan_step(i, -90)));
    steps.push(priority_scan_step(0, -401));
    let (wire, audit) = Scripted::new(steps);
    let mut adapter = priority_adapter(wire)
        .with_survey_priority(Some(100_000), 1)
        .unwrap();
    for _ in 0..44 {
        adapter.poll_spectrum().await.unwrap();
    }
    assert!(adapter.poll_spectrum().await.is_err());
    assert!(adapter.state().restart_required);
    assert_drained(&audit);
}

fn detail_rows(start: u64) -> String {
    use std::fmt::Write;
    let mut rows = String::new();
    for i in 0..161 {
        let hz = start + i * 30_000;
        let level = if i == 80 { -55 } else { -98 };
        write!(rows, "{hz} {level}\r\n").unwrap();
    }
    rows
}

#[tokio::test]
async fn zs407_detail_preserves_overview_and_priority_with_one_owned_actor() {
    let mut steps = priority_first_pass();
    steps.extend((0..8).map(|i| priority_scan_step(i, -90)));
    steps.extend([
        Step::ack("rbw 30"),
        Step::text("scan 97600k 102400k 161 3", &detail_rows(97_600_000)),
        Step::ack("rbw 850"),
        priority_scan_step(34, -60),
        priority_scan_step(8, -91),
    ]);
    let (wire, audit) = Scripted::new(steps);
    let adapter = priority_adapter(wire)
        .with_survey_priority(Some(6_000_000_000), 1)
        .unwrap();
    let actor = TinySaActor::spawn(adapter, 1).unwrap();
    let poll = |request| async {
        let result = actor.enqueue(request).unwrap().result().await.unwrap();
        let TinySaReply::Spectrum(sample) = result else {
            panic!("expected spectrum")
        };
        sample
    };
    for _ in 0..43 {
        poll(TinySaRequest::Poll).await;
    }
    let before = actor.state();
    let detail = poll(TinySaRequest::PollZs407Detail {
        target_hz: 100_000_000,
    })
    .await;
    assert_eq!(detail.kind, SpectrumKind::RawSpectrum);
    assert_eq!(detail.level_unit, "dBm");
    assert_eq!(detail.frequencies_hz.len(), 161);
    assert_eq!(detail.frequencies_hz[80], 100_000_000);
    assert_eq!(detail.levels[80], -55.0);
    assert_eq!(detail.settings["instrument_settings"]["rbw_hz"], 30_000);
    assert_eq!(detail.settings["rbw_requested_hz"], 30_000);
    assert_eq!(detail.settings["rbw_applied_state"], "unknown");
    assert!(detail.settings.get("sequence").is_none());
    assert!(detail.settings.get("device_identity").is_none());
    assert!(!detail.settings.to_string().contains("synthetic-only"));
    assert_eq!(actor.state().settings, before.settings);
    let next = poll(TinySaRequest::Poll).await;
    let settings = legacy_monitoring_settings(&next, &actor.state(), None).unwrap();
    assert_eq!(settings["sequence"], 44);
    assert_eq!(settings["scan_pass"], 2);
    assert_eq!(settings["scan_index"], 8);
    assert_eq!(settings["rbw_requested_hz"], 850_000);
    assert_eq!(settings["priority_scan"]["index"], 34);
    assert_eq!(settings["priority_scan"]["levels"][0], -60.0);
    assert_eq!(next.levels[0], -91.0);
    assert_drained(&audit);
}

#[tokio::test]
async fn zs407_detail_shifts_the_complete_window_at_both_limits() {
    let mut steps = overview_setup();
    for (command, start) in [
        ("scan 100k 4900k 161 3", 100_000),
        ("scan 5995200k 6G 161 3", 5_995_200_000),
    ] {
        steps.extend([
            Step::ack("rbw 30"),
            Step::text(command, &detail_rows(start)),
            Step::ack("rbw 850"),
        ]);
    }
    steps.push(priority_scan_step(0, -86));
    let (wire, audit) = Scripted::new(steps);
    let mut adapter = priority_adapter(wire);
    adapter.prepare().await.unwrap();
    for (hz, first) in [(100_000, 100_000), (6_000_000_000, 5_995_200_000)] {
        let detail = adapter.poll_zs407_detail(hz).await.unwrap();
        assert_eq!(detail.frequencies_hz[0], first);
        assert_eq!(detail.frequencies_hz[160], first + 4_800_000);
        assert_eq!(detail.settings["instrument_settings"]["ultra"], true);
        let projected = zs407_detail_settings(&detail, hz).unwrap();
        assert_eq!(projected.as_object().unwrap().len(), 7);
        assert_eq!(projected["frequencies_hz"][0], first);
        assert_eq!(projected["levels"][80], -55.0);
        assert_eq!(projected["rbw_requested_hz"], 30_000);
        assert!(zs407_detail_settings(&detail, first + 1).is_none());
        let mut bad = detail.clone();
        bad.frequencies_hz[100] += 1;
        assert!(zs407_detail_settings(&bad, hz).is_none());
        let mut bad = detail.clone();
        bad.levels[1] = f64::NAN;
        assert!(zs407_detail_settings(&bad, hz).is_none());
        let mut bad = detail.clone();
        bad.settings["instrument_settings"]["deviceid"] = "private".into();
        assert!(zs407_detail_settings(&bad, hz).is_none());
        let mut bad = detail;
        bad.settings["rbw_applied_state"] = "verified".into();
        assert!(zs407_detail_settings(&bad, hz).is_none());
    }
    assert_eq!(
        adapter.poll_spectrum().await.unwrap().settings["sequence"],
        1
    );
    assert_drained(&audit);
}

#[tokio::test]
async fn zs407_detail_requires_prepared_overview_and_internal_request() {
    let (wire, audit) = Scripted::new(vec![]);
    let mut adapter = priority_adapter(wire);
    assert!(matches!(
        adapter.poll_zs407_detail(100_000).await,
        Err(InstrumentError::UnsafeState(_))
    ));
    let actor = TinySaActor::spawn(adapter, 1).unwrap();
    for target_hz in [99_999, 6_000_000_001, u64::MAX] {
        assert!(matches!(
            actor.enqueue(TinySaRequest::PollZs407Detail { target_hz }),
            Err(InstrumentError::InvalidRequest(_))
        ));
    }
    let command = TinySaRequest::PollZs407Detail { target_hz: 100_000 };
    assert!(serde_json::to_string(&command).is_err());
    let forged = serde_json::json!({"PollZs407Detail":{"target_hz":100_000}});
    assert!(serde_json::from_value::<TinySaRequest>(forged).is_err());
    assert_drained(&audit);
    let (wire, audit) = Scripted::new(zs407_timeout_survey_steps());
    let mut narrow = zs407_timeout_survey(wire);
    narrow.poll_spectrum().await.unwrap();
    assert!(matches!(
        narrow.poll_zs407_detail(100_000_000).await,
        Err(InstrumentError::InvalidRequest(_))
    ));
    assert!(!narrow.state().restart_required);
    assert_drained(&audit);
}

#[tokio::test(start_paused = true)]
async fn zs407_detail_rejects_corrupt_or_interrupted_scans_and_failed_rbw_restore() {
    let command = "scan 97600k 102400k 161 3";
    let rows = detail_rows(97_600_000);
    for (scan, restore) in [
        (Step::text(command, "97600k -70\r\n"), false),
        (
            Step::text(command, &rows.replace("100000000 -55", "100000001 -55")),
            false,
        ),
        (Step::text(command, &rows.replace("-55", "-401")), false),
        (
            Step {
                command: command.into(),
                fragments: vec![],
                eof: false,
            },
            false,
        ),
        (Step::text(command, &rows), true),
    ] {
        let mut steps = overview_setup();
        steps.extend([Step::ack("rbw 30"), scan]);
        if restore {
            steps.push(Step::text("rbw 850", "synthetic-only\r\n"));
        }
        let (wire, audit) = Scripted::new(steps);
        let mut adapter = priority_adapter(wire);
        adapter.prepare().await.unwrap();
        let err = adapter.poll_zs407_detail(100_000_000).await.unwrap_err();
        assert!(!err.to_string().contains("synthetic-only"));
        assert!(matches!(
            err,
            InstrumentError::Protocol(_) | InstrumentError::Timeout | InstrumentError::Rejected(_)
        ));
        assert!(adapter.state().restart_required);
        assert!(matches!(
            adapter.poll_spectrum().await,
            Err(InstrumentError::Tainted)
        ));
        assert_drained(&audit);
    }
}
