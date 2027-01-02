//! Disclaimers and the Russian text report of a finished period.

use super::{MAX_SHOWN_BINS, MAX_SHOWN_REGIONS, MAX_SHOWN_RUNS};
use crate::conclusion::{IDENTIFICATION_TEXT, LIMITS};
use crate::journal::{decimal_text, frequency_text, is_one, plural, shown};
use crate::period::{PeriodConditions, PeriodDisclaimer};
use serde_json::Value;

const SELECTION_TEXT: &str = "Заключение относится к свипам, записанным в архив к моменту чтения: свипы периода, поступившие позднее, в него не входили.";
const EDGES_TEXT: &str = "Период задан шире записи: {edges} свипов потока в архиве нет, наблюдение в это время не оценивалось.";

#[derive(Clone, Copy)]
struct Voice {
    line: &'static str,
    phrase: &'static str,
    under: &'static str,
    rise: &'static str,
    most: &'static str,
    most_period: &'static str,
    regions: &'static str,
    lost: &'static str,
}

const RELATIVE_VOICE: Voice = Voice {
    line: "Порог по свипам участка",
    phrase: "По относительному порогу",
    under: "порога своего свипа",
    rise: "запас",
    most: "наибольший запас",
    most_period: "Наибольший запас за период",
    regions: "Области превышения",
    lost: "сигнал шириной в окно или больше порога не превышает",
};

const MASK_VOICE: Voice = Voice {
    line: "Линия маски в участке",
    phrase: "Выше маски",
    under: "линии маски",
    rise: "превышение",
    most: "наибольшее превышение",
    most_period: "Наибольшее превышение за период",
    regions: "Области выше маски",
    lost: "сигнал под высоким пределом маски остаётся под ней",
};

fn probability_text(reference: &str) -> String {
    format!(
        "Вероятность обнаружения не оценивалась: расчёт сравнивает записанные уровни {reference} и не моделирует приёмник, отношение сигнал/шум и детектор."
    )
}

fn level_limits(reference: &str) -> Vec<PeriodDisclaimer> {
    LIMITS
        .iter()
        .filter(|(code, _)| *code != "one_frequency")
        .map(|(code, text)| PeriodDisclaimer {
            code: (*code).to_owned(),
            text: if *code == "probability" {
                probability_text(reference)
            } else {
                (*text).to_owned()
            },
        })
        .collect()
}

fn edges(before: Option<f64>, after: Option<f64>) -> String {
    let mut ends = Vec::new();
    if before.is_some_and(|value| value > 0.0) {
        ends.push(format!(
            "до первого свипа {} с",
            decimal_text(before.unwrap_or(0.0))
        ));
    }
    if after.is_some_and(|value| value > 0.0) {
        ends.push(format!(
            "после последнего {} с",
            decimal_text(after.unwrap_or(0.0))
        ));
    }
    ends.join(" и ")
}

fn varied_where(runs: &[Value]) -> Option<String> {
    let varied: Vec<usize> = runs
        .iter()
        .enumerate()
        .filter(|(_, run)| run["settings_variants"].as_u64().unwrap_or(0) > 1)
        .map(|(index, _)| index + 1)
        .collect();
    if varied.is_empty() {
        return None;
    }
    if varied.len() <= 3 {
        Some(
            varied
                .iter()
                .map(|number| format!("участка {number}"))
                .collect::<Vec<_>>()
                .join(" и "),
        )
    } else {
        Some(plural(varied.len(), "участка", "участков", "участков"))
    }
}

pub(super) fn period_limits(
    conditions: &PeriodConditions,
    runs: &[Value],
    registered: &Value,
    reference: &str,
    extra: &[(&str, &str)],
    settings_text: &str,
    runs_text: &str,
) -> Vec<PeriodDisclaimer> {
    let mut limits = vec![PeriodDisclaimer {
        code: "selection".to_owned(),
        text: SELECTION_TEXT.to_owned(),
    }];
    limits.extend(level_limits(reference));
    limits.extend(extra.iter().map(|(code, text)| PeriodDisclaimer {
        code: (*code).to_owned(),
        text: (*text).to_owned(),
    }));
    if registered["exceeding_samples"].as_u64().unwrap_or(0) > 0 {
        limits.push(PeriodDisclaimer {
            code: "identification".to_owned(),
            text: IDENTIFICATION_TEXT.to_owned(),
        });
    }
    if let Some(where_text) = varied_where(runs) {
        limits.push(PeriodDisclaimer {
            code: "different_settings".to_owned(),
            text: settings_text.replace("{where}", &where_text),
        });
    }
    if conditions.before_seconds.is_some_and(|value| value > 0.0)
        || conditions.after_seconds.is_some_and(|value| value > 0.0)
    {
        limits.push(PeriodDisclaimer {
            code: "period_edges".to_owned(),
            text: EDGES_TEXT.replace(
                "{edges}",
                &edges(conditions.before_seconds, conditions.after_seconds),
            ),
        });
    }
    if runs.len() > 1 {
        limits.push(PeriodDisclaimer {
            code: "several_runs".to_owned(),
            text: runs_text.to_owned(),
        });
    }
    limits
}

fn period_text(conditions: &PeriodConditions) -> String {
    match (&conditions.from, &conditions.until) {
        (Some(start), Some(until)) => format!("Период задан с {start} по {until}."),
        (Some(start), None) => format!("Период задан с {start}, конец не ограничен."),
        (None, Some(until)) => format!("Период задан до {until}, начало не ограничено."),
        (None, None) => {
            "Период не ограничен: входят все свипы потока, записанные в архив.".to_owned()
        }
    }
}

fn conditions_text(conditions: &PeriodConditions, tail: &str) -> String {
    format!(
        "Условия. Сеанс {}, поток {}. {} Свипы записаны с {} по {}, {} с: {} в {} с постоянной сеткой частот; учтены свипы, поступившие в архив с порядковым номером не больше {}. {tail}",
        shown(&conditions.session_id),
        shown(&conditions.stream_id),
        period_text(conditions),
        conditions.started_at,
        conditions.ended_at,
        decimal_text(conditions.duration_seconds),
        plural(conditions.sweeps, "свип", "свипа", "свипов"),
        plural(conditions.runs, "участке", "участках", "участках"),
        conditions.boundary,
    )
}

fn span(entry: &Value) -> String {
    if entry["points"].as_u64().unwrap_or(0) > 1 {
        format!(
            "с {} по {}",
            frequency_text(entry["from_hz"].as_i64().unwrap_or(0)),
            frequency_text(entry["to_hz"].as_i64().unwrap_or(0))
        )
    } else {
        frequency_text(entry["from_hz"].as_i64().unwrap_or(0))
    }
}

fn render_period(
    result: &Value,
    voice: Voice,
    title: &str,
    description: &str,
    conditions: &str,
) -> String {
    let runs = result["runs"].as_array().cloned().unwrap_or_default();
    let hidden = runs.len().saturating_sub(MAX_SHOWN_RUNS);
    let mut lines = vec![
        title.to_owned(),
        String::new(),
        description.to_owned(),
        String::new(),
        conditions.to_owned(),
        String::new(),
    ];
    for (number, run) in runs.iter().take(MAX_SHOWN_RUNS).enumerate() {
        lines.extend(run_lines(number + 1, run, voice));
        lines.push(String::new());
    }
    if hidden > 0 {
        lines.push(format!(
            "Ещё {} не показаны; их данные — в артефакте (--json).",
            plural(hidden, "участок", "участка", "участков")
        ));
        lines.push(String::new());
    }
    lines.extend(regions_lines(result, voice));
    lines.push(total_text(result, voice));
    lines.push(String::new());
    lines.push("Что этим не доказано.".to_owned());
    if let Some(limits) = result["not_established"].as_array() {
        for entry in limits {
            lines.push(format!("- {}", entry["text"].as_str().unwrap_or("")));
        }
    }
    lines.push(String::new());
    lines.join("\n")
}

fn run_lines(number: usize, run: &Value, voice: Voice) -> Vec<String> {
    let variants = run["settings_variants"].as_u64().unwrap_or(0) as usize;
    let settings = if variants == 1 {
        "одинаковы в участке".to_owned()
    } else {
        format!(
            "различаются: {}",
            plural(
                variants,
                "различный набор",
                "различных набора",
                "различных наборов"
            )
        )
    };
    let low = run["threshold"]["min_dbm"].as_f64().unwrap_or(0.0);
    let high = run["threshold"]["max_dbm"].as_f64().unwrap_or(0.0);
    let line = if low == high {
        format!("{} dBm", decimal_text(low))
    } else {
        format!("от {} до {} dBm", decimal_text(low), decimal_text(high))
    };
    let head = format!(
        "Участок {number}: с {} по {}, {} с; диапазон {}–{}, {}, {}; настройки свипа {settings}. {} — {line}.",
        run["started_at"].as_str().unwrap_or(""),
        run["ended_at"].as_str().unwrap_or(""),
        decimal_text(run["duration_seconds"].as_f64().unwrap_or(0.0)),
        frequency_text(run["min_hz"].as_i64().unwrap_or(0)),
        frequency_text(run["max_hz"].as_i64().unwrap_or(0)),
        plural(
            run["points"].as_u64().unwrap_or(0) as usize,
            "частотный отсчёт",
            "частотных отсчёта",
            "частотных отсчётов"
        ),
        plural(
            run["sweeps"].as_u64().unwrap_or(0) as usize,
            "свип",
            "свипа",
            "свипов"
        ),
        voice.line,
    );
    let exceeding = run["registered"]["exceeding_samples"].as_u64().unwrap_or(0) as usize;
    let total = run["registered"]["samples"].as_u64().unwrap_or(0) as usize;
    let scale = format!(
        "{} × {}",
        plural(
            run["sweeps"].as_u64().unwrap_or(0) as usize,
            "свип",
            "свипа",
            "свипов"
        ),
        plural(
            run["points"].as_u64().unwrap_or(0) as usize,
            "частотный отсчёт",
            "частотных отсчёта",
            "частотных отсчётов"
        ),
    );
    if exceeding == 0 {
        return vec![
            head,
            format!(
                "{} превышений не зарегистрировано: все {} ({scale}) не выше {}. Это не означает отсутствия устройств.",
                voice.phrase,
                plural(total, "отсчёт", "отсчёта", "отсчётов"),
                voice.under,
            ),
        ];
    }
    let bins = run["bins"].as_array().cloned().unwrap_or_default();
    let listed = bins
        .iter()
        .take(MAX_SHOWN_BINS)
        .map(|entry| {
            format!(
                "{} — {} из {} ({} {} dB)",
                frequency_text(entry["frequency_hz"].as_i64().unwrap_or(0)),
                entry["exceeding"].as_u64().unwrap_or(0),
                entry["samples"].as_u64().unwrap_or(0),
                voice.most,
                decimal_text(entry["max_excess_db"].as_f64().unwrap_or(0.0)),
            )
        })
        .collect::<Vec<_>>()
        .join("; ");
    let places = run["registered"]["bins_with_exceedance"]
        .as_u64()
        .unwrap_or(0) as usize;
    let more = if places > MAX_SHOWN_BINS {
        "; полный список — в артефакте (--json)"
    } else {
        ""
    };
    vec![
        head,
        format!(
            "{} {} {} из {total} ({scale}) — в {} из {}, {}: {listed}{more}.",
            voice.phrase,
            if is_one(exceeding) {
                "зарегистрирован"
            } else {
                "зарегистрировано"
            },
            plural(exceeding, "отсчёт", "отсчёта", "отсчётов"),
            plural(
                places,
                "частотном отсчёте",
                "частотных отсчётах",
                "частотных отсчётах"
            ),
            run["points"].as_u64().unwrap_or(0),
            plural(
                run["registered"]["regions"].as_u64().unwrap_or(0) as usize,
                "область",
                "области",
                "областей"
            ),
        ),
    ]
}

fn regions_lines(result: &Value, voice: Voice) -> Vec<String> {
    let count = result["regions"]["count"].as_u64().unwrap_or(0) as usize;
    if count == 0 {
        return Vec::new();
    }
    let listed = result["regions"]["list"]
        .as_array()
        .cloned()
        .unwrap_or_default();
    let shown_regions = listed.iter().take(MAX_SHOWN_REGIONS);
    let mut lines = vec![format!(
        "{} ({}, {}), широкими первыми.",
        voice.regions,
        plural(count, "область", "области", "областей"),
        plural(
            result["registered"]["region_points"].as_u64().unwrap_or(0) as usize,
            "отсчёт",
            "отсчёта",
            "отсчётов"
        ),
    )];
    for entry in shown_regions {
        if entry["points"].as_u64().unwrap_or(0) == 1 {
            lines.push(format!(
                "- свип {}, участок {}: {}, 1 частотный отсчёт, {} {} dB.",
                shown(entry["sweep_id"].as_str().unwrap_or("")),
                entry["run"].as_u64().unwrap_or(0),
                span(entry),
                voice.rise,
                decimal_text(entry["peak_excess_db"].as_f64().unwrap_or(0.0)),
            ));
        } else {
            lines.push(format!(
                "- свип {}, участок {}: {}, {}, {} {} dB на частоте {}.",
                shown(entry["sweep_id"].as_str().unwrap_or("")),
                entry["run"].as_u64().unwrap_or(0),
                span(entry),
                plural(
                    entry["points"].as_u64().unwrap_or(0) as usize,
                    "частотный отсчёт",
                    "частотных отсчёта",
                    "частотных отсчётов"
                ),
                voice.most,
                decimal_text(entry["peak_excess_db"].as_f64().unwrap_or(0.0)),
                frequency_text(entry["peak_hz"].as_i64().unwrap_or(0)),
            ));
        }
    }
    if count > listed.len().min(MAX_SHOWN_REGIONS) {
        let kept = result["regions"]["kept"].as_u64().unwrap_or(0) as usize;
        lines.push(format!(
            "Ещё {} не показаны; в артефакте (--json) — {} широких.",
            plural(
                count - listed.len().min(MAX_SHOWN_REGIONS),
                "область",
                "области",
                "областей"
            ),
            plural(kept, "область", "области", "областей"),
        ));
    }
    lines.push(String::new());
    lines
}

fn total_text(result: &Value, voice: Voice) -> String {
    let exceeding = result["registered"]["exceeding_samples"]
        .as_u64()
        .unwrap_or(0) as usize;
    let total = result["registered"]["samples"].as_u64().unwrap_or(0) as usize;
    let places: usize = result["runs"]
        .as_array()
        .map(|runs| {
            runs.iter()
                .map(|run| run["points"].as_u64().unwrap_or(0) as usize)
                .sum()
        })
        .unwrap_or(0);
    if exceeding == 0 {
        return format!(
            "Зарегистрированное за период. {} превышений не зарегистрировано: все {} не выше {}. Это не означает отсутствия устройств: {}.",
            voice.phrase,
            plural(total, "отсчёт", "отсчёта", "отсчётов"),
            voice.under,
            voice.lost,
        );
    }
    let peak = &result["peak"];
    let band = if peak["points"].as_u64().unwrap_or(0) > 1 {
        format!(" ({})", span(peak))
    } else {
        String::new()
    };
    format!(
        "Зарегистрированное за период. {} {} {} из {total} — в {} из {places}, {}. {}: {} dB в свипе {} на частоте {}{band}, участок {}.",
        voice.phrase,
        if is_one(exceeding) {
            "зарегистрирован"
        } else {
            "зарегистрировано"
        },
        plural(exceeding, "отсчёт", "отсчёта", "отсчётов"),
        plural(
            result["registered"]["bins_with_exceedance"]
                .as_u64()
                .unwrap_or(0) as usize,
            "частотном отсчёте",
            "частотных отсчётах",
            "частотных отсчётах"
        ),
        plural(
            result["registered"]["regions"].as_u64().unwrap_or(0) as usize,
            "область",
            "области",
            "областей"
        ),
        voice.most_period,
        decimal_text(peak["peak_excess_db"].as_f64().unwrap_or(0.0)),
        shown(peak["sweep_id"].as_str().unwrap_or("")),
        frequency_text(peak["peak_hz"].as_i64().unwrap_or(0)),
        peak["run"].as_u64().unwrap_or(0),
    )
}

pub fn render_relative(relative: &Value) -> Result<String, String> {
    let conditions: PeriodConditions = serde_json::from_value(relative["conditions"].clone())
        .map_err(|_| "Некорректный артефакт относительного порога".to_owned())?;
    let parameters = &relative["parameters"];
    let tail = format!(
        "Порог каждого свипа — скользящая медиана в окне {} с запасом {} dB, у краёв сетки окно короче; регистрируется уровень строго выше него.",
        plural(
            parameters["window_points"].as_u64().unwrap_or(0) as usize,
            "частотный отсчёт",
            "частотных отсчёта",
            "частотных отсчётов"
        ),
        decimal_text(parameters["margin_db"].as_f64().unwrap_or(0.0)),
    );
    Ok(render_period(
        relative,
        RELATIVE_VOICE,
        "Относительный порог за период по архиву сеанса",
        "Описывает, где за период уровень стоял выше порога своего свипа — локальной медианы соседних отсчётов с запасом. Это не заключение об отсутствии устройств.",
        &conditions_text(&conditions, &tail),
    ))
}

pub fn render_mask(period: &Value, mask: &Value) -> Result<String, String> {
    let conditions: PeriodConditions = serde_json::from_value(period["conditions"].clone())
        .map_err(|_| "Некорректный артефакт маски за период".to_owned())?;
    let vertices = mask["vertices"].as_array().map(Vec::len).unwrap_or(0);
    let tail = format!(
        "Порог каждого свипа — линия маски «{}» из {}; между вершинами она идёт линейно в dBm; регистрируется уровень строго выше неё.",
        mask["name"].as_str().unwrap_or(""),
        plural(vertices, "вершины", "вершин", "вершин"),
    );
    Ok(render_period(
        period,
        MASK_VOICE,
        "Маска по таблице за период по архиву сеанса",
        "Описывает, где за период уровень стоял выше линии маски — пределов, заданных по частотам. Это не заключение об отсутствии устройств.",
        &conditions_text(&conditions, &tail),
    ))
}
