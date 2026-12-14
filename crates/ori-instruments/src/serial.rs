//! Explicit native serial connector. Listing OS candidates does not open a port.
//! Core ownership/cutover policy must be established before calling `open`.
use crate::{InstrumentError, Result};
use serde::{Deserialize, Serialize};
use tokio_serial::{
    ClearBuffer, DataBits, FlowControl, Parity, SerialPort, SerialPortBuilderExt, SerialStream,
    StopBits,
};

/// Names reported by the OS. Device identity is verified only after the operator starts collection.
pub fn available_port_names() -> std::io::Result<Vec<String>> {
    Ok(serialport::available_ports()
        .map_err(std::io::Error::from)?
        .into_iter()
        .map(|port| port.port_name)
        .collect())
}

/// Match the OS-enumerated connector, including its USB serial, without opening it.
pub fn usb_identity(path: &str) -> Option<String> {
    let ports = serialport::available_ports().ok()?;
    fn key(path: &str) -> &str {
        #[cfg(target_os = "macos")]
        if let Some(name) = path
            .strip_prefix("/dev/cu.")
            .or_else(|| path.strip_prefix("/dev/tty."))
        {
            return name;
        }
        path
    }
    let mut ids = ports
        .into_iter()
        .filter(|p| key(&p.port_name) == key(path))
        .filter_map(|p| match p.port_type {
            serialport::SerialPortType::UsbPort(usb) => {
                let serial = usb.serial_number.filter(|s| !s.trim().is_empty())?;
                Some(format!("{:04x}:{:04x}:{}", usb.vid, usb.pid, serial))
            }
            _ => None,
        });
    let first = ids.next()?;
    ids.all(|id| id == first).then_some(first)
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SerialOptions {
    pub path: String,
    pub baud: u32,
}
impl SerialOptions {
    /// Validation performs no physical I/O.
    pub fn validate(&self) -> Result<()> {
        if self.path.trim().is_empty()
            || self.path.contains('\0')
            || self.path.contains("://")
            || !matches!(self.baud, 9600 | 19200 | 38400 | 57600 | 115200 | 500_000)
        {
            return Err(InstrumentError::InvalidRequest(
                "explicit native serial path and supported baud required".into(),
            ));
        }
        #[cfg(windows)]
        validate_windows_com_port(&self.path)?;
        Ok(())
    }
}
pub fn validate_windows_com_port(path: &str) -> Result<String> {
    let name = path
        .strip_prefix("\\\\.\\")
        .unwrap_or(path)
        .to_ascii_uppercase();
    let digits = name.strip_prefix("COM").unwrap_or("");
    if digits.is_empty() || digits.starts_with('0') || !digits.bytes().all(|b| b.is_ascii_digit()) {
        return Err(InstrumentError::InvalidRequest(
            "native COM name required".into(),
        ));
    }
    Ok(name)
}
/// Opens only the supplied native path, configures 8N1/no flow control, and
/// excludes cooperating Unix serial owners. This function requires hardware.
pub fn open(options: &SerialOptions) -> Result<SerialStream> {
    options.validate()?;
    configure(native_open(options).map_err(serial_error)?)
}

fn native_open(options: &SerialOptions) -> serialport::Result<SerialStream> {
    let builder = tokio_serial::new(&options.path, options.baud)
        .data_bits(DataBits::Eight)
        .parity(Parity::None)
        .stop_bits(StopBits::One)
        .flow_control(FlowControl::None)
        .dtr_on_open(false);
    // Pinned serialport 4.10.1 acquires TIOCEXCL + nonblocking exclusive
    // flock before reading or changing termios. Never replace this with a
    // post-open set_exclusive call; the existing Python core uses flock.
    #[cfg(unix)]
    let builder = builder.exclusive(true);
    builder.open_native_async()
}

// Windows may still hold the previous CP210x handle just after a session
// closes. serialport 4.10 maps both ERROR_ACCESS_DENIED and a missing device
// to NoDevice. Never retry an unbound port, configuration or protocol I/O.
#[cfg(windows)]
pub async fn open_bound(options: &SerialOptions, expected_usb: &str) -> Result<SerialStream> {
    options.validate()?;
    let stream = retry_bound_open(
        || usb_identity(&options.path).as_deref() == Some(expected_usb),
        || native_open(options),
    )
    .await?;
    configure(stream)
}

#[cfg(any(windows, test))]
async fn retry_bound_open<T>(
    matches_usb: impl Fn() -> bool,
    mut open: impl FnMut() -> serialport::Result<T>,
) -> Result<T> {
    // Keep the whole retry inside the caller's connect timeout and ownership
    // lease. Dropping this future cancels the wait and all subsequent opens.
    let mut delays = [50, 100, 200, 400, 800].into_iter();
    loop {
        if !matches_usb() {
            return Err(InstrumentError::InvalidRequest(
                "Expected USB device is no longer on the selected port".into(),
            ));
        }
        match open() {
            Ok(stream) => return Ok(stream),
            Err(e) if e.kind() == serialport::ErrorKind::NoDevice => {
                let Some(ms) = delays.next() else {
                    return Err(serial_error(e));
                };
                tokio::time::sleep(std::time::Duration::from_millis(ms)).await;
            }
            Err(e) => return Err(serial_error(e)),
        }
    }
}

fn configure(mut stream: SerialStream) -> Result<SerialStream> {
    stream
        .write_data_terminal_ready(false)
        .map_err(serial_error)?;
    stream.write_request_to_send(false).map_err(serial_error)?;
    // Windows CP210x/STM CDC: ClearBuffer::All after async open cancels overlapped
    // I/O and makes the next read return os error 995. Sync serialport is fine;
    // skip purge here so receive setup can talk to the instrument.
    #[cfg(unix)]
    stream.clear(ClearBuffer::All).map_err(serial_error)?;
    #[cfg(windows)]
    {
        let _ = ClearBuffer::All;
    }
    Ok(stream)
}
fn serial_error(error: tokio_serial::Error) -> InstrumentError {
    InstrumentError::Io(std::io::Error::other(error))
}

#[cfg(test)]
mod reopen_tests {
    use super::*;
    use serialport::{Error, ErrorKind};
    use std::cell::Cell;

    fn busy() -> Error {
        Error::new(ErrorKind::NoDevice, "unavailable")
    }

    #[tokio::test(start_paused = true)]
    async fn retries_only_transient_open_and_returns_the_handle_once() {
        let mut attempts = 0;
        let handle = retry_bound_open(
            || true,
            || {
                attempts += 1;
                if attempts < 3 { Err(busy()) } else { Ok(17) }
            },
        )
        .await
        .unwrap();
        assert_eq!((attempts, handle), (3, 17));
    }

    #[tokio::test(start_paused = true)]
    async fn refuses_changed_usb_and_unrelated_errors() {
        let calls = Cell::new(0);
        let result = retry_bound_open(
            || calls.get() == 0,
            || {
                calls.set(calls.get() + 1);
                Err::<(), _>(busy())
            },
        )
        .await;
        assert!(matches!(result, Err(InstrumentError::InvalidRequest(_))));
        assert_eq!(calls.get(), 1);
        let mut attempts = 0;
        let result = retry_bound_open(
            || true,
            || {
                attempts += 1;
                Err::<(), _>(Error::new(ErrorKind::InvalidInput, "bad settings"))
            },
        )
        .await;
        assert!(result.is_err());
        assert_eq!(attempts, 1);
    }

    #[tokio::test(start_paused = true)]
    async fn persistent_failure_is_bounded_and_cancellation_stops_reopening() {
        use std::time::Duration;
        let mut attempts = 0;
        let result = retry_bound_open(
            || true,
            || {
                attempts += 1;
                Err::<(), _>(busy())
            },
        )
        .await;
        assert!(result.is_err());
        assert_eq!(attempts, 6);
        let mut calls = 0;
        let opening = retry_bound_open(
            || true,
            || {
                calls += 1;
                Err::<(), _>(busy())
            },
        );
        assert!(
            tokio::time::timeout(Duration::from_millis(5), opening)
                .await
                .is_err()
        );
        tokio::time::sleep(Duration::from_secs(2)).await;
        assert_eq!(calls, 1);
    }
}
