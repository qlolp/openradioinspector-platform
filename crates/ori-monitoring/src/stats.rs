//! Order statistics shared by the monitoring kernels.
//!
//! Every function orders values by `f64::total_cmp`, so `-0.0` precedes `+0.0`
//! as in `np.sort`. Callers keep their own averaging formula.

/// The two middle values of a sample in ascending order.
/// Both are the same value when the sample length is odd.
#[derive(Clone, Copy, Debug)]
pub(crate) struct Middle {
    pub(crate) low: f64,
    pub(crate) high: f64,
    pub(crate) even: bool,
}

impl Middle {
    /// Middle of a non-empty sorted sample.
    pub(crate) fn of_sorted(sorted: &[f64]) -> Self {
        let mid = sorted.len() / 2;
        let even = sorted.len().is_multiple_of(2);
        Self {
            low: sorted[if even { mid - 1 } else { mid }],
            high: sorted[mid],
            even,
        }
    }

    /// Middle of a non-empty sample in any order. Reorders `values`.
    pub(crate) fn select(values: &mut [f64]) -> Self {
        let mid = values.len() / 2;
        let even = values.len().is_multiple_of(2);
        let (below, high, _) = values.select_nth_unstable_by(mid, f64::total_cmp);
        let high = *high;
        let low = if even {
            below.iter().copied().fold(below[0], |best, value| {
                if value.total_cmp(&best).is_gt() {
                    value
                } else {
                    best
                }
            })
        } else {
            high
        };
        Self { low, high, even }
    }
}

/// Calls `visit(index, middle)` for every index of `values` with the middle of
/// the window `index - radius ..= index + radius`, clipped at both ends.
/// `scratch` holds the sorted window and is reused between calls.
pub(crate) fn rolling_middle(
    values: &[f64],
    radius: usize,
    scratch: &mut Vec<f64>,
    mut visit: impl FnMut(usize, Middle),
) {
    let len = values.len();
    let mut end = radius.min(len);
    scratch.clear();
    scratch.extend_from_slice(&values[..end]);
    scratch.sort_unstable_by(f64::total_cmp);
    let mut start = 0;
    for index in 0..len {
        let entering = (end < len && end - index <= radius).then(|| {
            end += 1;
            values[end - 1]
        });
        let leaving = (index - start > radius).then(|| {
            start += 1;
            values[start - 1]
        });
        match (entering, leaving) {
            (Some(new), Some(old)) => replace(scratch, old, new),
            (Some(new), None) => {
                let at = position(scratch, new);
                scratch.insert(at, new);
            }
            (None, Some(old)) => {
                let at = position(scratch, old);
                scratch.remove(at);
            }
            (None, None) => {}
        }
        visit(index, Middle::of_sorted(scratch));
    }
}

fn position(sorted: &[f64], value: f64) -> usize {
    sorted.partition_point(|probe| probe.total_cmp(&value).is_lt())
}

/// Swaps `old` for `new` in a sorted window with a single shift.
fn replace(sorted: &mut [f64], old: f64, new: f64) {
    let from = position(sorted, old);
    let to = position(sorted, new);
    if to > from {
        sorted.copy_within(from + 1..to, from);
        sorted[to - 1] = new;
    } else {
        sorted.copy_within(to..from, to + 1);
        sorted[to] = new;
    }
}

#[cfg(test)]
pub(crate) mod testing {
    /// SplitMix64 generator for reproducible test inputs.
    pub(crate) struct Rng(pub(crate) u64);

    impl Rng {
        pub(crate) fn next(&mut self) -> u64 {
            self.0 = self.0.wrapping_add(0x9E37_79B9_7F4A_7C15);
            let mut z = self.0;
            z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
            z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
            z ^ (z >> 31)
        }

        pub(crate) fn below(&mut self, bound: usize) -> usize {
            (self.next() % bound as u64) as usize
        }

        pub(crate) fn unit(&mut self) -> f64 {
            (self.next() >> 11) as f64 / (1u64 << 53) as f64
        }

        /// A finite value drawn from one of several awkward families.
        pub(crate) fn sample(&mut self, family: usize) -> f64 {
            const EXTREMES: [f64; 10] = [
                -0.0,
                0.0,
                f64::MAX,
                f64::MIN,
                f64::MAX / 2.0,
                f64::MIN / 2.0,
                f64::MIN_POSITIVE,
                f64::from_bits(1),
                -f64::from_bits(3),
                1.5,
            ];
            match family % 4 {
                0 => -110.0 + 80.0 * self.unit(),
                1 => self.below(5) as f64 - 2.0,
                2 => [-0.0, 0.0, -0.0, 0.0, 0.5][self.below(5)],
                _ => EXTREMES[self.below(EXTREMES.len())],
            }
        }

        pub(crate) fn samples(&mut self, len: usize, family: usize) -> Vec<f64> {
            (0..len).map(|_| self.sample(family)).collect()
        }
    }

    pub(crate) fn bits(values: &[f64]) -> Vec<u64> {
        values.iter().map(|value| value.to_bits()).collect()
    }
}

#[cfg(test)]
mod tests {
    use super::testing::Rng;
    use super::*;

    fn reference(values: &[f64]) -> (u64, u64, bool) {
        let mut sorted = values.to_vec();
        sorted.sort_by(f64::total_cmp);
        let mid = sorted.len() / 2;
        let even = sorted.len().is_multiple_of(2);
        let low = if even { sorted[mid - 1] } else { sorted[mid] };
        (low.to_bits(), sorted[mid].to_bits(), even)
    }

    fn key(middle: Middle) -> (u64, u64, bool) {
        (middle.low.to_bits(), middle.high.to_bits(), middle.even)
    }

    #[test]
    fn select_matches_full_sort() {
        let mut rng = Rng(1);
        for len in 1..200 {
            for family in 0..4 {
                let mut values = rng.samples(len, family);
                let expected = reference(&values);
                assert_eq!(key(Middle::select(&mut values)), expected, "len {len}");
            }
        }
    }

    #[test]
    fn negative_zero_precedes_positive_zero() {
        let middle = Middle::select(&mut [0.0, -0.0]);
        assert!(middle.low.is_sign_negative() && middle.high.is_sign_positive());
    }

    #[test]
    fn rolling_middle_matches_per_window_sort() {
        let mut rng = Rng(2);
        let mut scratch = vec![f64::NAN; 7];
        for radius in 0..=50 {
            for len in [
                0,
                1,
                2,
                3,
                10,
                2 * radius,
                2 * radius + 1,
                2 * radius + 2,
                130,
            ] {
                let family = rng.below(4);
                let values = rng.samples(len, family);
                let mut seen = 0;
                rolling_middle(&values, radius, &mut scratch, |index, middle| {
                    assert_eq!(index, seen);
                    seen += 1;
                    let window =
                        &values[index.saturating_sub(radius)..(index + radius + 1).min(len)];
                    assert_eq!(
                        key(middle),
                        reference(window),
                        "r={radius} n={len} i={index}"
                    );
                });
                assert_eq!(seen, len);
            }
        }
    }
}
