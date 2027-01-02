//! Registry of native read-only scientific analyses served by `ori-core`.
//!
//! Each group of analyses owns one module that exports `ANALYSES`. A method
//! that no module registers keeps using the optional Python worker. Kernels
//! are pure: they see one bounded archive snapshot and the request payload.
//! See `docs/native-analysis.md`.

pub mod common;
pub mod compare;
pub mod context;
pub mod dvb_map;
pub mod frequency;
pub mod observation;
pub mod thresholds;
pub mod web_analyses;
pub mod window;

use serde_json::Value;

/// Upper bound shared with the Python worker protocol.
pub const MAX_MESSAGE_BYTES: usize = 16 * 1024 * 1024;
pub const MAX_SWEEPS: usize = 33;
pub const MAX_CANDIDATES: usize = 1000;

/// One consistent archive snapshot. `session` is `Null` when the session does
/// not exist, so kernels validate the request before looking it up.
#[derive(Debug, Clone, Copy)]
pub struct Input<'a> {
    pub session_id: &'a str,
    pub session: &'a Value,
    pub sweeps: &'a [Value],
    pub candidates: &'a [Value],
    pub payload: &'a Value,
}

impl<'a> Input<'a> {
    pub fn session(&self) -> Result<&'a Value> {
        if self.session.is_null() {
            Err(Error::session_not_found(self.session_id))
        } else {
            Ok(self.session)
        }
    }

    pub fn sweep(&self, id: &str) -> Result<&'a Value> {
        self.sweeps
            .iter()
            .find(|sweep| sweep["id"] == id && sweep["session_id"] == self.session_id)
            .ok_or_else(|| Error::sweep_not_found(id))
    }

    pub fn candidate(&self, id: &str) -> Result<&'a Value> {
        self.candidates
            .iter()
            .find(|candidate| candidate["id"] == id && candidate["session_id"] == self.session_id)
            .ok_or_else(|| Error::candidate_not_found(id))
    }
}

/// Public API failure with the status and code of the Python implementation.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Error {
    pub status: u16,
    pub code: &'static str,
    pub message: String,
}

pub type Result<T> = std::result::Result<T, Error>;

impl Error {
    pub fn new(status: u16, code: &'static str, message: impl Into<String>) -> Self {
        Self {
            status,
            code,
            message: message.into(),
        }
    }
    pub fn invalid(message: impl Into<String>) -> Self {
        Self::new(400, "invalid_request", message)
    }
    pub fn missing_field(field: &str) -> Self {
        Self::new(400, "missing_field", format!("Отсутствует поле: {field}"))
    }
    pub fn protocol(message: impl Into<String>) -> Self {
        Self::new(400, "protocol_error", message)
    }
    pub fn session_not_found(id: &str) -> Self {
        Self::new(404, "session_not_found", format!("Сеанс не найден: {id}"))
    }
    pub fn sweep_not_found(id: &str) -> Self {
        Self::new(404, "sweep_not_found", format!("Свип не найден: {id}"))
    }
    pub fn candidate_not_found(id: &str) -> Self {
        Self::new(
            404,
            "candidate_not_found",
            format!("Кандидат не найден: {id}"),
        )
    }
    /// A 409 refusal such as `context_incompatible` or `mask_incompatible`.
    pub fn incompatible(code: &'static str, message: impl Into<String>) -> Self {
        Self::new(409, code, message)
    }
    pub fn resource_limit(message: impl Into<String>) -> Self {
        Self::new(413, "resource_limit", message)
    }
    pub fn internal() -> Self {
        Self::new(500, "internal_error", "Analysis worker failed")
    }
}

/// Archive records a kernel needs. Malformed requests select nothing, and the
/// kernel then reports the validation error.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Sources {
    /// The selection `ori-core` already uses for the Python worker.
    Default,
    Ids {
        sweeps: Vec<String>,
        candidates: Vec<String>,
    },
    /// The anchor with its actual neighbours in the same stream.
    Context {
        sweep_id: String,
        before: usize,
        after: usize,
    },
}

pub type Kernel = fn(&Input<'_>) -> Result<Value>;

#[derive(Clone, Copy)]
pub struct Analysis {
    /// Method name of the scientific dispatcher, e.g. `sweep_intercept`.
    pub method: &'static str,
    pub run: Kernel,
    pub sources: Option<fn(&Value) -> Sources>,
}

impl Analysis {
    pub const fn new(method: &'static str, run: Kernel) -> Self {
        Self {
            method,
            run,
            sources: None,
        }
    }

    pub const fn with_sources(
        method: &'static str,
        run: Kernel,
        sources: fn(&Value) -> Sources,
    ) -> Self {
        Self {
            method,
            run,
            sources: Some(sources),
        }
    }

    pub fn select(&self, payload: &Value) -> Sources {
        self.sources
            .map_or(Sources::Default, |sources| sources(payload))
    }

    /// Run the kernel inside the same envelope limits as the Python worker.
    pub fn execute(&self, input: &Input<'_>) -> Result<Value> {
        if !input.payload.is_object() {
            return Err(Error::protocol("payload must be an object"));
        }
        if input.sweeps.len() > MAX_SWEEPS || input.candidates.len() > MAX_CANDIDATES {
            return Err(Error::resource_limit("Source count limit exceeded"));
        }
        let request =
            serde_json::to_vec(&(input.session, input.sweeps, input.candidates, input.payload))
                .map_err(|_| Error::internal())?;
        if request.len() > MAX_MESSAGE_BYTES {
            return Err(Error::resource_limit("Request byte limit exceeded"));
        }
        drop(request);
        let result = (self.run)(input)?;
        let response = ori_contracts::to_json_vec(&result)
            .map_err(|_| Error::protocol("Result is not finite UTF-8 JSON"))?;
        if response.len() > MAX_MESSAGE_BYTES {
            return Err(Error::resource_limit("Response byte limit exceeded"));
        }
        Ok(result)
    }
}

const GROUPS: [&[Analysis]; 7] = [
    observation::ANALYSES,
    web_analyses::ANALYSES,
    compare::ANALYSES,
    thresholds::ANALYSES,
    window::ANALYSES,
    frequency::ANALYSES,
    dvb_map::ANALYSES,
];

pub fn registered() -> impl Iterator<Item = &'static Analysis> {
    GROUPS.into_iter().flatten()
}

pub fn lookup(method: &str) -> Option<&'static Analysis> {
    registered().find(|analysis| analysis.method == method)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn every_method_is_registered_once() {
        let mut seen = std::collections::HashSet::new();
        for analysis in registered() {
            assert!(seen.insert(analysis.method), "{}", analysis.method);
        }
        assert!(lookup("unknown_method").is_none());
    }

    #[test]
    fn envelope_limits_apply_before_and_after_the_kernel() {
        fn echo(input: &Input<'_>) -> Result<Value> {
            Ok(input.payload.clone())
        }
        fn huge(_: &Input<'_>) -> Result<Value> {
            Ok(Value::String("x".repeat(MAX_MESSAGE_BYTES)))
        }
        let payload = json!({});
        let input = Input {
            session_id: "s",
            session: &Value::Null,
            sweeps: &[],
            candidates: &[],
            payload: &payload,
        };
        let kernel = Analysis::new("echo", echo);
        assert_eq!(kernel.select(&payload), Sources::Default);
        assert_eq!(kernel.execute(&input).unwrap(), payload);
        let list = json!([]);
        let error = kernel
            .execute(&Input {
                payload: &list,
                ..input
            })
            .unwrap_err();
        assert_eq!((error.status, error.code), (400, "protocol_error"));
        let sweeps = vec![Value::Null; MAX_SWEEPS + 1];
        let error = kernel
            .execute(&Input {
                sweeps: &sweeps,
                ..input
            })
            .unwrap_err();
        assert_eq!((error.status, error.code), (413, "resource_limit"));
        let error = Analysis::new("huge", huge).execute(&input).unwrap_err();
        assert_eq!((error.status, error.code), (413, "resource_limit"));
        assert_eq!(input.session().unwrap_err().code, "session_not_found");
        assert_eq!(input.sweep("x").unwrap_err().code, "sweep_not_found");
        assert_eq!(
            input.candidate("x").unwrap_err().code,
            "candidate_not_found"
        );
    }
}
