//! Sample a continuously broadcasting Standard at a slower archive cadence.
//! Keep one candidate; every intervening control record still passes the protocol parser.
use super::{
    Configuration, Detector, Frame, MAX_INTERVENING_FRAMES, drain_before_query, missing_frame,
    normal_required, protocol::frame_after_first, read_profile, reset_error, send,
};
use crate::{InstrumentError, IoLimits, OperationInterval, Result};
use chrono::Utc;
use std::{future::poll_fn, pin::Pin, task::Poll};
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, ReadBuf};

/// Take one available leading byte, without waiting for a new record.
async fn ready_byte(io: &mut (impl AsyncRead + Unpin)) -> Result<Option<u8>> {
    // A cooperative yield from Tokio is not an empty receive queue. Only this
    // single-byte readiness check is unconstrained, never the parsing loop.
    tokio::task::unconstrained(poll_fn(|cx| {
        let mut byte = [0; 1];
        let mut buf = ReadBuf::new(&mut byte);
        match Pin::new(&mut *io).poll_read(cx, &mut buf) {
            Poll::Pending => Poll::Ready(Ok(None)),
            Poll::Ready(Ok(())) => Poll::Ready(Ok(buf.filled().first().copied())),
            Poll::Ready(Err(e)) => Poll::Ready(Err(e.into())),
        }
    }))
    .await
}

#[derive(Default)]
pub(super) struct StreamStats {
    pub skipped: u64,
    pub resynchronizations: u64,
}

pub(super) async fn read_latest(
    io: &mut (impl AsyncRead + AsyncWrite + Unpin),
    limits: &IoLimits,
    expected: &Configuration,
    stats: &mut StreamStats,
) -> Result<(Vec<u8>, OperationInterval)> {
    let mut candidate = None;
    let mut recovered = false;
    for _ in 0..MAX_INTERVENING_FRAMES {
        let started_at = Utc::now();
        let first = if candidate.is_some() {
            let Some(byte) = ready_byte(io).await? else {
                break;
            };
            byte
        } else {
            io.read_u8().await?
        };
        let read = frame_after_first(io, limits, first, started_at);
        // A stalled partial binary record cannot borrow the whole acquisition
        // deadline: reserve time for one read-only identity/configuration query.
        let frame = if first == b'$' {
            tokio::time::timeout(limits.text_timeout.min(limits.scan_timeout / 2), read)
                .await
                .unwrap_or(Ok(Frame::LostBoundary(
                    "RF Explorer partial binary record timed out",
                )))?
        } else {
            read.await?
        };
        match frame {
            Frame::Sweep(counts, interval) => {
                if counts.len() != expected.points {
                    return Err(InstrumentError::Protocol(
                        "RF Explorer sweep length differs from device configuration".into(),
                    ));
                }
                if candidate.replace((counts, interval)).is_some() {
                    stats.skipped = stats.skipped.saturating_add(1);
                }
            }
            Frame::LostBoundary(reason) => {
                if recovered {
                    return Err(InstrumentError::Protocol(reason.into()));
                }
                if candidate.take().is_some() {
                    stats.skipped = stats.skipped.saturating_add(1);
                }
                tokio::time::timeout(limits.text_timeout, async {
                    drain_before_query(io, limits).await?;
                    send(io, b"#\x04C0", limits).await?;
                    let first = io.read_u8().await?;
                    let actual = read_profile(io, first, limits, true).await?;
                    if actual != *expected {
                        return Err(InstrumentError::Rejected(
                            "RF Explorer C0 differs from pre-gap Normal readback".into(),
                        ));
                    }
                    Ok(())
                })
                .await
                .map_err(|_| InstrumentError::Timeout)??;
                recovered = true;
                stats.resynchronizations = stats.resynchronizations.saturating_add(1);
            }
            Frame::Configuration(updated) if updated != *expected => {
                return Err(InstrumentError::Rejected(
                    "RF Explorer receive configuration changed during fixed Normal acquisition"
                        .into(),
                ));
            }
            Frame::Detector(mode) if mode != Detector::NORMAL => return Err(normal_required()),
            Frame::Reset => return Err(reset_error()),
            Frame::Model | Frame::Configuration(_) | Frame::Detector(_) | Frame::Auxiliary => {}
        }
    }
    candidate.ok_or_else(missing_frame)
}
