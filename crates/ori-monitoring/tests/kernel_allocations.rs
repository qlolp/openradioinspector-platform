//! The number of heap allocations per sweep must not grow with the grid size,
//! and the memory an exceedance run retains must not grow with its length.

#[path = "kernel_support/mod.rs"]
mod support;

use ori_monitoring::archive_baseline::BaselineBuilder;
use ori_monitoring::exceedance::{MaskBuilder, RelativeBuilder};
use std::alloc::{GlobalAlloc, Layout, System};
use std::cell::Cell;
use support::{OwnedSweep, grid, mask};

struct CountingAllocator;

thread_local! {
    static ALLOCATIONS: Cell<usize> = const { Cell::new(0) };
    static LIVE_BYTES: Cell<isize> = const { Cell::new(0) };
}

fn resize(delta: isize) {
    let _ = LIVE_BYTES.try_with(|live| live.set(live.get() + delta));
}

fn record() {
    let _ = ALLOCATIONS.try_with(|count| count.set(count.get() + 1));
}

// SAFETY: every call is forwarded unchanged to the system allocator.
unsafe impl GlobalAlloc for CountingAllocator {
    unsafe fn alloc(&self, layout: Layout) -> *mut u8 {
        record();
        resize(layout.size() as isize);
        unsafe { System.alloc(layout) }
    }
    unsafe fn dealloc(&self, pointer: *mut u8, layout: Layout) {
        resize(-(layout.size() as isize));
        unsafe { System.dealloc(pointer, layout) }
    }
    unsafe fn realloc(&self, pointer: *mut u8, layout: Layout, size: usize) -> *mut u8 {
        record();
        resize(size as isize - layout.size() as isize);
        unsafe { System.realloc(pointer, layout, size) }
    }
}

#[global_allocator]
static GLOBAL: CountingAllocator = CountingAllocator;

fn allocations(work: impl FnOnce()) -> usize {
    let before = ALLOCATIONS.get();
    work();
    ALLOCATIONS.get() - before
}

/// Sweeps whose levels rise over time, so every sweep sets a new maximum.
fn rising(points: usize, level: impl Fn(usize, usize) -> f64) -> Vec<OwnedSweep> {
    let grid = grid(points);
    (0..40)
        .map(|i| OwnedSweep::new(i, &grid, (0..points).map(|p| level(i, p)).collect()))
        .collect()
}

/// Allocations after a warm-up that lets internal buffers reach their size.
fn steady(sweeps: &[OwnedSweep], mut add: impl FnMut(&OwnedSweep)) -> usize {
    for sweep in &sweeps[..20] {
        add(sweep);
    }
    allocations(|| sweeps[20..].iter().for_each(&mut add))
}

fn assert_flat(name: &str, measure: impl Fn(usize) -> usize) {
    let (small, large) = (measure(256), measure(4096));
    assert!(
        large <= small + 20,
        "{name}: {small} allocations at 256 points, {large} at 4096"
    );
}

#[test]
fn relative_builder_allocations_do_not_scale_with_points() {
    assert_flat("relative", |points| {
        let sweeps = rising(points, |i, p| {
            if p == points / 2 {
                -80.0 + i as f64
            } else {
                -100.0 + (p % 7) as f64 * 0.1
            }
        });
        let mut builder = RelativeBuilder::new(21, 6.0);
        steady(&sweeps, |s| builder.add(&s.input()).unwrap())
    });
}

#[test]
fn mask_builder_allocations_do_not_scale_with_points() {
    assert_flat("mask", |points| {
        let sweeps = rising(points, |i, _| -80.0 + i as f64);
        let mut builder = MaskBuilder::new(mask(&[(0, -90.0), (1_000_000_000, -90.0)])).unwrap();
        steady(&sweeps, |s| builder.add(&s.input()).unwrap())
    });
}

#[test]
fn baseline_allocations_do_not_scale_with_points() {
    assert_flat("baseline", |points| {
        let sweeps = rising(points, |i, p| -100.0 + ((i + p) % 5) as f64);
        let mut builder = BaselineBuilder::new(6.0);
        steady(&sweeps, |s| builder.add_baseline(&s.input()).unwrap())
            + allocations(|| builder.finish_baseline().unwrap())
    });
}

/// Bytes a builder gains between two points of a long run on one grid.
fn growth(mut add: impl FnMut(&OwnedSweep)) -> isize {
    let grid = grid(64);
    let mut feed = |range: std::ops::Range<usize>| {
        for i in range {
            let mut levels = vec![-100.0; grid.len()];
            levels[32] = -60.0;
            add(&OwnedSweep::new(i, &grid, levels));
        }
    };
    // The region heap is full well before the first measurement.
    feed(0..2_000);
    let before = LIVE_BYTES.get();
    feed(2_000..12_000);
    LIVE_BYTES.get() - before
}

#[test]
fn exceedance_builders_bound_retained_sweep_identities() {
    let mut relative = RelativeBuilder::new(21, 6.0);
    let mut masked = MaskBuilder::new(mask(&[(0, -90.0), (1_000_000_000, -90.0)])).unwrap();
    for (name, grown) in [
        ("relative", growth(|s| relative.add(&s.input()).unwrap())),
        ("mask", growth(|s| masked.add(&s.input()).unwrap())),
    ] {
        assert!(grown < 64 * 1024, "{name}: grew by {grown} bytes");
    }
}
