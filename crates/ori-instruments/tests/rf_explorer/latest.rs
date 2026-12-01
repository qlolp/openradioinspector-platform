use super::*;
use ori_instruments::RfExplorerDetectorPolicy;

fn normal() -> String {
    CONFIG.replace(",004\r\n", ",000\r\n")
}
async fn reply(peer: &mut DuplexStream, config: &str) {
    expect_bytes(peer, QUERY).await;
    peer.write_all(BANNER).await.unwrap();
    peer.write_all(MODEL).await.unwrap();
    peer.write_all(config.as_bytes()).await.unwrap();
}
fn check() -> ExecutionCheck {
    Arc::new(|| Ok(()))
}

#[tokio::test(start_paused = true)]
async fn periodic_normal_drains_a_fast_peer_without_replaying_its_stale_fifo() {
    let (wire, mut peer) = duplex(8192);
    let mut device = RfExplorer::new(wire, None, IoLimits::default())
        .unwrap()
        .with_detector_policy(RfExplorerDetectorPolicy::Normal);
    let (ack_tx, mut ack_rx) = tokio::sync::mpsc::channel::<()>(1);
    let (sent_tx, mut sent_rx) = tokio::sync::mpsc::channel::<()>(1);
    let producer = tokio::spawn(async move {
        reply(&mut peer, &normal()).await;
        for tick in 0..240 {
            for j in 0..40 {
                tokio::time::sleep(Duration::from_millis(25)).await;
                peer.write_all(&sweep(&[((tick * 40 + j) % 250) as u8; 112]))
                    .await
                    .unwrap();
            }
            sent_tx.send(()).await.unwrap();
            ack_rx.recv().await.unwrap();
        }
    });
    device.prepare().await.unwrap();
    for tick in 0..240 {
        sent_rx.recv().await.unwrap();
        let before = chrono::Utc::now();
        let sample = device.poll_latest_checked(check()).await.unwrap();
        assert_eq!(
            sample.levels,
            vec![-f64::from(((tick * 40 + 39) % 250) as u8) / 2.; 112]
        );
        assert!(
            before <= sample.interval.started_at
                && sample.interval.started_at <= sample.interval.ended_at
                && sample.interval.ended_at <= chrono::Utc::now()
        );
        assert_eq!(sample.settings["timing_source"], "host_frame_read");
        assert_eq!(sample.settings["detector"], "normal");
        ack_tx.send(()).await.unwrap();
    }
    assert_eq!(device.status()["skipped_complete_sweeps"], 240 * 39);
    producer.await.unwrap();
}

#[tokio::test]
async fn damaged_sweep_requires_fresh_matching_profile_before_another_sample() {
    for changed in [false, true] {
        let (device, mut peer) = setup(None);
        let mut device = device.with_detector_policy(RfExplorerDetectorPolicy::Normal);
        let peer_task = tokio::spawn(async move {
            reply(&mut peer, &normal()).await;
            let mut backlog = sweep(&[50; 112]);
            let mut damaged = sweep(&[33; 112]);
            damaged.remove(65); // Missing byte splices the next header into the terminator.
            backlog.extend(damaged);
            backlog.extend(sweep(&[61; 112]));
            // Even a full stale profile must not authorize queued levels.
            backlog.extend(BANNER);
            backlog.extend(MODEL);
            backlog.extend(normal().bytes());
            backlog.extend(sweep(&[71; 112]));
            peer.write_all(&backlog).await.unwrap();
            let profile = if changed {
                normal().replace("00015,0000", "00030,0000")
            } else {
                normal()
            };
            reply(&mut peer, &profile).await;
            peer.write_all(&sweep(&[84; 112])).await.unwrap();
        });
        device.prepare().await.unwrap();
        let sample = device.poll_latest_checked(check()).await;
        if changed {
            assert!(matches!(sample, Err(InstrumentError::Rejected(_))));
            assert_eq!(device.status()["restart_required"], true);
        } else {
            assert_eq!(sample.unwrap().levels, vec![-42.; 112]);
            assert_eq!(device.status()["profile_verified"], true);
            assert_eq!(device.status()["stream_resynchronizations"], 1);
            assert_eq!(device.status()["skipped_complete_sweeps"], 1);
        }
        peer_task.await.unwrap();
    }
}

#[tokio::test(start_paused = true)]
async fn timed_out_partial_record_can_recover_once_but_a_second_loss_fails_closed() {
    for repeated in [false, true] {
        let (wire, mut peer) = duplex(2048);
        let mut analyzer = RfExplorer::new(
            wire,
            None,
            IoLimits {
                text_timeout: Duration::from_millis(200),
                scan_timeout: Duration::from_secs(1),
                ..IoLimits::default()
            },
        )
        .unwrap()
        .with_detector_policy(RfExplorerDetectorPolicy::Normal);
        let producer = tokio::spawn(async move {
            reply(&mut peer, &normal()).await;
            peer.write_all(b"$Sp\x10\x20").await.unwrap(); // No trailing bytes arrive.
            reply(&mut peer, &normal()).await;
            if repeated {
                let mut broken = sweep(&[8; 112]);
                broken.pop();
                broken.push(b'!');
                peer.write_all(&broken).await.unwrap();
            }
            peer.write_all(&sweep(&[82; 112])).await.unwrap();
            let mut extra = Vec::new();
            peer.read_to_end(&mut extra).await.unwrap();
            assert!(extra.is_empty(), "at most one C0 per bounded poll");
        });
        analyzer.prepare().await.unwrap();
        let sample = analyzer.poll_latest_checked(check()).await;
        if repeated {
            assert!(matches!(sample, Err(InstrumentError::Protocol(_))));
            assert_eq!(analyzer.status()["restart_required"], true);
        } else {
            assert_eq!(sample.unwrap().levels, vec![-41.; 112]);
        }
        analyzer.close().await.unwrap();
        producer.await.unwrap();
    }
}

#[tokio::test]
async fn visible_control_changes_and_wrong_lengths_fail_without_a_recovery_query() {
    for fault in [
        b"#C+4\r\n".to_vec(),
        normal().replace("00015,0000", "00030,0000").into_bytes(),
        sweep(&[82; 111]),
        BANNER.to_vec(),
    ] {
        let (device, mut peer) = setup(None);
        let mut analyzer = device.with_detector_policy(RfExplorerDetectorPolicy::Normal);
        let producer = tokio::spawn(async move {
            reply(&mut peer, &normal()).await;
            let mut wire = sweep(&[60; 112]);
            wire.extend(fault);
            wire.extend(sweep(&[82; 112]));
            peer.write_all(&wire).await.unwrap();
            let mut extra = Vec::new();
            peer.read_to_end(&mut extra).await.unwrap();
            assert!(extra.is_empty());
        });
        analyzer.prepare().await.unwrap();
        assert!(analyzer.poll_latest_checked(check()).await.is_err());
        assert_eq!(analyzer.status()["profile_verified"], false);
        analyzer.close().await.unwrap();
        producer.await.unwrap();
    }
}

#[tokio::test]
async fn permanently_readable_input_is_bounded_and_the_next_poll_starts_at_a_record_boundary() {
    let (io, mut peer) = duplex(192 * 1024);
    let mut analyzer = RfExplorer::new(io, None, IoLimits::default())
        .unwrap()
        .with_detector_policy(RfExplorerDetectorPolicy::Normal);
    let producer = tokio::spawn(async move {
        reply(&mut peer, &normal()).await;
        let mut queued = sweep(&[80; 112]).repeat(1023);
        queued.extend(sweep(&[82; 112]));
        queued.extend(sweep(&[84; 112]));
        peer.write_all(&queued).await.unwrap();
    });
    analyzer.prepare().await.unwrap();
    assert_eq!(
        analyzer.poll_latest_checked(check()).await.unwrap().levels,
        vec![-41.; 112]
    );
    assert_eq!(
        analyzer.poll_latest_checked(check()).await.unwrap().levels,
        vec![-42.; 112]
    );
    assert_eq!(analyzer.status()["skipped_complete_sweeps"], 1023);
    producer.await.unwrap();
}

#[tokio::test]
async fn lost_header_and_orphaned_payload_cannot_publish_before_a_new_identity() {
    let (device, mut peer) = setup(None);
    let mut analyzer = device.with_detector_policy(RfExplorerDetectorPolicy::Normal);
    let producer = tokio::spawn(async move {
        reply(&mut peer, &normal()).await;
        let mut gap = vec![0xaa; 87];
        gap.extend(b"\r\n");
        gap.extend(sweep(&[28; 112]));
        peer.write_all(&gap).await.unwrap();
        reply(&mut peer, &normal()).await;
        peer.write_all(&sweep(&[82; 112])).await.unwrap();
    });
    analyzer.prepare().await.unwrap();
    assert_eq!(
        analyzer.poll_latest_checked(check()).await.unwrap().levels,
        vec![-41.; 112]
    );
    assert_eq!(analyzer.status()["stream_resynchronizations"], 1);
    producer.await.unwrap();
}
