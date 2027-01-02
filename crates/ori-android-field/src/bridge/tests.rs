//! Scripted instrument peers on the same connected-socket boundary Kotlin supplies.
use super::Session;
use ori_instruments::{RECEIVE_PROFILE, ZS407_RECEIVE_PROFILE};
use serde_json::{Value, json};
use std::{
    io::{BufRead, BufReader, Read, Write},
    os::{fd::AsRawFd, unix::net::UnixStream},
    thread,
    time::Duration,
};

fn session(plan: Value) -> (Session, UnixStream) {
    let (socket, peer) = UnixStream::pair().unwrap();
    peer.set_read_timeout(Some(Duration::from_secs(3))).unwrap();
    (
        Session::open(socket.as_raw_fd(), &plan.to_string()).unwrap(),
        peer,
    )
}
fn next(session: &mut Session) -> Value {
    serde_json::from_str(&session.next().unwrap().unwrap()).unwrap()
}
fn command(reader: &mut BufReader<UnixStream>) -> String {
    let mut bytes = Vec::new();
    reader.read_until(b'\r', &mut bytes).unwrap();
    assert_eq!(bytes.pop(), Some(b'\r'));
    String::from_utf8(bytes).unwrap()
}

#[test]
fn validates_entire_plan_before_sending_bytes() {
    for plan in [
        json!({"kind":"ardv1_list","frequencies_hz":[100000000,900000001]}),
        json!({"kind":"ardv1_range","start_hz":90000000,"stop_hz":100000000,"step_hz":25000,"mode":"AM"}),
        json!({"kind":"rf_explorer_sweep","start_hz":90000000}),
        json!({"kind":"rf_explorer_survey","step_hz":1000}),
        json!({"kind":"tinysa_rx","start_hz":100000,"stop_hz":800000001,"points":2,"rbw_hz":10000}),
        json!({"kind":"tinysa_rx","generator":true}),
        json!({"kind":"tinysa_zs407_rx","start_hz":100000,"stop_hz":800000001,"points":2,"rbw_hz":10000}),
        json!({"kind":"tinysa_zs407_rx","start_hz":100000,"stop_hz":800000000,"points":291,"rbw_hz":10000}),
        json!({"kind":"tinysa_zs407_rx","start_hz":100000,"stop_hz":800000000,"points":2,"rbw_hz":30000,"generator":true}),
        json!({"kind":"raw_command","command":"RE1"}),
    ] {
        let (socket, mut peer) = UnixStream::pair().unwrap();
        assert!(Session::open(socket.as_raw_fd(), &plan.to_string()).is_err());
        drop(socket);
        assert_eq!(peer.read(&mut [0; 16]).unwrap(), 0);
    }
}

#[test]
fn unsupported_receiver_never_receives_result_mode_or_tune_commands() {
    let (mut session, peer) = session(json!({"kind":"ardv1_single","frequency_hz":100000000}));
    let worker = thread::spawn(move || {
        let mut io = BufReader::new(peer);
        assert_eq!(command(&mut io), "VR");
        io.get_mut().write_all(b"20VR2504A\r\n").unwrap();
        assert_eq!(command(&mut io), "RN");
        io.get_mut().write_all(b"20RN00000000\r\n").unwrap();
        assert_eq!(io.read(&mut [0; 16]).unwrap(), 0);
    });
    assert!(session.next().is_err());
    assert!(session.next().is_err());
    session.close().unwrap();
    worker.join().unwrap();
}

#[test]
fn unplug_during_identity_ends_capture_without_waiting_for_scan_timeout() {
    let (mut session, mut peer) = session(json!({"kind":"rf_explorer_sweep"}));
    let worker = thread::spawn(move || {
        let mut query = [0; 4];
        peer.read_exact(&mut query).unwrap();
        assert_eq!(&query, b"#\x04C0");
    });
    assert!(session.next().is_err());
    session.close().unwrap();
    worker.join().unwrap();
}

#[test]
fn rf_sweep_and_survey_use_readback_and_preserve_each_source_window() {
    for kind in ["rf_explorer_sweep", "rf_explorer_survey"] {
        let (mut session, mut peer) =
            session(json!({"kind":kind,"start_hz":100000000,"stop_hz":101110000}));
        let worker = thread::spawn(move || {
            let mut query = [0; 4];
            peer.read_exact(&mut query).unwrap();
            assert_eq!(&query, b"#\x04C0");
            let mut bytes=b"RF Explorer 01.34 27-Apr-22 01.04.05\r\n#C2-M:003,005,01.34\r\n#C2-F:0100000,0010000,0000,-118,0112,1,000,0015000,2700000,0600000,00015,0000,004\r\n$Sp".to_vec();
            bytes.extend_from_slice(&[149; 112]);
            bytes.extend_from_slice(b"\r\n");
            peer.write_all(&bytes).unwrap();
            assert_eq!(peer.read(&mut [0; 32]).unwrap(), 0);
        });
        let sample = next(&mut session);
        assert_eq!(sample["frequencies_hz"][111], 101110000);
        assert_eq!(sample["levels"][111], -74.5);
        assert_eq!(
            sample["settings"]["survey"]["tile"],
            if kind == "rf_explorer_survey" {
                json!(1)
            } else {
                Value::Null
            }
        );
        session.close().unwrap();
        worker.join().unwrap();
    }
}

const ULTRA: &str = "tinySA Ultra ZS405";
const PLUS: &str = "tinySA ULTRA+ ZS407";
const FW405: &str = "tinySA4_v1.4-235-gea71dfd";
const FW407_217: &str = "tinySA4_v1.4-217-gc5dd31f\r\nHW Version:V0.5.4 max2871";
const FW407_347: &str = "tinySA4_v1.4-347-gb87432b\r\nHW Version:V0.5.4 max2871";
const FW407_1510: &str = "tinySA4_v1.5-10-g8b38005\r\nHW Version:V0.5.4 max2871";

fn tiny_session(kind: &str) -> (Session, UnixStream) {
    session(json!({"kind":kind,"start_hz":100000000,"stop_hz":101000000,"points":3,"rbw_hz":10000}))
}

fn tiny_peer(
    peer: UnixStream,
    info: &'static str,
    firmware: &'static str,
    accepted: bool,
) -> thread::JoinHandle<()> {
    thread::spawn(move || {
        let mut io = BufReader::new(peer);
        for (request, body) in [
            ("info", info),
            ("version", firmware),
            ("deviceid", "synthetic"),
        ] {
            assert_eq!(command(&mut io), request);
            write!(io.get_mut(), "{request}\r\n{body}\r\nch> ").unwrap();
        }
        if accepted {
            for request in [
                "output off",
                "mode input",
                "lna off",
                "attenuate auto",
                "rbw 10",
                "calc off",
            ] {
                assert_eq!(command(&mut io), request);
                write!(io.get_mut(), "{request}\r\nch> ").unwrap();
            }
            let scan = "scan 100M 101M 3 3";
            assert_eq!(command(&mut io), scan);
            write!(
                io.get_mut(),
                "{scan}\r\n100000000 -90 0\r\n100500000 -42.5 0\r\n101000000 -80 0\r\nch> "
            )
            .unwrap();
        }
        // Neither closing nor retrying a rejected identity may write another command.
        assert_eq!(io.read(&mut [0; 32]).unwrap(), 0);
    })
}

#[test]
fn verified_tinysa_uses_only_the_monitoring_command_sequence() {
    for (kind, info, firmware, profile) in [
        ("tinysa_rx", ULTRA, FW405, RECEIVE_PROFILE),
        ("tinysa_zs407_rx", PLUS, FW407_217, ZS407_RECEIVE_PROFILE),
        ("tinysa_zs407_rx", PLUS, FW407_347, ZS407_RECEIVE_PROFILE),
        ("tinysa_zs407_rx", PLUS, FW407_1510, ZS407_RECEIVE_PROFILE),
    ] {
        let (mut session, peer) = tiny_session(kind);
        let worker = tiny_peer(peer, info, firmware, true);
        let sample = next(&mut session);
        assert_eq!(sample["settings"]["receive_profile"], profile);
        assert_eq!(
            sample["settings"]["device_identity"],
            json!({
                "info": info, "firmware": firmware.replace("\r\n", "\n"), "deviceid":"synthetic"
            })
        );
        assert_eq!(
            sample["frequencies_hz"],
            json!([100000000, 100500000, 101000000])
        );
        assert_eq!(sample["levels"], json!([-90.0, -42.5, -80.0]));
        assert_eq!(sample["level_unit"], "dBm");
        assert!(
            sample["interval"]["started_at"]
                .as_str()
                .unwrap()
                .ends_with('Z')
        );
        session.close().unwrap();
        session.close().unwrap();
        worker.join().unwrap();
    }
}

#[test]
fn tinysa_profiles_never_fall_back_or_configure_unverified_hardware() {
    for (kind, info, firmware) in [
        ("tinysa_rx", PLUS, FW407_347),
        ("tinysa_rx", PLUS, FW407_1510),
        ("tinysa_zs407_rx", ULTRA, FW405),
        ("tinysa_zs407_rx", PLUS, FW405),
        ("tinysa_zs407_rx", PLUS, "tinySA4_v1.4-347-gb87432b"),
        (
            "tinysa_zs407_rx",
            PLUS,
            "tinySA4_v1.4-347-gb87432b\r\nHW Version:V0.4.5.1",
        ),
    ] {
        let (mut session, peer) = tiny_session(kind);
        let worker = tiny_peer(peer, info, firmware, false);
        assert!(session.next().is_err());
        assert!(session.next().is_err());
        session.close().unwrap();
        worker.join().unwrap();
    }
}

fn receiver_peer(peer: UnixStream) -> thread::JoinHandle<()> {
    thread::spawn(move || {
        let mut io = BufReader::new(peer);
        for (request, reply) in [
            ("VR", "VR2504A"),
            ("RN", "RN09520001"),
            ("RE1", "20"),
            ("VR", "20VR2504A"),
            ("RN", "20RN09520001"),
        ] {
            assert_eq!(command(&mut io), request);
            writeln!(io.get_mut(), "{reply}\r").unwrap();
        }
        let mut frequency = String::new();
        loop {
            let request = command(&mut io);
            let reply = match request.as_str() {
                "VFA" | "MD0F0" | "EX" => "20".to_string(),
                "RX" => format!("20RX VFA {frequency} ST025.00 MD0F0 LM1231"),
                rf if rf.starts_with("RF") => {
                    frequency = rf.to_owned();
                    "20".to_owned()
                }
                _ => panic!("unexpected command {request}"),
            };
            writeln!(io.get_mut(), "{reply}\r").unwrap();
            if request == "EX" {
                break;
            }
        }
    })
}

#[test]
fn receiver_list_repeats_in_order_and_preserves_s_meter_and_readback() {
    let hz = [100000000, 100500000, 100100000];
    let (mut session, peer) =
        session(json!({"kind":"ardv1_list","frequencies_hz":hz,"settle_ms":0,"continuous":true}));
    let worker = receiver_peer(peer);
    for i in 0..6 {
        let sample = next(&mut session);
        assert_eq!(sample["frequency_hz"], hz[i % 3]);
        assert_eq!(sample["metadata"]["scan_pass"], i / 3 + 1);
        assert_eq!(sample["metadata"]["scan_index"], i % 3);
        assert_eq!(sample["metadata"]["frequency_readback"], true);
        assert_eq!(sample["level_unit"], "s_meter_count");
        assert_eq!(sample["level"], 123);
    }
    session.close().unwrap();
    worker.join().unwrap();
}

#[test]
fn receiver_range_crosses_a_chunk_boundary_with_no_missing_or_duplicate_observations() {
    let start = 100000000;
    let step = 1000;
    let stop = start + 1000 * step - 10; // Final partial interval is exactly the requested endpoint.
    let (mut session, peer) = session(
        json!({"kind":"ardv1_range","start_hz":start,"stop_hz":stop,"step_hz":step,"settle_ms":0}),
    );
    let worker = receiver_peer(peer);
    for i in 0..=1000 {
        let sample = next(&mut session);
        assert_eq!(sample["frequency_hz"], (start + i * step).min(stop));
        assert_eq!(sample["metadata"]["scan_index"], i);
        assert_eq!(sample["metadata"]["scan_total"], 1001);
        assert_eq!(sample["metadata"]["scan_chunk_index"], i32::from(i >= 999));
        assert_eq!(sample["metadata"]["scan_chunk_total"], 2);
    }
    assert!(session.next().unwrap().is_none());
    session.close().unwrap();
    worker.join().unwrap();
}

#[test]
fn complete_synthetic_field_survey_passes_cover_both_requested_grids() {
    for (start, stop, tiles, overlap) in [
        (100_000_000u64, 400_000_000u64, 268u64, 15),
        (15_000_000, 2_700_000_000, 2398, 75),
    ] {
        let (mut session, mut peer) = session(
            json!({"kind":"rf_explorer_survey","start_hz":start,"stop_hz":stop,"step_hz":10000}),
        );
        let worker = thread::spawn(move || {
            let mut query = [0; 4];
            peer.read_exact(&mut query).unwrap();
            assert_eq!(&query, b"#\x04C0");
            peer.write_all(b"RF Explorer 01.34 27-Apr-22 01.04.05\r\n#C2-M:003,005,01.34\r\n#C2-F:0015000,1000000,-005,-119,0112,1,000,0015000,2700000,0600000,00030,-003,004\r\n").unwrap();
            for tile in 0..tiles {
                let hz = (start + tile * 1_120_000).min(stop - 1_110_000);
                let mut command = [0; 32];
                peer.read_exact(&mut command).unwrap();
                assert_eq!(
                    command.as_slice(),
                    format!(
                        "#\x20C2-F:{:07},{:07},-005,-119",
                        hz / 1000,
                        (hz + 1_110_000) / 1000
                    )
                    .as_bytes()
                );
                let mut bytes=format!("#C2-F:{:07},0010000,-005,-119,0112,1,000,0015000,2700000,0600000,00015,-003,004\r\n$Sp",hz/1000).into_bytes();
                bytes.extend_from_slice(&[144; 112]);
                bytes.extend_from_slice(b"\r\n");
                peer.write_all(&bytes).unwrap();
            }
        });
        let mut seen = vec![false; ((stop - start) / 10_000 + 1) as usize];
        let mut duplicates = 0;
        for tile in 1..=tiles {
            let sample = next(&mut session);
            let survey = &sample["settings"]["survey"];
            assert_eq!(survey["pass"], 1);
            assert_eq!(survey["tile"], tile);
            assert_eq!(survey["tiles"], tiles);
            let frequencies = sample["frequencies_hz"].as_array().unwrap();
            assert_eq!(frequencies.len(), 112);
            for frequency in frequencies {
                let offset = frequency.as_u64().unwrap() - start;
                assert!(offset.is_multiple_of(10_000));
                duplicates += u64::from(std::mem::replace(
                    &mut seen[(offset / 10_000) as usize],
                    true,
                ));
            }
        }
        assert!(seen.into_iter().all(|covered| covered));
        assert_eq!(duplicates, overlap);
        session.close().unwrap();
        worker.join().unwrap();
    }
}

fn zs407_survey() -> Value {
    json!({"kind":"tinysa_zs407_survey", "start_hz":5_998_000_000u64,
        "stop_hz":6_000_000_000u64, "step_hz":1_000_000, "rbw_hz":30_000, "ultra":true})
}

#[test]
fn zs407_survey_rejects_invalid_or_implicit_plans_before_io() {
    let mut missing = zs407_survey();
    missing.as_object_mut().unwrap().remove("ultra");
    let mut plans = vec![missing];
    for (field, value) in [
        ("start_hz", json!(0)),
        ("start_hz", json!(6_000_000_000u64)),
        ("start_hz", json!(u64::MAX)),
        ("start_hz", json!(5_998_000_001u64)),
        ("stop_hz", json!(6_001_000_000u64)),
        ("step_hz", json!(0)),
        ("step_hz", json!(10_000)),
        ("rbw_hz", json!(10_000)),
        ("ultra", json!(false)),
        ("ultra", Value::Null),
        ("points", json!(3)),
        ("generator", json!(true)),
    ] {
        let mut plan = zs407_survey();
        plan[field] = value;
        plans.push(plan);
    }
    let mut low = zs407_survey();
    low["start_hz"] = json!(799_000_000);
    low["stop_hz"] = json!(800_000_000);
    plans.push(low);
    for plan in plans {
        let (socket, mut peer) = UnixStream::pair().unwrap();
        assert!(
            Session::open(socket.as_raw_fd(), &plan.to_string()).is_err(),
            "{plan}"
        );
        drop(socket);
        assert_eq!(peer.read(&mut [0; 16]).unwrap(), 0);
    }
}

fn survey_setup(io: &mut BufReader<UnixStream>, ultra: bool) {
    for (request, body) in [
        ("info", PLUS),
        ("version", FW407_347),
        ("deviceid", "synthetic"),
    ] {
        assert_eq!(command(io), request);
        write!(io.get_mut(), "{request}\r\n{body}\r\nch> ").unwrap();
    }
    for request in [
        "output off",
        "mode input",
        "lna off",
        "attenuate auto",
        "rbw 30",
        "calc off",
    ] {
        assert_eq!(command(io), request);
        write!(io.get_mut(), "{request}\r\nch> ").unwrap();
    }
    assert_eq!(command(io), if ultra { "ultra on" } else { "ultra off" });
}

#[test]
fn silent_zs407_is_reported_as_a_missing_identity_echo_without_retry() {
    let (mut handle, mut peer) = session(zs407_survey());
    let error = handle.next().unwrap_err();
    assert_eq!(error.kind(), std::io::ErrorKind::TimedOut);
    assert!(error.to_string().contains("не получено эхо info"));
    assert!(handle.next().is_err());
    handle.close().unwrap();
    let mut sent = Vec::new();
    peer.read_to_end(&mut sent).unwrap();
    assert_eq!(sent, b"info\r");
}

#[test]
fn missing_sweep_identifies_the_attempted_pass_and_window() {
    let message = super::timeout_message(ori_instruments::TinySaRxTimeout::Sweep {
        pass: 12,
        window: 24,
        total: 25,
    });
    assert!(message.contains("чтение спектра, проход 12, окно 24 из 25"));
}

#[test]
fn zs407_survey_requires_identity_and_ultra_ack_before_scanning() {
    for (model, firmware) in [(ULTRA, FW405), (PLUS, "tinySA4_v1.4-347-gb87432b")] {
        let (mut session, peer) = session(zs407_survey());
        let worker = tiny_peer(peer, model, firmware, false);
        assert!(session.next().is_err());
        session.close().unwrap();
        worker.join().unwrap();
    }
    let (mut session, peer) = session(zs407_survey());
    let worker = thread::spawn(move || {
        let mut io = BufReader::new(peer);
        survey_setup(&mut io, true);
        io.get_mut()
            .write_all(b"ultra on\r\nerror\r\nch> ")
            .unwrap();
        assert_eq!(io.read(&mut [0; 16]).unwrap(), 0);
    });
    assert!(session.next().is_err());
    assert!(session.next().is_err());
    session.close().unwrap();
    worker.join().unwrap();
}

#[test]
fn zs407_survey_checks_every_frequency_through_six_ghz() {
    for (rows, valid) in [
        ("5998000000 -70 0\r\n5.999G -65 0\r\n6G -80 0", true),
        ("5998000000 -70\r\n5999000001 -65\r\n6G -80", false),
        ("5998000000 -70\r\n5.9990000001G -65\r\n6G -80", false),
        ("", false),
        ("5998000000 -70\r\n5998000000 -75", false),
        ("6G -80\r\n5.999G -65", false),
        ("5998000000 -70\r\n5999000001 -65", false),
        ("5998000000 -70\r\n6001M -80", false),
        ("5998000000 -70\r\n5.999G NaN", false),
        ("5998000000 -70\r\nch> \r\n6G -80", false),
        ("5998000000 -70\r\n5.999G -65\r\n6G -80\r\n6G -81", false),
        ("5998000000 -70\r\n5.999G -65\r\n5999999999 -80", false),
        ("1703032704 -70\r\n1704032704 -65\r\n1705032704 -80", false),
        ("5998000000 -70\r\n5.999G NaN\r\n6G -80", false),
    ] {
        let (mut session, peer) = session(zs407_survey());
        let worker = thread::spawn(move || {
            let mut io = BufReader::new(peer);
            survey_setup(&mut io, true);
            io.get_mut().write_all(b"ultra on\r\nch> ").unwrap();
            let scan = "scan 5998M 6G 3 3";
            assert_eq!(command(&mut io), scan);
            write!(io.get_mut(), "{scan}\r\n{rows}\r\nch> ").unwrap();
            assert_eq!(io.read(&mut [0; 16]).unwrap(), 0);
        });
        if valid {
            let sample = next(&mut session);
            assert_eq!(
                sample["frequencies_hz"],
                json!([5_998_000_000u64, 5_999_000_000u64, 6_000_000_000u64])
            );
            assert_eq!(sample["levels"], json!([-70.0, -65.0, -80.0]));
            let settings = &sample["settings"];
            assert_eq!(settings["receive_profile"], ZS407_RECEIVE_PROFILE);
            assert_eq!(settings["instrument_settings"]["ultra"], true);
            assert_eq!(settings["scan_index"], 0);
            assert_eq!(settings["scan_total"], 1);
            assert_eq!(settings["scan_pass"], 1);
            assert_eq!(settings["scan_stop_hz"], 6_000_000_000u64);
        } else {
            assert!(session.next().is_err(), "{rows}");
            assert!(session.next().is_err());
        }
        session.close().unwrap();
        worker.join().unwrap();
    }
}

fn assert_scan_recovery(sample: &Value, received: u64, expected: u64) {
    let recovery = &sample["settings"]["scan_recovery"];
    assert_eq!(recovery["reason"], "short_scan");
    assert_eq!(recovery["received"], received);
    assert_eq!(recovery["expected"], expected);
    for key in ["started_at", "ended_at"] {
        assert!(recovery[key].as_str().unwrap().ends_with('Z'));
    }
    let rejected: ori_instruments::OperationInterval =
        serde_json::from_value(recovery.clone()).unwrap();
    let accepted: ori_instruments::OperationInterval =
        serde_json::from_value(sample["interval"].clone()).unwrap();
    assert!(rejected.started_at <= rejected.ended_at);
    assert!(rejected.ended_at <= accepted.started_at);
    assert!(accepted.started_at <= accepted.ended_at);
}

#[test]
fn zs407_survey_remeasures_missing_middle_at_six_ghz_only_once() {
    for complete in [true, false] {
        let (mut session, peer) = session(zs407_survey());
        let worker = thread::spawn(move || {
            let mut io = BufReader::new(peer);
            survey_setup(&mut io, true);
            io.get_mut().write_all(b"ultra on\r\nch> ").unwrap();
            let scan = "scan 5998M 6G 3 3";
            assert_eq!(command(&mut io), scan);
            write!(io.get_mut(), "{scan}\r\n5998000000 -70\r\n6G -80\r\nch> ").unwrap();
            assert_eq!(command(&mut io), scan);
            let retry = if complete {
                "5998000000 -91\r\n5.999G -92\r\n6G -93"
            } else {
                // Complementary fragments must never be combined into one sweep.
                "5.999G -92"
            };
            write!(io.get_mut(), "{scan}\r\n{retry}\r\nch> ").unwrap();
            assert_eq!(io.read(&mut [0; 16]).unwrap(), 0);
        });
        if complete {
            let sample = next(&mut session);
            assert_scan_recovery(&sample, 2, 3);
            assert_eq!(sample["settings"]["sequence"], 1);
            assert_eq!(sample["settings"]["scan_index"], 0);
            assert_eq!(sample["settings"]["scan_pass"], 1);
            assert_eq!(
                sample["frequencies_hz"],
                json!([5_998_000_000u64, 5_999_000_000u64, 6_000_000_000u64])
            );
            assert_eq!(sample["levels"], json!([-91.0, -92.0, -93.0]));
        } else {
            assert!(session.next().is_err());
            assert!(session.next().is_err());
        }
        session.close().unwrap();
        worker.join().unwrap();
    }
}

#[test]
fn zs407_survey_never_retries_on_timeout_without_a_complete_prompt() {
    // Give the actual bridge a short scan deadline without changing production limits.
    let (socket, peer) = UnixStream::pair().unwrap();
    socket.set_nonblocking(true).unwrap();
    peer.set_read_timeout(Some(Duration::from_secs(3))).unwrap();
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .unwrap();
    let stream = {
        let _entered = runtime.enter();
        tokio::net::UnixStream::from_std(socket).unwrap()
    };
    let limits = ori_instruments::IoLimits {
        scan_timeout: Duration::from_millis(200),
        ..Default::default()
    };
    let adapter = ori_instruments::TinySa::new_zs407_survey(
        stream,
        5_998_000_000,
        6_000_000_000,
        1_000_000,
        30_000,
        true,
        limits,
    )
    .unwrap();
    let mut session = Session {
        runtime,
        capture: crate::Capture::Tiny(Box::new(adapter)),
        failed: false,
    };
    let worker = thread::spawn(move || {
        let mut io = BufReader::new(peer);
        survey_setup(&mut io, true);
        io.get_mut().write_all(b"ultra on\r\nch> ").unwrap();
        let scan = "scan 5998M 6G 3 3";
        assert_eq!(command(&mut io), scan);
        write!(io.get_mut(), "{scan}\r\n5998000000 -70\r\n6G -80\r\nch>").unwrap();
        assert_eq!(io.read(&mut [0; 16]).unwrap(), 0);
    });
    let error = session.next().unwrap_err();
    assert_eq!(error.kind(), std::io::ErrorKind::TimedOut);
    assert!(session.next().is_err());
    session.close().unwrap();
    worker.join().unwrap();
}

#[test]
fn zs407_survey_repeats_whole_pass_without_duplicates_or_gaps() {
    let mut plan = zs407_survey();
    plan["start_hz"] = json!(100_000_000);
    plan["stop_hz"] = json!(390_000_000);
    plan["ultra"] = json!(false);
    let (mut session, peer) = session(plan);
    let worker = thread::spawn(move || {
        let mut io = BufReader::new(peer);
        survey_setup(&mut io, false);
        io.get_mut().write_all(b"ultra off\r\nch> ").unwrap();
        for pass in 1..=2 {
            for (first, last) in [(100, 245), (246, 390)] {
                let scan = format!("scan {first}M {last}M {} 3", last - first + 1);
                assert_eq!(command(&mut io), scan);
                if pass == 1 && first == 246 {
                    // Even a single interior point is a valid strict subset.
                    write!(io.get_mut(), "{scan}\r\n270000000 -41 0\r\nch> ").unwrap();
                    assert_eq!(command(&mut io), scan);
                }
                let rows = (first..=last)
                    .map(|mhz| format!("{} -80 0\r\n", mhz * 1_000_000))
                    .collect::<String>();
                write!(io.get_mut(), "{scan}\r\n{rows}ch> ").unwrap();
            }
        }
        assert_eq!(io.read(&mut [0; 16]).unwrap(), 0);
    });
    for pass in 1..=2 {
        let mut frequencies = Vec::new();
        for index in 0..2 {
            let sample = next(&mut session);
            frequencies.extend(
                sample["frequencies_hz"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .map(|v| v.as_u64().unwrap()),
            );
            let settings = &sample["settings"];
            if pass == 1 && index == 1 {
                assert_scan_recovery(&sample, 1, 145);
                assert_eq!(sample["levels"], json!(vec![-80.0; 145]));
            } else {
                assert!(settings.get("scan_recovery").is_none());
            }
            assert_eq!(settings["instrument_settings"]["ultra"], false);
            assert_eq!(settings["scan_index"], index);
            assert_eq!(settings["scan_total"], 2);
            assert_eq!(settings["scan_pass"], pass);
            assert_eq!(settings["scan_start_hz"], 100_000_000);
            assert_eq!(settings["scan_step_hz"], 1_000_000);
            assert_eq!(settings["sequence"], (pass - 1) * 2 + index + 1);
        }
        assert_eq!(
            frequencies,
            (100..=390).map(|i| i * 1_000_000u64).collect::<Vec<_>>()
        );
    }
    session.close().unwrap();
    worker.join().unwrap();
}
