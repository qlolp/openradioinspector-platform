use crate::{MAX_JSON_BYTES, MonitoringError, Result};
use serde_json::Value;
use sha2::{Digest, Sha256};

const VOLATILE: [&str; 5] = [
    "sequence",
    "connection_id",
    "segment_id",
    "revision",
    "tune_sequence",
];

trait Sink {
    fn len(&self) -> usize;
    fn push_raw(&mut self, text: &str);
    fn push(&mut self, text: &str) -> Result<()> {
        if self.len().saturating_add(text.len()) > MAX_JSON_BYTES {
            return Err(MonitoringError::LimitExceeded("JSON bytes"));
        }
        self.push_raw(text);
        Ok(())
    }
}

impl Sink for String {
    fn len(&self) -> usize {
        String::len(self)
    }
    fn push_raw(&mut self, text: &str) {
        self.push_str(text);
    }
}

struct CountSink(usize);
impl Sink for CountSink {
    fn len(&self) -> usize {
        self.0
    }
    fn push_raw(&mut self, text: &str) {
        self.0 += text.len();
    }
}

struct Sha256Sink<'a> {
    hash: &'a mut Sha256,
    bytes: usize,
}
impl Sink for Sha256Sink<'_> {
    fn len(&self) -> usize {
        self.bytes
    }
    fn push_raw(&mut self, text: &str) {
        self.hash.update(text.as_bytes());
        self.bytes += text.len();
    }
}

/// Validate canonical JSON depth, finite numbers, and byte budget without allocating an output buffer.
pub(crate) fn validate_canonical(value: &Value) -> Result<usize> {
    let mut sink = CountSink(0);
    write(value, &mut sink, 0)?;
    Ok(sink.0)
}

/// Stream canonical JSON directly into a SHA-256 hasher while enforcing `MAX_JSON_BYTES` from `initial_bytes`.
pub(crate) fn write_canonical_to_sha256(
    value: &Value,
    hash: &mut Sha256,
    initial_bytes: usize,
) -> Result<usize> {
    if initial_bytes > MAX_JSON_BYTES {
        return Err(MonitoringError::LimitExceeded("JSON bytes"));
    }
    let mut sink = Sha256Sink {
        hash,
        bytes: initial_bytes,
    };
    write(value, &mut sink, 0)?;
    Ok(sink.bytes)
}

/// Preserve extension values exactly; remove only the Python volatile key set.
pub fn stable(value: &Value) -> Result<Value> {
    validate_canonical(value)?;
    fn filter(value: &Value) -> Value {
        match value {
            Value::Object(map) => Value::Object(
                map.iter()
                    .filter(|(key, _)| !VOLATILE.contains(&key.as_str()))
                    .map(|(key, value)| (key.clone(), filter(value)))
                    .collect(),
            ),
            Value::Array(items) => Value::Array(items.iter().map(filter).collect()),
            _ => value.clone(),
        }
    }
    Ok(filter(value))
}

/// Python json.dumps(sort_keys=True, ensure_ascii=True, allow_nan=False)
/// with its default comma/colon spaces and shortest IEEE-754 float repr.
pub fn python_canonical_json(value: &Value) -> Result<String> {
    let mut output = String::new();
    write(value, &mut output, 0)?;
    Ok(output)
}

pub(crate) fn format_u64_stack(mut value: u64, buf: &mut [u8; 20]) -> &str {
    let mut pos = buf.len();
    loop {
        pos -= 1;
        buf[pos] = b'0' + (value % 10) as u8;
        value /= 10;
        if value == 0 {
            break;
        }
    }
    std::str::from_utf8(&buf[pos..]).expect("ASCII digits")
}

fn format_i64_stack(value: i64, buf: &mut [u8; 21]) -> &str {
    if value >= 0 {
        let mut ubuf = [0u8; 20];
        let s = format_u64_stack(value as u64, &mut ubuf);
        let start = buf.len() - s.len();
        buf[start..].copy_from_slice(s.as_bytes());
        std::str::from_utf8(&buf[start..]).expect("ASCII digits")
    } else {
        let mut ubuf = [0u8; 20];
        let s = format_u64_stack(value.unsigned_abs(), &mut ubuf);
        let start = buf.len() - s.len() - 1;
        buf[start] = b'-';
        buf[start + 1..].copy_from_slice(s.as_bytes());
        std::str::from_utf8(&buf[start..]).expect("ASCII digits")
    }
}

fn string(value: &str, output: &mut impl Sink) -> Result<()> {
    output.push("\"")?;
    let bytes = value.as_bytes();
    let mut plain_start = 0usize;
    for (idx, ch) in value.char_indices() {
        let escaped: Option<&str> = match ch {
            '"' => Some("\\\""),
            '\\' => Some("\\\\"),
            '\u{8}' => Some("\\b"),
            '\u{c}' => Some("\\f"),
            '\n' => Some("\\n"),
            '\r' => Some("\\r"),
            '\t' => Some("\\t"),
            ch if (' '..='~').contains(&ch) => None,
            _ => Some(""),
        };
        if let Some(rep) = escaped {
            if plain_start < idx {
                let slice =
                    std::str::from_utf8(&bytes[plain_start..idx]).expect("valid char boundary");
                output.push(slice)?;
            }
            if !rep.is_empty() {
                output.push(rep)?;
            } else {
                let mut units = [0; 2];
                const HEX: &[u8; 16] = b"0123456789abcdef";
                for &mut unit in ch.encode_utf16(&mut units) {
                    let esc = [
                        b'\\',
                        b'u',
                        HEX[((unit >> 12) & 0xf) as usize],
                        HEX[((unit >> 8) & 0xf) as usize],
                        HEX[((unit >> 4) & 0xf) as usize],
                        HEX[(unit & 0xf) as usize],
                    ];
                    output.push(std::str::from_utf8(&esc).expect("ASCII hex"))?;
                }
            }
            plain_start = idx + ch.len_utf8();
        }
    }
    if plain_start < bytes.len() {
        let slice = std::str::from_utf8(&bytes[plain_start..]).expect("valid char boundary");
        output.push(slice)?;
    }
    output.push("\"")
}

fn write(value: &Value, output: &mut impl Sink, depth: usize) -> Result<()> {
    if depth > 64 {
        return Err(MonitoringError::LimitExceeded("JSON depth"));
    }
    match value {
        Value::Null => output.push("null"),
        Value::Bool(value) => output.push(if *value { "true" } else { "false" }),
        Value::String(value) => string(value, output),
        Value::Number(value) => {
            if value.is_u64()
                && let Some(u) = value.as_u64()
            {
                let mut buf = [0u8; 20];
                return output.push(format_u64_stack(u, &mut buf));
            }
            if value.is_i64()
                && let Some(i) = value.as_i64()
            {
                let mut buf = [0u8; 21];
                return output.push(format_i64_stack(i, &mut buf));
            }
            let token = value.to_string();
            if !token.contains(['.', 'e', 'E']) {
                let digits = token.strip_prefix('-').unwrap_or(&token);
                if digits.is_empty() || !digits.bytes().all(|byte| byte.is_ascii_digit()) {
                    return Err(MonitoringError::Json("invalid integer".into()));
                }
                return output.push(if token == "-0" { "0" } else { &token });
            }
            let number = token
                .parse::<f64>()
                .map_err(|_| MonitoringError::Json("invalid number".into()))?;
            if !number.is_finite() {
                return Err(MonitoringError::Json("nonfinite number".into()));
            }
            // serde_json's shortest-roundtrip algorithm resolves ties to even,
            // matching Python repr. Rust Debug chooses a different last digit
            // for exact halfway cases such as 1000000000000000.25.
            let representation = serde_json::to_string(&number)
                .map_err(|error| MonitoringError::Json(error.to_string()))?;
            // serde_json uses fixed notation down to exponent -5; Python
            // switches at -4. Both switch to exponent notation above 15.
            let magnitude = representation.trim_start_matches('-');
            if let Some(digits) = magnitude.strip_prefix("0.0000")
                && !digits.starts_with('0')
                && !digits.is_empty()
            {
                let (first, tail) = digits.split_at(1);
                let sign = if number.is_sign_negative() { "-" } else { "" };
                let decimal = if tail.is_empty() { "" } else { "." };
                return output.push(&format!("{sign}{first}{decimal}{tail}e-05"));
            }
            if let Some((coefficient, exponent)) = representation.split_once('e') {
                let exponent: i32 = exponent
                    .parse()
                    .map_err(|_| MonitoringError::Json("invalid exponent".into()))?;
                output.push(&format!("{coefficient}e{exponent:+03}"))
            } else {
                output.push(&representation)
            }
        }
        Value::Array(items) => {
            output.push("[")?;
            for (index, item) in items.iter().enumerate() {
                if index > 0 {
                    output.push(", ")?;
                }
                write(item, output, depth + 1)?;
            }
            output.push("]")
        }
        Value::Object(map) => {
            output.push("{")?;
            let mut keys: Vec<_> = map.keys().collect();
            keys.sort();
            for (index, key) in keys.into_iter().enumerate() {
                if index > 0 {
                    output.push(", ")?;
                }
                string(key, output)?;
                output.push(": ")?;
                write(&map[key], output, depth + 1)?;
            }
            output.push("}")
        }
    }
}
