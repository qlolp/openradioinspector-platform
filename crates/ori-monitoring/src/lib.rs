//! Pure deterministic robust-city-v1 parity detector. No archive, HTTP, runtime
//! ownership or hardware I/O; the core persists checkpoints and evidence.
pub mod analysis;
pub mod archive_baseline;
mod canonical;
pub mod conclusion;
pub mod counts;
pub mod detail;
mod detector;
pub mod dossier;
pub mod exceedance;
pub mod field_guard;
pub mod intercept;
pub mod journal;
mod models;
pub mod period;
pub mod rfe;
pub mod scan;
pub mod smart_guard;
mod stats;
pub use canonical::{python_canonical_json, stable};
pub use detector::{Detector, build_baseline, canonical_fingerprint_json, fingerprint};
pub use models::*;
pub use ori_contracts::Sweep;
pub use scan::{ScanBand, ScanPlan, ScanWindow};
