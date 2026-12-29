//! Atomic read-only relative-period and mask-period readers over SQLite.

use crate::period_conclusion::stream_period_sweeps_tx;
use crate::{Archive, Result};
use ori_monitoring::exceedance::{
    MaskBuilder, MaskEnvelope, MaskRequest, RelativeBuilder, RelativeEnvelope, RelativeRequest,
};

const RELATIVE_UNSCHEDULED: &str = "Архив не согласован: есть свипы сеанса без порядкового номера поступления; относительный порог не строится";
const MASK_UNSCHEDULED: &str = "Архив не согласован: есть свипы сеанса без порядкового номера поступления; маска не проверяется";

fn read_relative_tx(
    db: &rusqlite::Connection,
    session_id: &str,
    request: &RelativeRequest,
) -> Result<std::result::Result<RelativeEnvelope, String>> {
    let mut builder = RelativeBuilder::new(request.window_points, request.margin_db);
    match stream_period_sweeps_tx(
        db,
        session_id,
        request.stream_id.as_deref(),
        request.from.as_deref(),
        request.from_us,
        request.until.as_deref(),
        request.until_us,
        RELATIVE_UNSCHEDULED,
        |sweep| builder.add(sweep),
    )? {
        Ok(boundary) => Ok(builder.finish(
            request.from.as_deref(),
            request.until.as_deref(),
            boundary,
            request.window_points,
            request.margin_db,
        )),
        Err(err) => Ok(Err(err)),
    }
}

fn read_mask_tx(
    db: &rusqlite::Connection,
    session_id: &str,
    request: &MaskRequest,
) -> Result<std::result::Result<MaskEnvelope, String>> {
    let mut builder = match MaskBuilder::new(request.mask.clone()) {
        Ok(builder) => builder,
        Err(message) => return Ok(Err(message)),
    };
    match stream_period_sweeps_tx(
        db,
        session_id,
        request.stream_id.as_deref(),
        request.from.as_deref(),
        request.from_us,
        request.until.as_deref(),
        request.until_us,
        MASK_UNSCHEDULED,
        |sweep| builder.add(sweep),
    )? {
        Ok(boundary) => {
            Ok(builder.finish(request.from.as_deref(), request.until.as_deref(), boundary))
        }
        Err(err) => Ok(Err(err)),
    }
}

impl Archive {
    pub async fn relative_period(
        &self,
        session_id: &str,
        request: RelativeRequest,
    ) -> Result<std::result::Result<RelativeEnvelope, String>> {
        let session_id = session_id.to_owned();
        self.inner
            .read(move |db| read_relative_tx(db, &session_id, &request))
            .await
    }

    pub async fn mask_period(
        &self,
        session_id: &str,
        request: MaskRequest,
    ) -> Result<std::result::Result<MaskEnvelope, String>> {
        let session_id = session_id.to_owned();
        self.inner
            .read(move |db| read_mask_tx(db, &session_id, &request))
            .await
    }
}
