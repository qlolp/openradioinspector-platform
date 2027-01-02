use crate::{SensorResult, SettingDescriptor, identifier, invalid};
use serde::{Deserialize, Serialize};
use std::collections::BTreeSet;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum DriverRole {
    SpectrumAnalyzer,
    Receiver,
    /// Non-RF or auxiliary sensor producing scalar channels.
    Sensor,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ChannelKind {
    Spectrum,
    ReceiverObservation,
    Scalar,
}

/// How far the driver has been verified. Never upgraded from marketing data.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Validation {
    Synthetic,
    NotRun,
    Hardware,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct ChannelDescriptor {
    pub id: String,
    pub title: String,
    pub kind: ChannelKind,
    /// Original unit reported by the device.
    pub unit: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub quantity: Option<String>,
}
impl ChannelDescriptor {
    pub fn new(id: &str, title: &str, kind: ChannelKind, unit: &str) -> Self {
        Self {
            id: id.into(),
            title: title.into(),
            kind,
            unit: unit.into(),
            quantity: None,
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct SerialRates {
    pub default_baud: u32,
    pub allowed_baud: Vec<u32>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum Connection {
    /// No external endpoint, for example a simulator.
    Internal,
    /// Byte stream opened and exclusively reserved by the host.
    Serial(SerialRates),
    /// Network endpoint such as `host:port`, opened by the driver itself.
    Network,
}
impl Connection {
    pub fn serial(default_baud: u32, allowed_baud: &[u32]) -> Self {
        Self::Serial(SerialRates {
            default_baud,
            allowed_baud: allowed_baud.to_vec(),
        })
    }
    pub fn requires_endpoint(&self) -> bool {
        !matches!(self, Self::Internal)
    }
}

/// A directed relation this driver accepts towards another instance.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct LinkDescriptor {
    pub kind: String,
    pub title: String,
    pub target_roles: Vec<DriverRole>,
    pub max_links: u32,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct DriverDescriptor {
    /// Stable identifier stored as `settings.adapter` of a stream.
    pub id: String,
    pub title: String,
    pub description: String,
    pub role: DriverRole,
    /// Value expected in the stream `level_unit`.
    pub unit: String,
    pub simulated: bool,
    pub validation: Validation,
    pub connection: Connection,
    pub channels: Vec<ChannelDescriptor>,
    pub settings: Vec<SettingDescriptor>,
    /// When false, the settings schema is authoritative and unknown keys fail.
    pub additional_settings: bool,
    pub capabilities: Vec<String>,
    pub profiles: Vec<String>,
    pub links: Vec<LinkDescriptor>,
    /// Limit on instances of this driver inside one combination.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_instances: Option<u32>,
}

impl DriverDescriptor {
    pub fn new(id: &str, title: &str, role: DriverRole, unit: &str) -> Self {
        Self {
            id: id.into(),
            title: title.into(),
            description: String::new(),
            role,
            unit: unit.into(),
            simulated: false,
            validation: Validation::NotRun,
            connection: Connection::Internal,
            channels: Vec::new(),
            settings: Vec::new(),
            additional_settings: false,
            capabilities: Vec::new(),
            profiles: Vec::new(),
            links: Vec::new(),
            max_instances: None,
        }
    }

    pub fn channel(&self, id: &str) -> Option<&ChannelDescriptor> {
        self.channels.iter().find(|channel| channel.id == id)
    }

    pub fn has_capability(&self, capability: &str) -> bool {
        self.capabilities.iter().any(|item| item == capability)
    }

    pub(crate) fn check(&self) -> SensorResult<()> {
        let fail = |reason: &str| Err(invalid(format!("Driver {}: {reason}", self.id)));
        if !identifier(&self.id) {
            return fail("invalid identifier");
        }
        if self.title.trim().is_empty() || self.unit.trim().is_empty() {
            return fail("title and unit are required");
        }
        if self.simulated != (self.validation == Validation::Synthetic) {
            return fail("synthetic validation must match the simulated flag");
        }
        if self.max_instances == Some(0) {
            return fail("max_instances must be positive");
        }
        if let Connection::Serial(rates) = &self.connection
            && (rates.default_baud == 0 || !rates.allowed_baud.contains(&rates.default_baud))
        {
            return fail("default baud must be one of the allowed rates");
        }
        if self.channels.is_empty() {
            return fail("at least one channel is required");
        }
        let expected = match self.role {
            DriverRole::SpectrumAnalyzer => ChannelKind::Spectrum,
            DriverRole::Receiver => ChannelKind::ReceiverObservation,
            DriverRole::Sensor => ChannelKind::Scalar,
        };
        let mut seen = BTreeSet::new();
        for channel in &self.channels {
            if !identifier(&channel.id) || !seen.insert(channel.id.as_str()) {
                return fail("invalid or duplicate channel");
            }
            if channel.unit.trim().is_empty() {
                return fail("channel unit is required");
            }
            if channel.kind != expected {
                return fail("channel kind does not match the role");
            }
        }
        if expected != ChannelKind::Scalar
            && (self.channels.len() != 1 || self.channels[0].unit != self.unit)
        {
            return fail("radio drivers expose one channel in the stream unit");
        }
        let mut seen = BTreeSet::new();
        for setting in &self.settings {
            if !identifier(&setting.key) || !seen.insert(setting.key.as_str()) {
                return fail("invalid or duplicate setting");
            }
            setting.check_declaration()?;
        }
        let mut seen = BTreeSet::new();
        for link in &self.links {
            if !identifier(&link.kind)
                || !seen.insert(link.kind.as_str())
                || link.target_roles.is_empty()
                || link.max_links == 0
            {
                return fail("invalid link declaration");
            }
        }
        Ok(())
    }
}

/// Whether the current host can start the driver.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Availability {
    pub available: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub unavailable_reason: Option<String>,
}
impl Availability {
    pub fn ready() -> Self {
        Self {
            available: true,
            unavailable_reason: None,
        }
    }
    pub fn unavailable(reason: &str) -> Self {
        Self {
            available: false,
            unavailable_reason: Some(reason.into()),
        }
    }
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct CatalogEntry {
    #[serde(flatten)]
    pub descriptor: DriverDescriptor,
    #[serde(flatten)]
    pub availability: Availability,
}
