//! Runtime-only legacy policies. Science/device ownership remain Core callbacks.
mod completion;
mod detection;
mod effects;
mod handoff;
mod policy;
mod regions;
mod service;
mod state;
pub use effects::*;
pub use regions::{DetectionError, detect_regions};
pub use service::AutomationService;
pub use state::AutomationConfig;
