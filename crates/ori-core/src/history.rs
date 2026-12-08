//! Opaque summary cursors compatible with the Python filter/snapshot contract.
use crate::{
    Core,
    error::{ApiError, ApiResult},
};
use base64::{
    Engine, alphabet,
    engine::general_purpose::{GeneralPurpose, GeneralPurposeConfig, URL_SAFE_NO_PAD},
};
use ori_archive::{MeasurementCursor, SweepQuery};
use ori_contracts::{normalize_utc, parse_json_value, to_json_vec};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
pub(crate) async fn summaries(
    core: &Core,
    session: &str,
    query: &BTreeMap<String, String>,
) -> ApiResult<Value> {
    core.session(session).await?;
    if query.keys().any(|key| {
        ![
            "stream_id",
            "limit",
            "after",
            "start",
            "end",
            "min_hz",
            "max_hz",
        ]
        .contains(&key.as_str())
    }) {
        return Err(ApiError::invalid(
            "Unknown or repeated summary query parameter",
        ));
    }
    let mut filter = SweepQuery::session(session);
    filter.limit = query
        .get("limit")
        .map(|v| v.parse::<usize>().ok())
        .unwrap_or(Some(100))
        .filter(|v| (1..=100).contains(v))
        .ok_or_else(|| ApiError::invalid("Summary limit must be 1..100"))?;
    filter.stream_id = query.get("stream_id").cloned();
    let time = |name: &str| {
        query
            .get(name)
            .map(|v| normalize_utc(v).map_err(|_| ApiError::invalid("Invalid summary timestamp")))
            .transpose()
    };
    filter.start = time("start")?;
    filter.end = time("end")?;
    if matches!((&filter.start,&filter.end),(Some(a),Some(b))if b<=a) {
        return Err(ApiError::invalid("Summary end must follow start"));
    }
    let hz = |name: &str| {
        query
            .get(name)
            .map(|v| {
                v.parse::<i64>().ok().filter(|v| *v >= 0).ok_or_else(|| {
                    ApiError::invalid("Summary frequencies must be nonnegative integer Hz")
                })
            })
            .transpose()
    };
    filter.min_hz = hz("min_hz")?;
    filter.max_hz = hz("max_hz")?;
    if matches!((filter.min_hz,filter.max_hz),(Some(a),Some(b))if b<a) {
        return Err(ApiError::invalid("Summary frequency interval is reversed"));
    }
    summary_page(
        core,
        session,
        filter,
        query.get("after").map(String::as_str),
        None,
    )
    .await
}

async fn summary_page(
    core: &Core,
    session: &str,
    mut filter: SweepQuery,
    after: Option<&str>,
    context: Option<Value>,
) -> ApiResult<Value> {
    let mut filters = BTreeMap::from([
        ("session_id", json!(session)),
        ("stream_id", json!(filter.stream_id)),
        ("start", json!(filter.start)),
        ("end", json!(filter.end)),
        ("min_hz", json!(filter.min_hz)),
        ("max_hz", json!(filter.max_hz)),
    ]);
    let is_frequency_history = context.is_some();
    if let Some(context) = context {
        filters.insert("context", context);
    }
    let digest = Sha256::digest(
        to_json_vec(&filters).map_err(|_| ApiError::invalid("Summary filter encoding"))?,
    )
    .iter()
    .map(|byte| format!("{byte:02x}"))
    .collect::<String>();
    let mut cursor_boundary = None;
    if let Some(after) = after {
        let invalid = || ApiError::invalid("Invalid summary cursor or changed filters");
        if after.is_empty() || after.len() > 16384 {
            return Err(invalid());
        }
        let raw = if is_frequency_history {
            // Python b64decode(altchars=b"-_", validate=True) accepts mixed
            // alphabets and unused trailing bits. Add exactly the missing padding.
            let mut padded = after.replace('-', "+").replace('_', "/");
            let missing = (4 - padded.len() % 4) % 4;
            padded.extend(std::iter::repeat_n('=', missing));
            GeneralPurpose::new(
                &alphabet::STANDARD,
                GeneralPurposeConfig::new().with_decode_allow_trailing_bits(true),
            )
            .decode(padded)
        } else {
            URL_SAFE_NO_PAD.decode(after.trim_end_matches('='))
        }
        .map_err(|_| invalid())?;
        let cursor = parse_json_value(&raw, 16384).map_err(|_| invalid())?;
        if cursor.as_object().is_none_or(|v| {
            v.len() != 5
                || !["v", "filter", "boundary", "time", "id"]
                    .iter()
                    .all(|key| v.contains_key(*key))
        }) || cursor["v"].as_u64() != Some(1)
            || cursor["filter"] != digest
        {
            return Err(invalid());
        }
        cursor_boundary = Some(cursor["boundary"].as_u64().ok_or_else(invalid)?);
        let stamp = cursor["time"].as_str().ok_or_else(invalid)?;
        let id = cursor["id"]
            .as_str()
            .filter(|id| !id.is_empty())
            .ok_or_else(invalid)?;
        if normalize_utc(stamp).map_err(|_| invalid())? != stamp {
            return Err(invalid());
        }
        filter.after = Some(MeasurementCursor {
            started_at: stamp.into(),
            id: id.into(),
        });
    }
    if is_frequency_history {
        let stream = filter
            .stream_id
            .as_deref()
            .expect("frequency history stream");
        let record = core.session(session).await?;
        if !record["streams"]
            .as_array()
            .is_some_and(|streams| streams.iter().any(|s| s["id"] == stream))
        {
            return Err(ApiError::invalid(format!(
                "Поток не принадлежит сеансу: {}",
                stream
            )));
        }
    }
    let current = core.archive()?.sweep_ingestion_boundary(session).await?;
    let boundary = cursor_boundary.unwrap_or(current);
    if boundary > current {
        return Err(ApiError::invalid(
            "Summary cursor belongs to a different archive state",
        ));
    }
    let page = core.archive()?.sweep_summaries(filter, boundary).await?;
    let next=page.next_cursor.map(|cursor|to_json_vec(&json!({"v":1,"filter":digest,"boundary":boundary,"time":cursor.started_at,"id":cursor.id})).map(|raw|URL_SAFE_NO_PAD.encode(raw))).transpose().map_err(|_|ApiError::invalid("Summary cursor encoding"))?;
    Ok(json!({"items":page.items,"next_cursor":next}))
}

mod time;
use time::history_time;

pub(crate) async fn frequency_history(
    core: &Core,
    session: &str,
    payload: Value,
) -> ApiResult<Value> {
    let required = ["stream_id", "frequencies_hz", "start", "end"];
    if !payload.as_object().is_some_and(|map| {
        required.iter().all(|k| map.contains_key(*k))
            && map
                .keys()
                .all(|k| required.contains(&k.as_str()) || matches!(k.as_str(), "after" | "limit"))
    }) {
        return Err(ApiError::invalid(
            "Нужны stream_id, frequencies_hz, start, end; допустимы limit и after",
        ));
    }
    let stream = payload["stream_id"]
        .as_str()
        .filter(|s| (1..=128).contains(&s.chars().count()))
        .ok_or_else(|| ApiError::invalid("Некорректный поток"))?;
    let raw = payload["frequencies_hz"]
        .as_array()
        .filter(|items| (1..=4).contains(&items.len()))
        .ok_or_else(|| ApiError::invalid("Выберите от одной до четырёх частот"))?;
    let mut frequencies = Vec::new();
    for value in raw {
        let hz = value
            .as_u64()
            .filter(|hz| *hz <= 9_007_199_254_740_991)
            .ok_or_else(|| ApiError::invalid("Частота должна быть целым числом Гц"))?;
        if frequencies.contains(&hz) {
            return Err(ApiError::invalid("Частоты не должны повторяться"));
        }
        frequencies.push(hz);
    }
    let start = history_time(&payload["start"])?;
    let end = history_time(&payload["end"])?;
    let limit = payload
        .get("limit")
        .map(|v| v.as_u64())
        .unwrap_or(Some(100))
        .filter(|n| (1..=100).contains(n))
        .ok_or_else(|| ApiError::invalid("Summary limit must be 1..100"))? as usize;
    if end <= start {
        return Err(ApiError::invalid("Summary end must follow start"));
    }
    let after = match &payload["after"] {
        Value::Null => None,
        Value::String(s) => Some(s.as_str()),
        _ => {
            return Err(ApiError::invalid(
                "Invalid summary cursor or changed filters",
            ));
        }
    };
    let mut filter = SweepQuery::session(session);
    filter.start = Some(start.clone());
    filter.end = Some(end.clone());
    filter.stream_id = Some(stream.into());
    filter.limit = limit;
    let page = summary_page(
        core,
        session,
        filter,
        after,
        Some(json!({"frequency_history_v1":frequencies})),
    )
    .await?;
    let mut items = Vec::new();
    for row in page["items"].as_array().expect("summary page") {
        let id = row["id"].as_str().expect("summary id");
        let sweep = core
            .archive()?
            .get_sweep(id)
            .await?
            .ok_or_else(|| ApiError::missing("sweep_not_found"))?;
        items.push(history_item(sweep, &frequencies)?);
    }
    Ok(
        json!({"session_id":session,"stream_id":stream,"start":start,"end":end,"frequencies_hz":frequencies,"items":items,"next_cursor":page["next_cursor"]}),
    )
}

fn history_item(mut sweep: Value, frequencies: &[u64]) -> ApiResult<Value> {
    let corrupt = || {
        ApiError::from(ori_archive::ArchiveError::Corrupt(
            "invalid frequency history source".into(),
        ))
    };
    let grid = sweep["frequencies_hz"].as_array().ok_or_else(corrupt)?;
    let levels = sweep["levels"]
        .as_array()
        .filter(|v| v.len() == grid.len())
        .ok_or_else(corrupt)?;
    let mut samples = Vec::with_capacity(frequencies.len());
    if !frequencies.is_empty() {
        let grid_hz: Vec<u64> = grid
            .iter()
            .map(|bin| bin.as_u64().ok_or_else(corrupt))
            .collect::<ApiResult<Vec<_>>>()?;
        let monotonic = grid_hz.windows(2).all(|pair| pair[0] <= pair[1]);
        for &requested in frequencies {
            let bin = if grid_hz.is_empty() {
                None
            } else if monotonic {
                let min_hz = grid_hz[0];
                let max_hz = *grid_hz.last().expect("nonempty grid");
                if requested < min_hz || requested > max_hz {
                    None
                } else {
                    let pos = grid_hz.partition_point(|&hz| hz < requested);
                    let mut best = None;
                    if pos < grid_hz.len() {
                        let hz = grid_hz[pos];
                        best = Some((requested.abs_diff(hz), hz, pos));
                    }
                    if pos > 0 {
                        let prev_hz = grid_hz[pos - 1];
                        let first_prev = grid_hz[..pos].partition_point(|&hz| hz < prev_hz);
                        let candidate = (requested.abs_diff(prev_hz), prev_hz, first_prev);
                        best = Some(best.map_or(candidate, |old| candidate.min(old)));
                    }
                    best
                }
            } else {
                let mut nearest = None;
                let mut below = false;
                let mut above = false;
                for (index, &hz) in grid_hz.iter().enumerate() {
                    below |= hz <= requested;
                    above |= hz >= requested;
                    let candidate = (requested.abs_diff(hz), hz, index);
                    nearest = Some(nearest.map_or(candidate, |old| candidate.min(old)));
                }
                nearest.filter(|_| below && above)
            };
            samples.push(json!({"requested_hz":requested,"frequency_hz":bin.map(|(_,hz,_)|hz),"level":bin.map(|(_,_,i)| &levels[i])}));
        }
    }
    let mut settings = sweep["settings"].take();
    let map = settings.as_object_mut().ok_or_else(corrupt)?;
    map.remove("measurement_qualification");
    map.remove("sequence");
    let unknown = map.is_empty();
    let mut context = json!({"stream":sweep["stream_id"],"unit":sweep["level_unit"],"grid":sweep["frequencies_hz"].take(),"settings":settings});
    if unknown {
        context["unknown_configuration"] = sweep["id"].clone();
    }
    context.sort_all_objects();
    // Python interval fields use datetime.isoformat's automatic precision.
    for field in ["started_at", "ended_at"] {
        if let Some(stamp) = sweep["interval"][field]
            .as_str()
            .and_then(|v| v.strip_suffix(".000000Z"))
        {
            sweep["interval"][field] = json!(format!("{stamp}Z"));
        }
    }
    let mut digest = Sha256::new();
    hash_json(&mut digest, &context)?;
    let raw_digest = digest.finalize();
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let mut hex_buf = [0u8; 64];
    for (i, &b) in raw_digest.iter().enumerate() {
        hex_buf[i * 2] = HEX[(b >> 4) as usize];
        hex_buf[i * 2 + 1] = HEX[(b & 0xf) as usize];
    }
    let segment_id = String::from_utf8(hex_buf.to_vec()).expect("ASCII hex");
    Ok(
        json!({"sweep_id":sweep["id"],"interval":sweep["interval"],"level_unit":sweep["level_unit"],"segment_id":segment_id,"samples":samples}),
    )
}

struct ShaWriter<'a>(&'a mut Sha256);
impl std::io::Write for ShaWriter<'_> {
    fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
        self.0.update(buf);
        Ok(buf.len())
    }
    fn flush(&mut self) -> std::io::Result<()> {
        Ok(())
    }
}

// Compact, sorted UTF-8 JSON with Python's numeric spelling, including exponents.
fn hash_json(hash: &mut Sha256, value: &Value) -> ApiResult<()> {
    match value {
        Value::Array(array) => {
            hash.update(b"[");
            for (i, item) in array.iter().enumerate() {
                if i > 0 {
                    hash.update(b",");
                }
                hash_json(hash, item)?;
            }
            hash.update(b"]");
        }
        Value::Object(object) => {
            hash.update(b"{");
            for (i, (key, item)) in object.iter().enumerate() {
                if i > 0 {
                    hash.update(b",");
                }
                serde_json::to_writer(ShaWriter(hash), key).expect("JSON string");
                hash.update(b":");
                hash_json(hash, item)?;
            }
            hash.update(b"}");
        }
        Value::Number(n) if !n.is_i64() && !n.is_u64() => hash.update(
            ori_monitoring::python_canonical_json(value)
                .map_err(|_| ApiError::invalid("Invalid archived number"))?,
        ),
        scalar => serde_json::to_writer(ShaWriter(hash), scalar).expect("JSON scalar"),
    }
    Ok(())
}
