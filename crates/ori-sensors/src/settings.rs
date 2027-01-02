use crate::{DriverDescriptor, SensorResult, invalid};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::BTreeMap;

pub type Settings = BTreeMap<String, Value>;

/// Keys consumed by the host for every driver.
const HOST_KEYS: [&str; 3] = ["adapter", "period_s", "max_consecutive_errors"];

#[derive(Clone, Debug, PartialEq)]
pub enum SettingKind {
    Integer {
        min: u64,
        max: u64,
        choices: Vec<u64>,
    },
    Number {
        min: Option<f64>,
        max: Option<f64>,
    },
    Boolean,
    Text {
        choices: Vec<String>,
    },
    Object,
    List,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(try_from = "Wire", into = "Wire")]
pub struct SettingDescriptor {
    pub key: String,
    pub title: String,
    pub kind: SettingKind,
    pub required: bool,
    /// Only primitive defaults are published.
    pub default: Option<Value>,
    pub unit: Option<String>,
}

/// Flat wire form that every generated contract client can represent.
#[derive(Default, Serialize, Deserialize)]
struct Wire {
    key: String,
    title: String,
    kind: String,
    required: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    unit: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    min: Option<serde_json::Number>,
    #[serde(skip_serializing_if = "Option::is_none")]
    max: Option<serde_json::Number>,
    #[serde(skip_serializing_if = "Option::is_none")]
    integer_choices: Option<Vec<u64>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    text_choices: Option<Vec<String>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    default_number: Option<serde_json::Number>,
    #[serde(skip_serializing_if = "Option::is_none")]
    default_text: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    default_boolean: Option<bool>,
}

impl From<SettingDescriptor> for Wire {
    fn from(s: SettingDescriptor) -> Self {
        let mut wire = Wire {
            key: s.key,
            title: s.title,
            required: s.required,
            unit: s.unit,
            ..Wire::default()
        };
        wire.kind = match s.kind {
            SettingKind::Integer { min, max, choices } => {
                wire.min = Some(min.into());
                wire.max = Some(max.into());
                wire.integer_choices = (!choices.is_empty()).then_some(choices);
                "integer"
            }
            SettingKind::Number { min, max } => {
                wire.min = min.and_then(serde_json::Number::from_f64);
                wire.max = max.and_then(serde_json::Number::from_f64);
                "number"
            }
            SettingKind::Boolean => "boolean",
            SettingKind::Text { choices } => {
                wire.text_choices = (!choices.is_empty()).then_some(choices);
                "text"
            }
            SettingKind::Object => "object",
            SettingKind::List => "list",
        }
        .into();
        match s.default {
            Some(Value::Number(v)) => wire.default_number = Some(v),
            Some(Value::String(v)) => wire.default_text = Some(v),
            Some(Value::Bool(v)) => wire.default_boolean = Some(v),
            _ => {}
        }
        wire
    }
}

impl TryFrom<Wire> for SettingDescriptor {
    type Error = String;
    fn try_from(w: Wire) -> Result<Self, String> {
        let bound = |v: &Option<serde_json::Number>| {
            v.as_ref()
                .and_then(serde_json::Number::as_u64)
                .ok_or_else(|| "integer bounds required".to_owned())
        };
        let kind = match w.kind.as_str() {
            "integer" => SettingKind::Integer {
                min: bound(&w.min)?,
                max: bound(&w.max)?,
                choices: w.integer_choices.unwrap_or_default(),
            },
            "number" => SettingKind::Number {
                min: w.min.and_then(|v| v.as_f64()),
                max: w.max.and_then(|v| v.as_f64()),
            },
            "boolean" => SettingKind::Boolean,
            "text" => SettingKind::Text {
                choices: w.text_choices.unwrap_or_default(),
            },
            "object" => SettingKind::Object,
            "list" => SettingKind::List,
            other => return Err(format!("unknown setting type {other}")),
        };
        Ok(Self {
            key: w.key,
            title: w.title,
            kind,
            required: w.required,
            default: w
                .default_number
                .map(Value::Number)
                .or(w.default_text.map(Value::String))
                .or(w.default_boolean.map(Value::Bool)),
            unit: w.unit,
        })
    }
}

impl SettingDescriptor {
    pub fn new(key: &str, title: &str, kind: SettingKind) -> Self {
        Self {
            key: key.into(),
            title: title.into(),
            kind,
            required: false,
            default: None,
            unit: None,
        }
    }
    pub fn integer(key: &str, title: &str, min: u64, max: u64) -> Self {
        Self::new(
            key,
            title,
            SettingKind::Integer {
                min,
                max,
                choices: Vec::new(),
            },
        )
    }
    pub fn hz(key: &str, title: &str, min: u64, max: u64) -> Self {
        Self::integer(key, title, min, max).unit("Hz")
    }
    pub fn integer_choice(key: &str, title: &str, choices: &[u64]) -> Self {
        Self::new(
            key,
            title,
            SettingKind::Integer {
                min: choices.iter().copied().min().unwrap_or(0),
                max: choices.iter().copied().max().unwrap_or(0),
                choices: choices.to_vec(),
            },
        )
    }
    pub fn number(key: &str, title: &str, min: Option<f64>, max: Option<f64>) -> Self {
        Self::new(key, title, SettingKind::Number { min, max })
    }
    pub fn text(key: &str, title: &str, choices: &[&str]) -> Self {
        Self::new(
            key,
            title,
            SettingKind::Text {
                choices: choices.iter().map(|choice| (*choice).into()).collect(),
            },
        )
    }
    pub fn required(mut self) -> Self {
        self.required = true;
        self
    }
    pub fn default_value(mut self, value: impl Into<Value>) -> Self {
        self.default = Some(value.into());
        self
    }
    pub fn unit(mut self, unit: &str) -> Self {
        self.unit = Some(unit.into());
        self
    }

    pub(crate) fn check_declaration(&self) -> SensorResult<()> {
        let ordered = match &self.kind {
            SettingKind::Integer { min, max, choices } => {
                min <= max && choices.iter().all(|c| (min..=max).contains(&c))
            }
            SettingKind::Number { min, max } => {
                min.is_none_or(f64::is_finite)
                    && max.is_none_or(f64::is_finite)
                    && min.zip(*max).is_none_or(|(min, max)| min <= max)
            }
            _ => true,
        };
        if !ordered {
            return Err(invalid(format!("Invalid range for setting {}", self.key)));
        }
        match &self.default {
            Some(Value::Object(_) | Value::Array(_)) => Err(invalid(format!(
                "Setting {} cannot have a structured default",
                self.key
            ))),
            Some(value) => self.check(value),
            None => Ok(()),
        }
    }

    pub fn check(&self, value: &Value) -> SensorResult<()> {
        let valid = match &self.kind {
            SettingKind::Integer { min, max, choices } => value.as_u64().is_some_and(|v| {
                (min..=max).contains(&&v) && (choices.is_empty() || choices.contains(&v))
            }),
            SettingKind::Number { min, max } => value.as_f64().is_some_and(|v| {
                v.is_finite() && min.is_none_or(|m| v >= m) && max.is_none_or(|m| v <= m)
            }),
            SettingKind::Boolean => value.is_boolean(),
            SettingKind::Text { choices } => value.as_str().is_some_and(|v| {
                v.len() <= 4096 && (choices.is_empty() || choices.iter().any(|c| c == v))
            }),
            SettingKind::Object => value.is_object(),
            SettingKind::List => value.is_array(),
        };
        if valid {
            Ok(())
        } else {
            Err(invalid(format!("Invalid value for setting {}", self.key)))
        }
    }
}

impl DriverDescriptor {
    /// Strict schema validation used by drivers that do not bring their own.
    pub fn check_settings(&self, settings: &Settings) -> SensorResult<()> {
        if !self.additional_settings
            && let Some(key) = settings.keys().find(|key| {
                !HOST_KEYS.contains(&key.as_str())
                    && !(key.as_str() == "baud"
                        && matches!(self.connection, crate::Connection::Serial(_)))
                    && !self.settings.iter().any(|setting| &setting.key == *key)
            })
        {
            return Err(invalid(format!("Unsupported setting {key}")));
        }
        if let (crate::Connection::Serial(rates), Some(baud)) =
            (&self.connection, settings.get("baud"))
            && !baud
                .as_u64()
                .is_some_and(|b| rates.allowed_baud.iter().any(|r| u64::from(*r) == b))
        {
            return Err(invalid("Invalid value for setting baud"));
        }
        for setting in &self.settings {
            match settings.get(&setting.key) {
                Some(value) => setting.check(value)?,
                None if setting.required => {
                    return Err(invalid(format!("Setting {} is required", setting.key)));
                }
                None => {}
            }
        }
        Ok(())
    }
}
