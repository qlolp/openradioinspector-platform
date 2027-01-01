//! Comparison for results that pass through libm `pow` and `log10`, whose last
//! bits differ between platforms and from NumPy.

use ori_monitoring::analysis::common::is_integer;
use serde_json::Value;

const DERIVED: [&str; 2] = ["/value", "/value_dbuv_per_m"];

/// Assert equality, allowing a few ulps only in the derived `value` fields.
pub fn assert_close(actual: &Value, expected: &Value, name: &str) {
    let mut actual = actual.clone();
    for pointer in DERIVED {
        let (Some(have), Some(want)) = (actual.pointer_mut(pointer), expected.pointer(pointer))
        else {
            continue;
        };
        if want.is_number() && have.is_number() && !is_integer(want) && !is_integer(have) {
            let (a, b) = (have.as_f64().unwrap(), want.as_f64().unwrap());
            let scale = a.abs().max(b.abs());
            // dB values near zero inherit the rounding of their operands.
            let floor = if pointer == "/value_dbuv_per_m" || expected.get("rbw_hz").is_some() {
                1e-12
            } else {
                0.0
            };
            assert!(
                (a - b).abs() <= (scale * 1e-13).max(floor),
                "{name}{pointer}: {a} != {b}"
            );
            *have = want.clone();
        }
    }
    assert_eq!(
        ori_monitoring::python_canonical_json(&actual).unwrap(),
        ori_monitoring::python_canonical_json(expected).unwrap(),
        "{name}"
    );
}
