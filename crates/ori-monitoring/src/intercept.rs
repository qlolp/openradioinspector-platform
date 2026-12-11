//! Pure Rust bit-exact port of `radioinspector.sweep_intercept` (`periodic_scan_bounds`).
//!
//! Computes timing-only lower, sequential, and upper intercept bounds from recorded sweep
//! UTC microsecond intervals without claiming detection probability (`detection_probability: None`).

use serde::{Deserialize, Serialize};
use std::cmp::Ordering;

pub const MAX_INTERCEPT_DURATIONS: usize = 16;
pub const MAX_INTERCEPT_DURATION_SECONDS: f64 = 86_400.0;

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct SpreadSeconds {
    pub min: Option<f64>,
    pub median: Option<f64>,
    pub max: Option<f64>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct GuaranteedSeconds {
    pub lower: Option<f64>,
    pub sequential: Option<f64>,
    pub upper: Option<f64>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct InterceptEstimate {
    pub seconds: f64,
    pub lower: Option<f64>,
    pub sequential: Option<f64>,
    pub upper: Option<f64>,
}

/// Python reports the integer `0` when no revisit cycle exists and a float
/// otherwise, so the JSON spelling is kept apart from the numeric value.
#[derive(Debug, Clone, Copy, PartialEq, Deserialize)]
#[serde(untagged)]
pub enum ZeroOrSeconds {
    Zero(u8),
    Seconds(f64),
}

impl ZeroOrSeconds {
    fn seconds(value: f64) -> Self {
        Self::Seconds(value)
    }
}

impl PartialEq<f64> for ZeroOrSeconds {
    fn eq(&self, other: &f64) -> bool {
        match self {
            Self::Zero(value) => f64::from(*value) == *other,
            Self::Seconds(value) => value == other,
        }
    }
}

impl Serialize for ZeroOrSeconds {
    fn serialize<S: serde::Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        match self {
            Self::Zero(value) => serializer.serialize_u8(*value),
            Self::Seconds(value) => serializer.serialize_f64(*value),
        }
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct InterceptBoundsSummary {
    pub method: &'static str,
    pub durations_seconds: Vec<f64>,
    pub cycle_count: usize,
    pub cycle_time_seconds: ZeroOrSeconds,
    pub covered_time_seconds: ZeroOrSeconds,
    pub covered_fraction: Option<f64>,
    pub revisit_seconds: SpreadSeconds,
    pub covered_cycle_seconds: SpreadSeconds,
    pub blind_seconds: SpreadSeconds,
    pub guaranteed_seconds: GuaranteedSeconds,
    pub intercept: Vec<InterceptEstimate>,
    pub detection_probability: Option<f64>,
}

pub fn validate_durations_seconds(durations: &[f64]) -> Result<Vec<f64>, &'static str> {
    if durations.is_empty() || durations.len() > MAX_INTERCEPT_DURATIONS {
        return Err("durations_seconds должен быть списком из 1–16 длительностей");
    }
    let mut values = Vec::with_capacity(durations.len());
    for &value in durations {
        if !value.is_finite() || value <= 0.0 || value > MAX_INTERCEPT_DURATION_SECONDS {
            return Err(
                "Каждая длительность должна быть конечным числом секунд больше 0 и не больше 86400",
            );
        }
        values.push(value);
    }
    values.sort_by(|a, b| a.total_cmp(b));
    if values.windows(2).any(|pair| pair[0] == pair[1]) {
        return Err("Длительности должны быть различными");
    }
    Ok(values)
}

/// Minimal exact non-negative arbitrary-precision integer (`base 2^32`, little-endian limbs)
/// for exact IEEE-754 dyadic rational microsecond arithmetic.
#[derive(Clone, Debug, PartialEq, Eq)]
struct BigU(Vec<u32>);

impl BigU {
    fn zero() -> Self {
        Self(Vec::new())
    }

    fn from_u128(mut v: u128) -> Self {
        let mut limbs = Vec::new();
        while v > 0 {
            limbs.push((v & 0xFFFF_FFFF) as u32);
            v >>= 32;
        }
        Self(limbs)
    }

    fn is_zero(&self) -> bool {
        self.0.is_empty()
    }

    fn trim(&mut self) {
        while self.0.last() == Some(&0) {
            self.0.pop();
        }
    }

    fn bit_len(&self) -> usize {
        match self.0.last() {
            None => 0,
            Some(&top) => (self.0.len() - 1) * 32 + (32 - top.leading_zeros() as usize),
        }
    }

    fn shl_bits(&self, shift: usize) -> Self {
        if self.is_zero() || shift == 0 {
            return self.clone();
        }
        let word_shift = shift / 32;
        let bit_shift = shift % 32;
        let mut out = vec![0u32; self.0.len() + word_shift + 1];
        if bit_shift == 0 {
            out[word_shift..word_shift + self.0.len()].copy_from_slice(&self.0);
        } else {
            let mut carry = 0u64;
            for (i, &w) in self.0.iter().enumerate() {
                let cur = ((w as u64) << bit_shift) | carry;
                out[word_shift + i] = (cur & 0xFFFF_FFFF) as u32;
                carry = cur >> 32;
            }
            out[word_shift + self.0.len()] = carry as u32;
        }
        let mut res = Self(out);
        res.trim();
        res
    }

    fn mul_u64(&self, rhs: u64) -> Self {
        if self.is_zero() || rhs == 0 {
            return Self::zero();
        }
        if rhs == 1 {
            return self.clone();
        }
        let r_lo = rhs & 0xFFFF_FFFF;
        let r_hi = rhs >> 32;
        let mut out = vec![0u32; self.0.len() + 2];
        for (i, &w) in self.0.iter().enumerate() {
            let w64 = w as u64;
            let p0 = w64 * r_lo + out[i] as u64;
            out[i] = (p0 & 0xFFFF_FFFF) as u32;
            let p1 = w64 * r_hi + (p0 >> 32) + out[i + 1] as u64;
            out[i + 1] = (p1 & 0xFFFF_FFFF) as u32;
            out[i + 2] = out[i + 2].wrapping_add((p1 >> 32) as u32);
        }
        let mut res = Self(out);
        res.trim();
        res
    }

    fn add(&self, other: &Self) -> Self {
        let n = self.0.len().max(other.0.len());
        let mut out = Vec::with_capacity(n + 1);
        let mut carry = 0u64;
        for i in 0..n {
            let a = self.0.get(i).copied().unwrap_or(0) as u64;
            let b = other.0.get(i).copied().unwrap_or(0) as u64;
            let s = a + b + carry;
            out.push((s & 0xFFFF_FFFF) as u32);
            carry = s >> 32;
        }
        if carry > 0 {
            out.push(carry as u32);
        }
        Self(out)
    }

    fn sub(&self, other: &Self) -> Self {
        debug_assert!(self >= other);
        let mut out = Vec::with_capacity(self.0.len());
        let mut borrow = 0i64;
        for i in 0..self.0.len() {
            let a = self.0[i] as i64;
            let b = other.0.get(i).copied().unwrap_or(0) as i64;
            let mut d = a - b - borrow;
            if d < 0 {
                d += 1i64 << 32;
                borrow = 1;
            } else {
                borrow = 0;
            }
            out.push(d as u32);
        }
        let mut res = Self(out);
        res.trim();
        res
    }

    /// Floor and round-to-nearest-even of `self >> shift` as u128 (when result fits in u128).
    fn round_shr_to_u128(&self, shift: usize) -> Option<u128> {
        let top_bits = self.bit_len();
        if top_bits > shift + 127 {
            return None;
        }
        let mut q = 0u128;
        for b in 0..127 {
            let bit_idx = shift + b;
            let w = bit_idx / 32;
            if w >= self.0.len() {
                break;
            }
            if ((self.0[w] >> (bit_idx % 32)) & 1) != 0 {
                q |= 1u128 << b;
            }
        }
        if shift > 0 {
            let half_idx = shift - 1;
            let half_bit = self
                .0
                .get(half_idx / 32)
                .is_some_and(|w| ((w >> (half_idx % 32)) & 1) != 0);
            if half_bit {
                let mut lower_nonzero = false;
                let full_words = half_idx / 32;
                for i in 0..full_words {
                    if self.0.get(i).copied().unwrap_or(0) != 0 {
                        lower_nonzero = true;
                        break;
                    }
                }
                if !lower_nonzero && !half_idx.is_multiple_of(32) {
                    let mask = (1u32 << (half_idx % 32)) - 1;
                    if (self.0.get(full_words).copied().unwrap_or(0) & mask) != 0 {
                        lower_nonzero = true;
                    }
                }
                if lower_nonzero || (q & 1) == 1 {
                    q = q.checked_add(1)?;
                }
            }
        }
        Some(q)
    }
}

impl Ord for BigU {
    fn cmp(&self, other: &Self) -> Ordering {
        match self.0.len().cmp(&other.0.len()) {
            Ordering::Equal => {
                for (a, b) in self.0.iter().rev().zip(other.0.iter().rev()) {
                    match a.cmp(b) {
                        Ordering::Equal => continue,
                        ord => return ord,
                    }
                }
                Ordering::Equal
            }
            ord => ord,
        }
    }
}

impl PartialOrd for BigU {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

/// Signed arbitrary-precision integer for exact scaled coordinates.
#[derive(Clone, Debug, PartialEq, Eq)]
struct BigI {
    neg: bool,
    mag: BigU,
}

impl BigI {
    fn zero() -> Self {
        Self {
            neg: false,
            mag: BigU::zero(),
        }
    }

    fn from_i64_shl(v: i64, shift: usize) -> Self {
        if v == 0 {
            return Self::zero();
        }
        let neg = v < 0;
        let abs = v.unsigned_abs() as u128;
        Self {
            neg,
            mag: BigU::from_u128(abs).shl_bits(shift),
        }
    }

    fn from_bigu(mag: BigU) -> Self {
        Self { neg: false, mag }
    }

    fn add(&self, other: &Self) -> Self {
        if self.mag.is_zero() {
            return other.clone();
        }
        if other.mag.is_zero() {
            return self.clone();
        }
        if self.neg == other.neg {
            Self {
                neg: self.neg,
                mag: self.mag.add(&other.mag),
            }
        } else if self.mag >= other.mag {
            let mag = self.mag.sub(&other.mag);
            Self {
                neg: if mag.is_zero() { false } else { self.neg },
                mag,
            }
        } else {
            Self {
                neg: other.neg,
                mag: other.mag.sub(&self.mag),
            }
        }
    }

    fn sub(&self, other: &Self) -> Self {
        let neg_other = Self {
            neg: !other.neg && !other.mag.is_zero(),
            mag: other.mag.clone(),
        };
        self.add(&neg_other)
    }
}

impl Ord for BigI {
    fn cmp(&self, other: &Self) -> Ordering {
        match (self.neg, other.neg) {
            (true, false) => Ordering::Less,
            (false, true) => Ordering::Greater,
            (false, false) => self.mag.cmp(&other.mag),
            (true, true) => other.mag.cmp(&self.mag),
        }
    }
}

impl PartialOrd for BigI {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

/// Exact IEEE-754 round-to-nearest-even conversion of `num / den` (`0 <= num <= den`, `den > 0`).
/// Matches Python's `float(Fraction(num, den))`.
fn exact_ratio_to_f64(num: &BigU, den: &BigU) -> f64 {
    if num.is_zero() {
        return 0.0;
    }
    if num == den {
        return 1.0;
    }
    let num_bits = num.bit_len() as isize;
    let den_bits = den.bit_len() as isize;
    // Estimate binary exponent e = floor(log2(num / den)) <= -1.
    let mut exp = num_bits - den_bits;
    let cmp_scaled = if exp >= 0 {
        num >= &den.shl_bits(exp as usize)
    } else {
        num.shl_bits((-exp) as usize) >= *den
    };
    if !cmp_scaled {
        exp -= 1;
    }
    // Subnormal or underflow threshold in IEEE-754 binary64: minimum normal exponent is -1022.
    if exp < -1075 {
        return 0.0;
    }
    let target_shift: isize = if exp >= -1022 {
        52 - exp
    } else {
        // Subnormal: step is 2^-1074.
        1074
    };
    let scaled_num = if target_shift >= 0 {
        num.shl_bits(target_shift as usize)
    } else {
        // Since exp <= -1, target_shift >= 53 > 0 always.
        unreachable!()
    };
    // Integer division: q = floor(scaled_num / den), rem = scaled_num % den.
    // Because q is at most 2^53, we extract q bit-by-bit in <= 54 comparisons!
    let mut rem = scaled_num;
    let mut q = 0u64;
    for bit in (0..=53).rev() {
        let shifted_den = den.shl_bits(bit);
        if rem >= shifted_den {
            rem = rem.sub(&shifted_den);
            q |= 1u64 << bit;
        }
    }
    let twice_rem = rem.shl_bits(1);
    match twice_rem.cmp(den) {
        Ordering::Greater => q += 1,
        Ordering::Equal => {
            if (q & 1) == 1 {
                q += 1;
            }
        }
        Ordering::Less => {}
    }
    if exp >= -1022 {
        let mut final_exp = exp;
        if q == (1u64 << 53) {
            q >>= 1;
            final_exp += 1;
            if final_exp == 0 {
                return 1.0;
            }
        }
        let biased = (final_exp + 1023) as u64;
        let mantissa = q & ((1u64 << 52) - 1);
        f64::from_bits((biased << 52) | mantissa)
    } else {
        if q == (1u64 << 52) {
            // Rounded up into smallest normal 2^-1022.
            f64::from_bits(1u64 << 52)
        } else {
            f64::from_bits(q)
        }
    }
}

fn exact_u128_ratio_to_f64(num: u128, den: u128) -> f64 {
    exact_ratio_to_f64(&BigU::from_u128(num), &BigU::from_u128(den))
}

enum MicroLength {
    Whole(i128),
    Dyadic { num: BigU, shift: usize },
}

/// Exact microsecond length matching `radioinspector.sweep_intercept._length(duration)`.
fn duration_microseconds(duration: f64) -> MicroLength {
    let bits = duration.to_bits();
    let biased_exp = ((bits >> 52) & 0x7FF) as i32;
    let frac = bits & ((1u64 << 52) - 1);
    let (mantissa, exp2) = if biased_exp == 0 {
        (frac, -1074i32)
    } else {
        ((1u64 << 52) | frac, biased_exp - 1023 - 52)
    };
    // Exact Fraction(duration) * 1_000_000 = (mantissa * 1_000_000) * 2^exp2.
    let raw = (mantissa as u128) * 1_000_000u128;
    if exp2 >= 0 {
        let val = raw << (exp2 as usize);
        return MicroLength::Whole(val as i128);
    }
    let tz = raw.trailing_zeros() as i32;
    let cancel = tz.min(-exp2);
    let reduced_num = raw >> (cancel as usize);
    let shift = (-exp2 - cancel) as usize;
    if shift == 0 {
        return MicroLength::Whole(reduced_num as i128);
    }
    let big_num = BigU::from_u128(reduced_num);
    // Check WHOLE_MICROSECOND_TOLERANCE = 1 / 10^12:
    // abs(num/2^shift - whole) <= whole / 10^12  <=>  10^12 * abs(num - whole * 2^shift) <= whole * 2^shift
    if let Some(whole) = big_num.round_shr_to_u128(shift)
        && whole > 0
    {
        let whole_scaled = BigU::from_u128(whole).shl_bits(shift);
        let diff = if big_num >= whole_scaled {
            big_num.sub(&whole_scaled)
        } else {
            whole_scaled.sub(&big_num)
        };
        let lhs = diff.mul_u64(1_000_000_000_000u64);
        if lhs <= whole_scaled {
            return MicroLength::Whole(whole as i128);
        }
    }
    MicroLength::Dyadic {
        num: big_num,
        shift,
    }
}

fn seconds(us: i64) -> f64 {
    (us as f64) / 1_000_000.0
}

fn spread(lengths: &[i64]) -> SpreadSeconds {
    if lengths.is_empty() {
        return SpreadSeconds {
            min: None,
            median: None,
            max: None,
        };
    }
    let mut sorted = lengths.to_vec();
    sorted.sort_unstable();
    let min = sorted[0];
    let max = sorted[sorted.len() - 1];
    let mid = sorted.len() / 2;
    let median = if sorted.len() % 2 == 1 {
        seconds(sorted[mid])
    } else {
        ((sorted[mid - 1] as f64 + sorted[mid] as f64) / 2.0) / 1_000_000.0
    };
    SpreadSeconds {
        min: Some(seconds(min)),
        median: Some(median),
        max: Some(seconds(max)),
    }
}

fn covered_whole(points: &[i64], length: i128, begin: i128, end: i128) -> u128 {
    let mut seen: i128 = 0;
    let mut start = begin;
    let mut stop = begin;
    for &p in points {
        let p128 = p as i128;
        let left = (p128 - length).max(begin);
        let right = p128.min(end);
        if left < right {
            if left > stop {
                seen += stop - start;
                start = left;
            }
            stop = right;
        }
    }
    (seen + (stop - start)) as u128
}

fn covered_dyadic(points: &[i64], length: &BigU, shift: usize, begin: i64, end: i64) -> BigU {
    let begin_s = BigI::from_i64_shl(begin, shift);
    let end_s = BigI::from_i64_shl(end, shift);
    let len_s = BigI::from_bigu(length.clone());
    let mut seen = BigU::zero();
    let mut start = begin_s.clone();
    let mut stop = begin_s.clone();
    for &p in points {
        let p_s = BigI::from_i64_shl(p, shift);
        let candidate_left = p_s.sub(&len_s);
        let left = if candidate_left > begin_s {
            candidate_left
        } else {
            begin_s.clone()
        };
        let right = if p_s < end_s { p_s } else { end_s.clone() };
        if left < right {
            if left > stop {
                seen = seen.add(&stop.sub(&start).mag);
                start = left;
            }
            stop = right;
        }
    }
    seen.add(&stop.sub(&start).mag)
}

/// Compute timing-only intercept bounds from relative sweep `(starts_us, ends_us)` arrays.
pub fn summarize_intercept_micros(
    starts: &[i64],
    ends: &[i64],
    durations_seconds: &[f64],
) -> Result<InterceptBoundsSummary, &'static str> {
    if starts.len() != ends.len() {
        return Err(
            "Свипы окна должны быть упорядочены по времени начала с корректными интервалами",
        );
    }
    let revisits: Vec<i64> = starts.windows(2).map(|w| w[1] - w[0]).collect();
    let lengths: Vec<i64> = starts
        .iter()
        .zip(ends.iter())
        .map(|(&s, &e)| e - s)
        .collect();
    if revisits.iter().any(|&r| r < 0) || lengths.iter().any(|&l| l < 0) {
        return Err(
            "Свипы окна должны быть упорядочены по времени начала с корректными интервалами",
        );
    }

    let mut reach = Vec::with_capacity(starts.len());
    let mut max_end = i64::MIN;
    for (&s, &e) in starts.iter().zip(ends.iter()) {
        if e > max_end {
            max_end = e;
        }
        reach.push(max_end - s);
    }

    let heard: Vec<i64> = revisits
        .iter()
        .zip(reach.iter())
        .map(|(&r, &sp)| r.min(sp))
        .collect();
    let blind: Vec<i64> = revisits
        .iter()
        .zip(heard.iter())
        .map(|(&r, &h)| r - h)
        .collect();

    let mut slack = Vec::with_capacity(revisits.len());
    if starts.len() > 1 {
        let mut latest_ends = vec![0i64; starts.len() - 1];
        let mut min_end = i64::MAX;
        for (idx, &e) in ends[1..].iter().enumerate().rev() {
            if e < min_end {
                min_end = e;
            }
            latest_ends[idx] = min_end;
        }
        for (&le, &st) in latest_ends.iter().zip(starts[1..].iter()) {
            slack.push(le - st);
        }
    }

    let cycle_time: i128 = revisits.iter().map(|&r| r as i128).sum();
    let heard_sum: i128 = heard.iter().map(|&h| h as i128).sum();
    let resolved = cycle_time > 0;
    let delay = lengths.iter().copied().min().unwrap_or(0);
    let window = if let (Some(&first), Some(&last)) = (starts.first(), starts.last()) {
        (first - delay, last - delay)
    } else {
        (0, 0)
    };

    let mut sorted_durations = durations_seconds.to_vec();
    sorted_durations.sort_by(|a, b| a.total_cmp(b));

    let mut intercept = Vec::with_capacity(sorted_durations.len());
    for &duration in &sorted_durations {
        if !resolved {
            intercept.push(InterceptEstimate {
                seconds: duration,
                lower: None,
                sequential: None,
                upper: None,
            });
            continue;
        }
        let ct_u128 = cycle_time as u128;
        match duration_microseconds(duration) {
            MicroLength::Whole(len) => {
                let lower_seen: u128 = revisits
                    .iter()
                    .zip(slack.iter())
                    .map(|(&r, &m)| (r as i128).min(0i128.max(len - m as i128)) as u128)
                    .sum();
                let seq_seen = covered_whole(starts, len, window.0 as i128, window.1 as i128);
                let upper_seen: u128 = revisits
                    .iter()
                    .zip(heard.iter())
                    .map(|(&r, &p)| (r as i128).min(len + p as i128) as u128)
                    .sum();
                intercept.push(InterceptEstimate {
                    seconds: duration,
                    lower: Some(exact_u128_ratio_to_f64(lower_seen, ct_u128)),
                    sequential: Some(exact_u128_ratio_to_f64(seq_seen, ct_u128)),
                    upper: Some(exact_u128_ratio_to_f64(upper_seen, ct_u128)),
                });
            }
            MicroLength::Dyadic { num, shift } => {
                let den = BigU::from_u128(ct_u128).shl_bits(shift);
                let mut lower_seen = BigU::zero();
                // The window invariant keeps slack non-negative (every later sweep ends no earlier
                // than the current cycle started), so clamping the margin before the subtraction
                // agrees with the Python oracle, which clamps after it.
                for (&r, &m) in revisits.iter().zip(slack.iter()) {
                    let r_s = BigU::from_u128(r as u128).shl_bits(shift);
                    let m_s = BigU::from_u128(m.max(0) as u128).shl_bits(shift);
                    if num > m_s {
                        let diff = num.sub(&m_s);
                        lower_seen = lower_seen.add(if r_s < diff { &r_s } else { &diff });
                    }
                }
                let seq_seen = covered_dyadic(starts, &num, shift, window.0, window.1);
                let mut upper_seen = BigU::zero();
                for (&r, &p) in revisits.iter().zip(heard.iter()) {
                    let r_s = BigU::from_u128(r as u128).shl_bits(shift);
                    let p_s = BigU::from_u128(p as u128).shl_bits(shift);
                    let sum_lp = num.add(&p_s);
                    upper_seen = upper_seen.add(if r_s < sum_lp { &r_s } else { &sum_lp });
                }
                intercept.push(InterceptEstimate {
                    seconds: duration,
                    lower: Some(exact_ratio_to_f64(&lower_seen, &den)),
                    sequential: Some(exact_ratio_to_f64(&seq_seen, &den)),
                    upper: Some(exact_ratio_to_f64(&upper_seen, &den)),
                });
            }
        }
    }

    let guaranteed_seconds = if resolved {
        let lower_max = revisits
            .iter()
            .zip(slack.iter())
            .filter(|&(&r, _)| r > 0)
            .map(|(&r, &m)| r + m)
            .max()
            .unwrap_or(0);
        let seq_max = revisits.iter().copied().fold(delay, i64::max);
        let upper_max = blind.iter().copied().max().unwrap_or(0);
        GuaranteedSeconds {
            lower: Some(seconds(lower_max)),
            sequential: Some(seconds(seq_max)),
            upper: Some(seconds(upper_max)),
        }
    } else {
        GuaranteedSeconds {
            lower: None,
            sequential: None,
            upper: None,
        }
    };

    Ok(InterceptBoundsSummary {
        method: "periodic_scan_bounds",
        durations_seconds: sorted_durations,
        cycle_count: revisits.len(),
        cycle_time_seconds: if revisits.is_empty() {
            ZeroOrSeconds::Zero(0)
        } else {
            ZeroOrSeconds::seconds((cycle_time as f64) / 1_000_000.0)
        },
        covered_time_seconds: if revisits.is_empty() {
            ZeroOrSeconds::Zero(0)
        } else {
            ZeroOrSeconds::seconds((heard_sum as f64) / 1_000_000.0)
        },
        covered_fraction: if resolved {
            Some(exact_u128_ratio_to_f64(
                heard_sum as u128,
                cycle_time as u128,
            ))
        } else {
            None
        },
        revisit_seconds: spread(&revisits),
        covered_cycle_seconds: spread(&heard),
        blind_seconds: spread(&blind),
        guaranteed_seconds,
        intercept,
        detection_probability: None,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn regular_and_paused_cycles_match_python_oracle_bit_for_bit() {
        // Matches tests/test_period_conclusion.py twelve-sweep hand-counted fixture:
        // 10 cycles of 1s (0.5s sweep) and 1 pause cycle of 21s (total cycle_time = 31s).
        let mut starts = Vec::new();
        let mut ends = Vec::new();
        for n in 0..12i64 {
            let offset = if n >= 7 { 20 } else { 0 };
            let st = (n + offset) * 1_000_000;
            starts.push(st);
            ends.push(st + 500_000);
        }
        let summary = summarize_intercept_micros(&starts, &ends, &[1.0, 1.0 / 3.0, 21.5]).unwrap();
        assert_eq!(summary.method, "periodic_scan_bounds");
        assert_eq!(summary.cycle_count, 11);
        assert_eq!(summary.cycle_time_seconds, 31.0);
        assert_eq!(summary.covered_time_seconds, 5.5);
        assert_eq!(
            summary.covered_fraction.unwrap().to_bits(),
            (5.5f64 / 31.0f64).to_bits()
        );
        assert_eq!(
            summary.guaranteed_seconds,
            GuaranteedSeconds {
                lower: Some(21.5),
                sequential: Some(21.0),
                upper: Some(20.5),
            }
        );
        assert_eq!(summary.detection_probability, None);
        // Duration 1.0s is index 1 (after 1/3 s)
        let d1 = &summary.intercept[1];
        assert_eq!(d1.seconds, 1.0);
        assert_eq!(d1.lower.unwrap().to_bits(), (5.5f64 / 31.0f64).to_bits());
        assert_eq!(
            d1.sequential.unwrap().to_bits(),
            (11.0f64 / 31.0f64).to_bits()
        );
        assert_eq!(d1.upper.unwrap().to_bits(), (11.5f64 / 31.0f64).to_bits());
        // Guaranteed lower duration 21.5s reaches exact 1.0 across all three models
        let d_guar = &summary.intercept[2];
        assert_eq!(d_guar.lower, Some(1.0));
        assert_eq!(d_guar.sequential, Some(1.0));
        assert_eq!(d_guar.upper, Some(1.0));
    }

    #[test]
    fn single_sweep_zero_cycle_and_validation_are_fail_closed() {
        let single = summarize_intercept_micros(&[0], &[500_000], &[0.5]).unwrap();
        assert_eq!(single.cycle_count, 0);
        assert_eq!(single.cycle_time_seconds, 0.0);
        assert_eq!(single.covered_fraction, None);
        assert_eq!(single.intercept[0].lower, None);
        assert_eq!(single.guaranteed_seconds.lower, None);

        let zero_cycle = summarize_intercept_micros(&[0, 0], &[100_000, 100_000], &[0.1]).unwrap();
        assert_eq!(zero_cycle.cycle_count, 1);
        assert_eq!(zero_cycle.covered_fraction, None);
        assert_eq!(zero_cycle.intercept[0].upper, None);

        assert!(summarize_intercept_micros(&[10, 5], &[20, 25], &[1.0]).is_err());
        assert!(summarize_intercept_micros(&[0], &[-1], &[1.0]).is_err());
        assert!(validate_durations_seconds(&[]).is_err());
        assert!(validate_durations_seconds(&[1.0, 1.0]).is_err());
        assert!(validate_durations_seconds(&[0.0]).is_err());
        assert!(validate_durations_seconds(&[86_400.1]).is_err());
        assert!(validate_durations_seconds(&[f64::NAN]).is_err());
    }

    #[test]
    fn overlapping_sweeps_and_non_whole_dyadic_durations_preserve_monotonic_bounds() {
        // Sweep 0 covers [0, 3s], Sweep 1 covers [1s, 1.5s], Sweep 2 covers [4s, 4.5s].
        let starts = [0, 1_000_000, 4_000_000];
        let ends = [3_000_000, 1_500_000, 4_500_000];
        let durations = [1e-9, 0.1, 1.0 / 7.0, 0.5, 2.5];
        let summary = summarize_intercept_micros(&starts, &ends, &durations).unwrap();
        // Cycle 0 [0..1s] fully covered (1s); Cycle 1 [1s..4s] covered up to 3s by sweep 0 (2s covered, 1s blind).
        assert_eq!(summary.covered_time_seconds, 3.0);
        assert_eq!(summary.blind_seconds.max, Some(1.0));
        for row in &summary.intercept {
            let (lo, seq, up) = (
                row.lower.unwrap(),
                row.sequential.unwrap(),
                row.upper.unwrap(),
            );
            assert!(0.0 <= lo && lo <= seq && seq <= up && up <= 1.0);
        }
    }
}
