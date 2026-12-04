//! Last committed native originals for the live duty cursor under pressure.
use super::*;
use ori_archive::{CommittedBatch, DutySnapshot};

pub(super) struct DutyHead {
    layout: Value,
    original: Mutex<Option<Arc<Value>>>,
}
impl DutyHead {
    pub(super) fn new(session: &Session) -> Option<Self> {
        let meta = session.metadata.as_ref()?;
        let plan = meta.get("duty_plan")?.as_str()?;
        if session.streams.len() != 3
            || !matches!(plan, "crosscheck" | "coverage_split")
            || meta.get("receive_only") != Some(&Value::Bool(true))
            || meta.get("replay") == Some(&Value::Bool(true))
        {
            return None;
        }
        let layout_bytes = session
            .streams
            .iter()
            .fold(session.id.len(), |bytes, stream| {
                bytes
                    .saturating_add(stream.id.len())
                    .saturating_add(stream.device.len())
            });
        if layout_bytes > 4096 {
            return None;
        }
        // Omit port, arbitrary labels and archive/session metadata. Only the
        // stream definition used by the review projection belongs in this cache.
        let streams: Vec<_> = session.streams.iter().map(|stream| {
            let settings = stream.settings.as_ref();
            let parameter = |k| settings.and_then(|s| s.get(k));
            json!({"id":stream.id,"device":stream.device,"role":stream.role,"level_unit":stream.level_unit,
                "settings":{"adapter":parameter("adapter"),"start_hz":parameter("start_hz"),"stop_hz":parameter("stop_hz")}})
        }).collect();
        Some(Self {
            layout: json!({"id":session.id,"metadata":{"duty_plan":plan},"streams":streams}),
            original: Mutex::default(),
        })
    }

    pub(super) fn committed(&self, batch: &mut CommittedBatch) {
        // Workers commit exactly one original at a time. Move its existing
        // allocation and use the byte count already computed by the writer.
        // If an oversized original replaces a head, clear the previous head.
        let head = batch
            .single_event_fits(32 * 1024)
            .then(|| batch.items.pop())
            .flatten()
            .map(Arc::new);
        *self.original.lock().expect("duty original poisoned") = head;
    }
}

impl DeviceManager {
    pub(crate) fn latest_duty_heads(&self, session: &str) -> Option<DutySnapshot> {
        let workers: Vec<_> = self
            .registry
            .lock()
            .ok()?
            .workers
            .range(Target::new(session, "")..)
            .take_while(|(target, _)| target.session_id == session)
            .map(|(_, worker)| worker.clone())
            .collect();
        let layout = workers
            .iter()
            .find_map(|worker| {
                if worker.status.lock().ok()?.alive {
                    Some(&worker.duty_head.as_ref()?.layout)
                } else {
                    None
                }
            })?
            .clone();
        let records = layout["streams"]
            .as_array()?
            .iter()
            .map(|stream| {
                let raw = workers
                    .iter()
                    .find(|w| stream["id"] == w.stream.id)
                    .and_then(|worker| worker.duty_head.as_ref())
                    .filter(|head| head.layout == layout)
                    .and_then(|head| head.original.lock().ok()?.clone());
                // Clone outside the writer's head mutex.
                raw.map(|v| vec![(*v).clone()]).unwrap_or_default()
            })
            .collect();
        Some(DutySnapshot {
            session: layout,
            records,
            input_bytes: 0,
        })
    }
}
