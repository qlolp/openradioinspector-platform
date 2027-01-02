use crate::{
    DriverDescriptor, Host, InstanceConfig, MAX_INSTANCES, Registry, SensorResult, Standalone,
    invalid,
};
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet};

/// Directed relation between two instances, for example a checking receiver.
#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Link {
    pub kind: String,
    pub from: String,
    pub to: String,
}

/// An arbitrary set of driver instances with optional links.
#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Combination {
    pub instances: Vec<InstanceConfig>,
    #[serde(default)]
    pub links: Vec<Link>,
}

impl Registry<Standalone> {
    pub fn validate_combination(&self, combination: &Combination) -> SensorResult<()> {
        self.validate_combination_with(combination, |instance| {
            self.validate(&instance.driver_id, instance)
        })
    }
}

impl<H: Host> Registry<H> {
    /// Validate a combination, letting the host check each instance itself.
    pub fn validate_combination_with<'r>(
        &'r self,
        combination: &Combination,
        validate: impl Fn(&InstanceConfig) -> Result<&'r DriverDescriptor, H::Error>,
    ) -> Result<(), H::Error> {
        if combination.instances.is_empty() || combination.instances.len() > MAX_INSTANCES {
            return Err(invalid(format!(
                "A combination holds 1 to {MAX_INSTANCES} instances"
            ))
            .into());
        }
        let mut members: BTreeMap<&str, &DriverDescriptor> = BTreeMap::new();
        let mut counts: BTreeMap<&str, u32> = BTreeMap::new();
        let mut endpoints = BTreeSet::new();
        for instance in &combination.instances {
            let id = instance.instance_id.as_str();
            if id.trim().is_empty() || id.len() > 200 {
                return Err(invalid("Invalid instance identifier").into());
            }
            let descriptor = validate(instance)?;
            if members.insert(id, descriptor).is_some() {
                return Err(invalid(format!("Duplicate instance {id}")).into());
            }
            let count = counts.entry(descriptor.id.as_str()).or_default();
            *count += 1;
            if descriptor.max_instances.is_some_and(|max| *count > max) {
                return Err(invalid(format!("Too many instances of {}", descriptor.id)).into());
            }
            if descriptor.connection.requires_endpoint()
                && let Some(endpoint) = instance.endpoint.as_deref()
                && !endpoints.insert(endpoint.trim())
            {
                return Err(invalid(format!("Endpoint {endpoint} is used twice")).into());
            }
        }
        let mut links = BTreeSet::new();
        let mut per_kind: BTreeMap<(&str, &str), u32> = BTreeMap::new();
        for link in &combination.links {
            let (Some(from), Some(to)) = (
                members.get(link.from.as_str()),
                members.get(link.to.as_str()),
            ) else {
                return Err(invalid("Link refers to an unknown instance").into());
            };
            if link.from == link.to || !links.insert(link) {
                return Err(invalid("Self or duplicate link").into());
            }
            let declared = from
                .links
                .iter()
                .find(|declared| declared.kind == link.kind)
                .filter(|declared| declared.target_roles.contains(&to.role))
                .ok_or_else(|| {
                    invalid(format!("{} does not accept link {}", from.id, link.kind))
                })?;
            let count = per_kind.entry((&link.from, &link.kind)).or_default();
            *count += 1;
            if *count > declared.max_links {
                return Err(invalid(format!("Too many {} links", link.kind)).into());
            }
        }
        Ok(())
    }
}
