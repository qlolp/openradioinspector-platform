//! Comparison for averaged results: `exp` and `log10` differ in their last
//! bits between platforms. Pair comparisons and original data stay exact.

use ori_monitoring::analysis::common::is_integer;
use serde_json::Value;

fn relax(actual: &mut Value, expected: &Value, pointer: &str, name: &str) {
    let (Some(have), Some(want)) = (actual.pointer_mut(pointer), expected.pointer(pointer)) else {
        return;
    };
    if want.is_number() && have.is_number() && !is_integer(want) && !is_integer(have) {
        let (a, b) = (have.as_f64().unwrap(), want.as_f64().unwrap());
        let limit = (a.abs().max(b.abs()) * 1e-13).max(1e-11);
        assert!((a - b).abs() <= limit, "{name}{pointer}: {a} != {b}");
        *have = want.clone();
    }
}

fn relax_all(actual: &mut Value, expected: &Value, pointer: &str, suffix: &str, name: &str) {
    let count = expected
        .pointer(pointer)
        .and_then(Value::as_array)
        .map_or(0, Vec::len);
    for i in 0..count {
        relax(actual, expected, &format!("{pointer}/{i}{suffix}"), name);
    }
}

pub fn assert_close(actual: &Value, expected: &Value, name: &str) {
    let mut actual = actual.clone();
    let base = if expected.get("detection").is_some() {
        relax_all(
            &mut actual,
            expected,
            "/detection/regions",
            "/peak_increase_db",
            name,
        );
        "/comparison"
    } else {
        ""
    };
    if expected
        .pointer(&format!("{base}/reference/method"))
        .is_some()
    {
        relax_all(
            &mut actual,
            expected,
            &format!("{base}/reference/levels"),
            "",
            name,
        );
        relax_all(
            &mut actual,
            expected,
            &format!("{base}/delta_levels"),
            "",
            name,
        );
        relax(
            &mut actual,
            expected,
            &format!("{base}/max_increase/delta_db"),
            name,
        );
        relax(
            &mut actual,
            expected,
            &format!("{base}/min_change/delta_db"),
            name,
        );
    }
    assert_eq!(
        ori_monitoring::python_canonical_json(&actual).unwrap(),
        ori_monitoring::python_canonical_json(expected).unwrap(),
        "{name}"
    );
}
