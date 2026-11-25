-- Run only on a private copy. Bind an inclusive, bounded sequence window.
-- Compare JSON array text to preserve signed zero, integer precision and number
-- spelling. Independently emitted events that differ from the source stay inline.
UPDATE events AS e
SET ori_sweep_ref_v1 = s.id,
    payload_json = json_array(
        ori_sweep_vector_digest(s.frequencies_json, s.levels_json),
        json_remove(e.payload_json, '$.sweep.frequencies_hz', '$.sweep.levels'))
FROM sweeps AS s
WHERE e.sequence BETWEEN ?1 AND ?2 AND e.event_type = 'sweep.received'
  AND json_type(e.payload_json, '$.sweep.id') = 'text'
  AND s.id = json_extract(e.payload_json, '$.sweep.id')
  AND e.session_id = s.session_id
  AND json_type(e.payload_json, '$.sweep.session_id') = 'text'
  AND json_type(e.payload_json, '$.sweep.stream_id') = 'text'
  AND json_type(e.payload_json, '$.sweep.level_unit') = 'text'
  AND json_extract(e.payload_json, '$.sweep.session_id') IS s.session_id
  AND json_extract(e.payload_json, '$.sweep.stream_id') IS s.stream_id
  AND json_extract(e.payload_json, '$.sweep.level_unit') IS s.level_unit
  AND ori_compact_utc(json_extract(e.payload_json, '$.sweep.interval.started_at')) = ori_compact_utc(s.started_at)
  AND ori_compact_utc(json_extract(e.payload_json, '$.sweep.interval.ended_at')) = ori_compact_utc(s.ended_at)
  AND json_type(e.payload_json, '$.sweep.frequencies_hz') = 'array'
  AND json_type(e.payload_json, '$.sweep.levels') = 'array'
  AND json_array_length(s.frequencies_json) > 0
  AND json_array_length(s.frequencies_json) = json_array_length(s.levels_json)
  AND json_extract(e.payload_json, '$.sweep.frequencies_hz') = json(s.frequencies_json)
  AND json_extract(e.payload_json, '$.sweep.levels') = json(s.levels_json)
