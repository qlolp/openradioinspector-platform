//! Site rules are independent of background learning. One policy is bound to
//! one survey window and an immutable, validated rule list for a worker run.
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum RuleKind {
    Allowed,
    Watch,
    Limit,
    Immediate,
}

#[derive(Clone, Debug, PartialEq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Rule {
    pub(crate) name: String,
    pub(crate) kind: RuleKind,
    pub(crate) start_hz: u64,
    pub(crate) stop_hz: u64,
    pub(crate) limit_dbm: f64,
}

pub(crate) fn valid_rules(rules: &[Rule]) -> bool {
    rules.len() <= 32
        && rules.iter().all(|r| {
            !r.name.trim().is_empty()
                && r.name.chars().count() <= 64
                && !r.name.chars().any(char::is_control)
                && r.start_hz >= 100_000
                && r.start_hz <= r.stop_hz
                && r.stop_hz <= 6_000_000_000
                && (-160.0..=0.0).contains(&r.limit_dbm)
        })
}

#[derive(Clone, Default)]
pub(crate) struct Policy {
    limits: Vec<History>,
}

#[derive(Clone, Default)]
struct History {
    last: u64,
    mask: u8,
    visits: u8,
    active_since: Option<u64>,
    announced_peak: Option<(u64, String)>,
}

impl History {
    // Invalid or unobserved windows create a gap rather than a quiet visit.
    // Keep open incidents across a gap, but never qualify or close across one.
    fn visit(&mut self, pass: u64, hit: bool, immediate: bool) -> Option<(bool, u64)> {
        if pass <= self.last {
            return None;
        }
        if pass - self.last != 1 {
            self.mask = 0;
            self.visits = 0;
            self.announced_peak = None;
        }
        self.last = pass;
        self.mask = (self.mask << 1 | u8::from(hit)) & 15;
        self.visits = (self.visits + 1).min(4);
        if let Some(first) = self.active_since {
            if self.visits >= 2 && self.mask & 3 == 0 {
                self.active_since = None;
                return Some((false, first));
            }
        } else if hit && (immediate || self.mask.count_ones() >= 3) {
            let first = pass - u64::from(self.mask.ilog2());
            self.active_since = Some(first);
            return Some((true, first));
        }
        None
    }
}

impl Policy {
    pub(crate) fn apply(
        &mut self,
        rules: &[Rule],
        pass: u64,
        hz: &[u64],
        levels: &[f64],
        rbw: u32,
        events: &mut Vec<Value>,
    ) {
        for event in &mut *events {
            annotate(event, rules, rbw);
        }
        if rules.is_empty()
            || hz.len() != levels.len()
            || !hz.windows(2).all(|p| p[0] < p[1])
            || !levels.iter().all(|v| v.is_finite())
        {
            return;
        }
        self.limits.resize_with(rules.len(), History::default);
        for (i, rule) in rules.iter().enumerate() {
            if !matches!(rule.kind, RuleKind::Limit | RuleKind::Immediate) {
                continue;
            }
            let start = hz.partition_point(|&f| f < rule.start_hz);
            let end = hz.partition_point(|&f| f <= rule.stop_hz);
            // An unmeasured rule interval cannot provide evidence either way.
            let Some(peak) = (start..end).max_by(|&a, &b| levels[a].total_cmp(&levels[b])) else {
                continue;
            };
            let history = &mut self.limits[i];
            let immediate = rule.kind == RuleKind::Immediate;
            let transition = history.visit(pass, levels[peak] >= rule.limit_dbm, immediate);
            if let Some((raised, _)) = transition {
                history.announced_peak = events
                    .iter()
                    .find(|e| {
                        raised
                            && e["hz"].as_u64() == Some(hz[peak])
                            && matches!(
                                e["kind"].as_str(),
                                Some("new" | "repeat" | "persistent" | "confirmed" | "changed")
                            )
                    })
                    .and_then(|e| e["id"].as_str())
                    .map(|id| (hz[peak], id.to_owned()));
            }
            // An immediate alarm may precede a detector confirmation. Keep
            // the evidence but do not ring twice for the same episode/peak.
            if let Some((frequency, id)) = &history.announced_peak {
                for event in &mut *events {
                    if event["hz"].as_u64() == Some(*frequency)
                        && event["id"].as_str() == Some(id.as_str())
                        && matches!(
                            event["kind"].as_str(),
                            Some("persistent" | "confirmed" | "changed")
                        )
                        && event["priority"] == "review"
                    {
                        event["sound"] = json!(false);
                    }
                }
            }
            let Some((raised, first)) = transition else {
                continue;
            };
            let (source, hint) = hypothesis(hz[peak], 0, rbw, false);
            let why = limit_reason(raised, immediate);
            // During training the only reference available is the absolute
            // site limit. Do not report the rule's span as a signal width.
            events.push(json!({
                "kind": if raised { "rule" } else { "resolved" },
                "id": format!("rule-{i}-{first}"),
                "hz": hz[peak], "start_hz": hz[peak], "stop_hz": hz[peak],
                "level_dbm": levels[peak], "reference_dbm": rule.limit_dbm,
                "threshold_dbm": rule.limit_dbm, "first_pass": first,
                "hits": history.mask.count_ones(), "mask": history.mask, "visits": history.visits,
                "priority": if raised { "alarm" } else { "info" }, "sound": raised,
                "source": source, "reason": format!("{why} {hint}"), "rule": rule.name
            }));
            if !raised {
                // Retain the final mask on the closing event only.
                history.mask = 0;
                history.visits = 0;
            }
        }
    }
}

fn limit_reason(raised: bool, immediate: bool) -> &'static str {
    match (raised, immediate) {
        (false, _) => "Две проверки подряд ниже лимита.",
        (true, true) => "При первом достижении лимита действует немедленная тревога.",
        (true, false) => {
            "В заданной полосе лимит достигнут минимум три раза за последние проверки."
        }
    }
}

fn annotate(event: &mut Value, rules: &[Rule], rbw: u32) {
    describe(event, rules, rbw, None);
}

fn describe(event: &mut Value, rules: &[Rule], rbw: u32, detail: Option<&Value>) {
    if !event.is_object() {
        return;
    }
    let kind = event["kind"].as_str().unwrap_or_default();
    let peak = event["hz"].as_u64().unwrap_or_default();
    let width = event["stop_hz"]
        .as_u64()
        .unwrap_or(peak)
        .saturating_sub(event["start_hz"].as_u64().unwrap_or(peak));
    let confirmed = matches!(kind, "persistent" | "confirmed" | "changed");
    let (source, hint) = match kind {
        "reception" => (
            "Возможно изменение условий приёма".to_owned(),
            "Ослабли сразу несколько пиков. Проверьте антенну и приёмник.",
        ),
        "masked" => (
            "Пик может быть скрыт шумом".to_owned(),
            "Рост местного фона мешает подтвердить исчезновение.",
        ),
        _ => classify(
            detail.and_then(|d| d["peak_hz"].as_u64()).unwrap_or(peak),
            width,
            rbw,
            confirmed,
            detail.and_then(|d| d["shape"].as_str()),
        ),
    };
    if kind == "rule" {
        // An immediate rule fires on the very first hit. A regular limit
        // must have at least three. Preserve that original decision.
        let why = limit_reason(true, event["hits"] == 1);
        event["source"] = json!(source);
        event["reason"] = json!(format!("{why} {hint}"));
        return;
    }
    // Watch takes precedence, then the narrowest interval. Frequency matches
    // are context only; no rule here can hide a detector observation.
    let matched = rules
        .iter()
        .filter(|r| {
            matches!(r.kind, RuleKind::Allowed | RuleKind::Watch)
                && (r.start_hz..=r.stop_hz).contains(&peak)
                && kind != "reception"
        })
        .min_by_key(|r| (r.kind != RuleKind::Watch, r.stop_hz - r.start_hz));
    let outside = if matched.is_some_and(|r| {
        detail
            .and_then(|d| d["peak_hz"].as_u64())
            .is_some_and(|hz| !(r.start_hz..=r.stop_hz).contains(&hz))
    }) {
        " Уточнённый пик за её пределами."
    } else {
        ""
    };
    let reason = match matched {
        Some(r) if r.kind == RuleKind::Watch => {
            if confirmed {
                event["kind"] = json!("changed");
            }
            format!(
                "Обзорная точка в контролируемой полосе «{}».{outside} {hint}",
                r.name
            )
        }
        Some(r) => format!(
            "Обзорная точка в разрешённой полосе «{}».{outside} Источник не проверен. {hint}",
            r.name
        ),
        None => hint.to_owned(),
    };
    event["source"] = json!(source);
    event["reason"] = json!(reason);
    event["rule"] = json!(matched.map_or("", |r| r.name.as_str()));
}

/// Re-evaluate the band at the measured fine maximum. A detailed look
/// describes the visible feature only, never a protocol or a rule match.
pub(super) fn refine(event: &mut Value, detail: &Value, rules: &[Rule]) {
    if detail["status"] == "peak" {
        describe(event, rules, 850_000, Some(detail));
    }
}

fn hypothesis(peak: u64, width: u64, rbw: u32, confirmed: bool) -> (String, &'static str) {
    classify(peak, width, rbw, confirmed, None)
}

fn classify(
    peak: u64,
    width: u64,
    rbw: u32,
    confirmed: bool,
    shape: Option<&str>,
) -> (String, &'static str) {
    let plan = ori_guard::band_plan(peak, peak).unwrap_or(Value::Null);
    let bands = plan["items"].as_array().map_or(&[][..], Vec::as_slice);
    let has = |kind: &str| {
        bands.iter().any(|band| {
            band["kinds"]
                .as_array()
                .is_some_and(|kinds| kinds.iter().any(|k| k == kind))
        })
    };
    if shape == Some("compact") && has("short_range") && !has("wifi") {
        if has("broadcast") {
            return (
                "Возможно FM-вещание или беспроводное аудио".into(),
                "На частоте уточнённого пика возможны оба применения. По ширине участка их не различить.",
            );
        }
        if (433_050_000..=434_790_000).contains(&peak)
            || (863_000_000..=870_000_000).contains(&peak)
        {
            return (
                "Возможен датчик или телеметрия".into(),
                "В полосе устройств малого радиуса действия выделился узкий пик. Возможны и другие источники.",
            );
        }
    }
    if has("wifi") {
        if shape == Some("compact") {
            return (
                "Узкий пик в общей полосе беспроводных сетей".into(),
                "Отдельный пик может быть частью широкой передачи. Для вывода о Wi-Fi данных мало.",
            );
        }
        if shape == Some("band") && has("bluetooth") {
            return (
                "Возможна передача малого радиуса действия".into(),
                "В общей полосе 2,4 ГГц виден пик шириной менее 1 МГц. Различить Bluetooth, Zigbee и другие протоколы по нему нельзя.",
            );
        }
        if confirmed && (8_000_000..=45_000_000).contains(&width) && width >= 4 * u64::from(rbw) {
            return (
                "Возможна сеть Wi-Fi".to_owned(),
                "Совпала полоса, широкий участок повторяется. Возможны одновременные передачи. Уверенность низкая.",
            );
        }
        let label = if has("bluetooth") {
            "Возможны Wi-Fi, Bluetooth, Zigbee или Thread"
        } else {
            "Возможна беспроводная сеть, включая Wi-Fi"
        };
        return (
            label.to_owned(),
            "Совпала только полоса. Протокол не определён.",
        );
    }
    if has("satellite_navigation") {
        return (
            "Полоса спутниковой навигации".to_owned(),
            "Совпала только полоса. Причину изменения и влияние на навигацию по уровню определить нельзя.",
        );
    }
    let labels = bands
        .iter()
        .filter_map(|band| band["label"].as_str())
        .take(2)
        .collect::<Vec<_>>();
    if labels.is_empty() {
        (
            "Источник неизвестен".into(),
            "В справочнике нет совпадения.",
        )
    } else {
        (
            format!("Возможные применения — {}", labels.join(", ")),
            "Это подсказка по частоте. Устройство не установлено.",
        )
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const HZ: u64 = 2_442_000_000;

    fn rule(kind: RuleKind) -> Rule {
        Rule {
            name: "Тест".into(),
            kind,
            start_hz: HZ,
            stop_hz: HZ,
            limit_dbm: -60.0,
        }
    }

    fn check(p: &mut Policy, kind: RuleKind, pass: u64, level: f64) -> Vec<Value> {
        let mut events = Vec::new();
        p.apply(
            &[rule(kind)],
            pass,
            &[HZ - 10, HZ, HZ + 10],
            &[-45.0, level, -45.0],
            30_000,
            &mut events,
        );
        events
    }

    #[test]
    fn validated_policy_is_bounded_and_strict() {
        let mut r = rule(RuleKind::Allowed);
        r.name = "Я".repeat(64);
        assert!(valid_rules(&vec![r.clone(); 32]));
        assert!(!valid_rules(&vec![r.clone(); 33]));
        let mut obj = json!(r);
        obj["extra"] = json!(false);
        assert!(serde_json::from_value::<Rule>(obj).is_err());
        assert!(serde_json::from_str::<RuleKind>(r#""allow_all""#).is_err());
        for name in [" ".to_owned(), "а".repeat(65), "a\nb".to_owned()] {
            r.name = name;
            assert!(!valid_rules(std::slice::from_ref(&r)));
        }
        r = rule(RuleKind::Limit);
        for dbm in [-161.0, 0.1, f64::NAN] {
            r.limit_dbm = dbm;
            assert!(!valid_rules(std::slice::from_ref(&r)));
        }
        r.limit_dbm = 0.0;
        for (start, stop) in [(99_999, HZ), (HZ, 6_000_000_001), (HZ, HZ - 1)] {
            r.start_hz = start;
            r.stop_hz = stop;
            assert!(!valid_rules(std::slice::from_ref(&r)));
        }
    }

    #[test]
    fn rules_during_learning_match_only_covered_samples() {
        let mut p = Policy::default();
        let mut events = vec![];
        let laws = [rule(RuleKind::Allowed), rule(RuleKind::Immediate)];
        p.apply(
            &laws,
            1,
            &[HZ - 1, HZ + 1],
            &[-42., -42.],
            30_000,
            &mut events,
        );
        assert!(events.is_empty());
        p.apply(&laws, 2, &[HZ, HZ + 1], &[-60., -34.], 30_000, &mut events);
        assert_eq!(events.len(), 1);
        let e = &events[0];
        assert_eq!(e["hz"], HZ);
        assert_eq!(e["level_dbm"], -60.0);
        assert_eq!(e["first_pass"], 2);
        assert_eq!(e["visits"], 1);
        assert_eq!(e["rule"], "Тест");
        assert_eq!(e["kind"], "rule");
        assert_eq!(e["priority"], "alarm");
        assert_eq!(e["sound"], true);
    }

    #[test]
    fn three_in_four_deduplicates_closes_and_opens_a_fresh_incident() {
        let mut p = Policy::default();
        let mut next =
            |pass, hit| check(&mut p, RuleKind::Limit, pass, if hit { -51. } else { -75. });
        assert!(next(1, true).is_empty());
        assert!(next(2, false).is_empty());
        assert!(next(3, true).is_empty());
        assert!(next(3, true).is_empty());
        let alert = next(4, true);
        assert_eq!(alert[0]["mask"], 0b1011);
        assert_eq!(alert[0]["hits"], 3);
        assert_eq!(alert[0]["first_pass"], 1);
        assert!(next(5, true).is_empty());
        assert!(next(6, false).is_empty());
        assert!(next(7, true).is_empty());
        assert!(next(8, false).is_empty());
        let closed = next(9, false);
        assert_eq!(closed[0]["kind"], "resolved");
        assert_eq!(closed[0]["id"], alert[0]["id"]);
        assert_eq!(closed[0]["mask"], 0b0100);
        assert_eq!(closed[0]["sound"], false);
        assert!(next(10, true).is_empty());
        assert!(next(11, true).is_empty());
        assert_ne!(next(12, true)[0]["id"], alert[0]["id"]);
    }

    #[test]
    fn gap_breaks_both_confirmation_and_resolution() {
        let mut p = Policy::default();
        for pass in [1, 2, 4, 5] {
            assert!(check(&mut p, RuleKind::Limit, pass, -54.).is_empty());
        }
        let alarm = check(&mut p, RuleKind::Limit, 6, -54.);
        assert_eq!(alarm[0]["first_pass"], 4);
        assert!(check(&mut p, RuleKind::Limit, 7, -78.).is_empty());
        assert!(check(&mut p, RuleKind::Limit, 8, f64::NAN).is_empty());
        assert!(check(&mut p, RuleKind::Limit, 9, -78.).is_empty());
        assert_eq!(
            check(&mut p, RuleKind::Limit, 10, -78.)[0]["id"],
            alarm[0]["id"]
        );
    }

    #[test]
    fn immediate_alarm_mutes_only_the_same_peak_and_episode() {
        let mut p = Policy::default();
        let rules = [rule(RuleKind::Immediate)];
        let trigger = |id: &str, hz: u64| {
            json!({
                "kind": "confirmed", "id": id, "hz": hz, "priority":"review", "sound": true
            })
        };
        let mut events = vec![json!({"kind":"new", "id":"a", "hz":HZ, "sound":false})];
        let mut apply = |pass, events: &mut Vec<Value>| {
            p.apply(&rules, pass, &[HZ, HZ + 1], &[-48., -50.], 30_000, events);
        };
        apply(1, &mut events);
        assert_eq!(events[1]["sound"], true);
        apply(2, &mut vec![]);
        let mut confirmation = vec![trigger("a", HZ), trigger("b", HZ), trigger("a", HZ + 1)];
        apply(3, &mut confirmation);
        assert_eq!(confirmation.len(), 3);
        assert_eq!(confirmation[0]["sound"], false);
        assert_eq!(confirmation[1]["sound"], true);
        assert_eq!(confirmation[2]["sound"], true);
        let mut after_gap = vec![trigger("a", HZ)];
        apply(5, &mut after_gap);
        assert_eq!(after_gap[0]["sound"], true);
    }

    #[test]
    fn refined_peak_can_cross_a_rule_boundary_without_moving_the_alarm() {
        let rules = [rule(RuleKind::Watch)];
        let mut event = json!({"kind":"confirmed","hz":HZ,"start_hz":HZ-10_000_000,
            "stop_hz":HZ+10_000_000,"sound":true,"hits":3,"level_dbm":-45});
        annotate(&mut event, &rules, 850_000);
        let before = event.clone();
        refine(&mut event, &json!({"status":"not_seen"}), &rules);
        assert_eq!(event, before);
        refine(
            &mut event,
            &json!({"status":"peak","shape":"compact","peak_hz":HZ+60_000}),
            &rules,
        );
        for key in [
            "kind",
            "hz",
            "start_hz",
            "stop_hz",
            "sound",
            "rule",
            "hits",
            "level_dbm",
        ] {
            assert_eq!(event[key], before[key]);
        }
        assert_eq!(event["kind"], "changed");
        assert!(event["reason"].as_str().unwrap().contains("Тест"));
        assert!(event["source"].as_str().unwrap().contains("Узкий"));
        assert!(
            event["reason"]
                .as_str()
                .unwrap()
                .contains("за её пределами")
        );
        let mut allowed = json!({"kind":"new","hz":HZ});
        refine(
            &mut allowed,
            &json!({"status":"peak","shape":"compact","peak_hz":HZ+60_000}),
            &[rule(RuleKind::Allowed)],
        );
        assert!(
            allowed["reason"]
                .as_str()
                .unwrap()
                .contains("за её пределами")
        );
        assert!(
            classify(868_900_000, 0, 850_000, false, Some("compact"))
                .0
                .contains("телеметрия")
        );
        assert!(
            classify(1_575_000_000, 0, 850_000, false, Some("compact"))
                .1
                .contains("нельзя")
        );
    }

    #[test]
    fn overlapping_catalog_matches_never_silence_or_claim_identity() {
        let base = json!({
            "kind": "confirmed", "hz": HZ, "sound": true, "id": "episode",
            "start_hz": HZ - 10_000_000, "stop_hz": HZ + 10_000_000
        });
        let mut familiar = base.clone();
        annotate(&mut familiar, &[rule(RuleKind::Allowed)], 850_000);
        assert_eq!(familiar["kind"], "confirmed");
        assert_eq!(familiar["sound"], true);
        assert!(familiar["reason"].as_str().unwrap().contains("разрешённой"));
        let mut watched = base;
        let mut watch = rule(RuleKind::Watch);
        watch.name = "Сеть".into();
        annotate(&mut watched, &[rule(RuleKind::Allowed), watch], 850_000);
        assert_eq!(watched["kind"], "changed");
        assert_eq!(watched["rule"], "Сеть");
        assert_eq!(watched["id"], "episode");
        assert_eq!(watched["sound"], true);
        assert_eq!(watched["source"], "Возможна сеть Wi-Fi");
        assert!(hypothesis(HZ, 0, 850_000, true).0.contains("Bluetooth"));
        assert!(
            hypothesis(HZ, 20_000_000, 850_000, false)
                .0
                .contains("Bluetooth")
        );
        assert!(hypothesis(100_000_000, 0, 30_000, false).0.contains("FM"));
        assert!(
            hypothesis(1_575_000_000, 0, 30_000, false)
                .1
                .contains("нельзя")
        );
    }
}
