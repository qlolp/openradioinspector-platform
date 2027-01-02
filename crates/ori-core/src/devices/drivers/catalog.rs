//! Descriptions of the built-in adapters. Their own parsers stay
//! authoritative; the schema describes the commonly used settings.
use super::rf_explorer;
use ori_sensors::{
    ChannelDescriptor, ChannelKind, Connection, DriverDescriptor, DriverRole,
    SettingDescriptor as S, SettingKind, Validation,
};

const STANDARD_BAUD: [u32; 5] = [9600, 19200, 38400, 57600, 115200];
const SIM_MAX_HZ: u64 = 20_000_000_000;

fn analyzer(id: &str, title: &str, description: &str) -> DriverDescriptor {
    let mut d = DriverDescriptor::new(id, title, DriverRole::SpectrumAnalyzer, "dBm");
    d.description = description.into();
    d.channels = vec![ChannelDescriptor::new(
        "spectrum",
        "Spectrum",
        ChannelKind::Spectrum,
        "dBm",
    )];
    d.additional_settings = true;
    d
}

fn receiver(id: &str, title: &str, description: &str) -> DriverDescriptor {
    let mut d = DriverDescriptor::new(id, title, DriverRole::Receiver, "s_meter_count");
    d.description = description.into();
    d.channels = vec![ChannelDescriptor::new(
        "level",
        "S-meter",
        ChannelKind::ReceiverObservation,
        "s_meter_count",
    )];
    d.additional_settings = true;
    d
}

fn simulated(mut d: DriverDescriptor, seed: u64) -> DriverDescriptor {
    d.simulated = true;
    d.validation = Validation::Synthetic;
    d.settings
        .push(S::integer("seed", "Random seed", 0, 2_147_483_647).default_value(seed));
    d
}

fn serial(mut d: DriverDescriptor, default: u32, allowed: &[u32]) -> DriverDescriptor {
    d.connection = Connection::serial(default, allowed);
    let choices: Vec<u64> = allowed.iter().map(|b| u64::from(*b)).collect();
    d.settings
        .push(S::integer_choice("baud", "Baud rate", &choices).default_value(default));
    d
}

fn finish(
    mut d: DriverDescriptor,
    period: f64,
    capabilities: &[&str],
    profiles: &[&str],
) -> DriverDescriptor {
    d.settings.push(
        S::number("period_s", "Polling period", Some(0.0), Some(3600.0))
            .default_value(period)
            .unit("s"),
    );
    d.settings.push(
        S::integer("max_consecutive_errors", "Consecutive error limit", 1, 100).default_value(3),
    );
    d.capabilities = capabilities.iter().map(|c| (*c).into()).collect();
    d.profiles = profiles.iter().map(|c| (*c).into()).collect();
    d
}

fn object(key: &str, title: &str) -> S {
    S::new(key, title, SettingKind::Object)
}

pub(super) fn legacy() -> Vec<DriverDescriptor> {
    let mut tiny_sim = analyzer(
        "tinysa-sim",
        "tinySA simulator",
        "Repeatable synthetic spectrum with configurable emitters.",
    );
    tiny_sim.settings = vec![
        S::hz("start_hz", "Start frequency", 1, SIM_MAX_HZ).default_value(88_000_000),
        S::hz("stop_hz", "Stop frequency", 2, SIM_MAX_HZ).default_value(108_000_000),
        S::integer("points", "Points", 2, 4096).default_value(201),
        S::hz("rbw_hz", "RBW", 1, 1_000_000_000).default_value(10_000),
        S::number("noise_dbm", "Noise floor", None, None)
            .default_value(-100.0)
            .unit("dBm"),
        S::number("noise_sigma_db", "Noise deviation", Some(0.0), None)
            .default_value(1.5)
            .unit("dB"),
        S::new("emitters", "Emitters", SettingKind::List),
        object("scan_plan", "Scan plan"),
    ];

    let mut ar_sim = receiver(
        "ardv1-sim",
        "AR-DV1 simulator",
        "Repeatable synthetic S-meter readings.",
    );
    ar_sim.settings = vec![
        S::hz("frequency_hz", "Frequency", 1, SIM_MAX_HZ).default_value(145_500_000),
        S::text("mode", "Mode", &[]).default_value("FM"),
        S::integer("squelch", "Squelch", 0, 255)
            .default_value(10)
            .unit("s_meter_count"),
    ];

    let tiny_profiles = [
        ori_instruments::RECEIVE_PROFILE,
        ori_instruments::ZS407_RECEIVE_PROFILE,
    ];
    let mut tiny = analyzer(
        "tinysa-serial",
        "tinySA Ultra (ZS405, ZS407)",
        "Receive-only monitoring over USB serial. Ranges describe the default single window.",
    );
    tiny.settings = vec![
        S::text("receive_profile", "Receive profile", &tiny_profiles)
            .default_value(ori_instruments::RECEIVE_PROFILE),
        S::hz("start_hz", "Start frequency", 100_000, 800_000_000).default_value(88_000_000),
        S::hz("stop_hz", "Stop frequency", 100_000, 800_000_000).default_value(108_000_000),
        S::integer("points", "Points", 2, 290).default_value(201),
        S::integer_choice("rbw_hz", "RBW", &[10_000, 30_000])
            .default_value(10_000)
            .unit("Hz"),
        object("scan_plan", "Scan plan"),
        object("zs407_survey", "ZS407 survey"),
    ];

    let mut ar = receiver(
        "ardv1-serial",
        "AOR AR-DV1",
        "Receiver over USB serial. Levels stay in raw S-meter counts.",
    );
    ar.settings = vec![
        S::text(
            "receiver_profile",
            "Receiver profile",
            &["ardv1-monitor-v1"],
        ),
        S::hz("frequency_hz", "Frequency", 100_000, 1_300_000_000).default_value(145_500_000),
        S::text("mode", "Mode", &["FM", "AM"]).default_value("FM"),
        object("fast_scan", "Fast scan"),
    ];

    let mut rfe = analyzer(
        rf_explorer::ADAPTER,
        "RF Explorer 3G",
        "Spectrum analyzer over USB serial at 500000 baud.",
    );
    rfe.additional_settings = false;
    rfe.settings = vec![
        S::hz("start_hz", "Start frequency", 15_000_000, 2_700_000_000),
        S::hz("stop_hz", "Stop frequency", 15_000_000, 2_700_000_000),
        S::integer_choice("survey_step_hz", "Survey step", &[10_000]).unit("Hz"),
        S::text("detector", "Detector", &["normal"]),
        S::text("expected_usb_identity", "Expected USB identity", &[]),
        object("restore_profile", "Restore profile"),
    ];

    vec![
        finish(simulated(tiny_sim, 7), 0.25, &["scan_plan"], &[]),
        finish(simulated(ar_sim, 17), 0.25, &["tune"], &[]),
        finish(
            serial(tiny, 9600, &STANDARD_BAUD),
            0.25,
            &["scan_plan", "instrument_control"],
            &tiny_profiles,
        ),
        finish(
            serial(ar, 115200, &STANDARD_BAUD),
            0.25,
            &["tune", "fast_scan"],
            &["ardv1-monitor-v1"],
        ),
        finish(serial(rfe, 500_000, &[500_000]), 0.0, &["survey"], &[]),
    ]
}
