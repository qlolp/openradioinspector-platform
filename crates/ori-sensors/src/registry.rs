use crate::{
    Availability, CatalogEntry, Driver, DriverDescriptor, Host, SensorError, SensorResult,
    Standalone, invalid,
};
use std::sync::Arc;

/// Drivers known to this build, kept in registration order.
pub struct Registry<H: Host = Standalone> {
    drivers: Vec<Arc<dyn Driver<H>>>,
}

impl<H: Host> Clone for Registry<H> {
    fn clone(&self) -> Self {
        Self {
            drivers: self.drivers.clone(),
        }
    }
}
impl<H: Host> Default for Registry<H> {
    fn default() -> Self {
        Self {
            drivers: Vec::new(),
        }
    }
}

impl<H: Host> Registry<H> {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn register(&mut self, driver: impl Driver<H>) -> SensorResult<()> {
        self.register_shared(Arc::new(driver))
    }

    pub fn register_shared(&mut self, driver: Arc<dyn Driver<H>>) -> SensorResult<()> {
        let descriptor = driver.descriptor();
        descriptor.check()?;
        if self.get(&descriptor.id).is_some() {
            return Err(invalid(format!(
                "Driver {} is already registered",
                descriptor.id
            )));
        }
        self.drivers.push(driver);
        Ok(())
    }

    pub fn get(&self, id: &str) -> Option<&Arc<dyn Driver<H>>> {
        self.drivers.iter().find(|d| d.descriptor().id == id)
    }

    pub fn require(&self, id: &str) -> SensorResult<&Arc<dyn Driver<H>>> {
        self.get(id)
            .ok_or_else(|| SensorError::Unsupported(format!("Unknown driver {id}")))
    }

    pub fn drivers(&self) -> impl Iterator<Item = &Arc<dyn Driver<H>>> {
        self.drivers.iter()
    }

    pub fn validate(&self, id: &str, config: H::Config<'_>) -> Result<&DriverDescriptor, H::Error> {
        let driver = self.require(id)?;
        driver.validate(config)?;
        Ok(driver.descriptor())
    }

    pub fn catalog(
        &self,
        availability: impl Fn(&DriverDescriptor) -> Availability,
    ) -> Vec<CatalogEntry> {
        self.drivers
            .iter()
            .map(|driver| CatalogEntry {
                descriptor: driver.descriptor().clone(),
                availability: availability(driver.descriptor()),
            })
            .collect()
    }
}
