//! Reconcile Linux SDK QUICKACK counters around a drained owner GET phase.
use std::path::Path;

use hydracache_client_hc2::{
    GrpcMtlsAdapter, GrpcQuickAckMetricsSnapshot as Metrics, GrpcQuickAckPolicy as Policy,
    GrpcQuickAckTriggerSnapshot as Trigger,
};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use super::{fixed_owners, schedule};

pub(super) const VARIANT_ENV: &str = "HYDRACACHE_OD7_QUICKACK_VARIANT";

#[derive(Clone, Copy, Debug, Default, Deserialize, Eq, PartialEq, Serialize)]
pub(super) enum Variant {
    A,
    B,
    C,
    D,
    #[default]
    E,
}

impl Variant {
    pub(super) fn from_env() -> Result<Self, String> {
        match std::env::var(VARIANT_ENV) {
            Ok(raw) => Self::parse(&raw),
            Err(std::env::VarError::NotPresent) => Ok(Self::default()),
            Err(_) => Err(format!("{VARIANT_ENV} requires A, B, C, D or E")),
        }
    }

    fn parse(raw: &str) -> Result<Self, String> {
        match raw {
            "A" => Ok(Self::A),
            "B" => Ok(Self::B),
            "C" => Ok(Self::C),
            "D" => Ok(Self::D),
            "E" => Ok(Self::E),
            _ => Err(format!("{VARIANT_ENV} requires A, B, C, D or E")),
        }
    }

    pub(super) fn policy(self) -> Policy {
        match self {
            Self::A => Policy::Standard,
            Self::B => Policy::Disabled,
            Self::C => Policy::Value,
            Self::D => Policy::WindowUpdate,
            Self::E => Policy::ValueAndWindowUpdate,
        }
    }

    pub(super) fn from_policy(policy: Policy) -> Self {
        match policy {
            Policy::Standard => Self::A,
            Policy::Disabled => Self::B,
            Policy::Value => Self::C,
            Policy::WindowUpdate => Self::D,
            Policy::ValueAndWindowUpdate => Self::E,
        }
    }

    fn value_counts(self, n: u64) -> (u64, u64) {
        match self {
            Self::A => (0, 0),
            Self::B | Self::D => (0, n),
            Self::C | Self::E => (n, 0),
        }
    }

    fn window_calls(self) -> Option<u64> {
        match self {
            Self::A | Self::B | Self::C => Some(0),
            Self::D | Self::E => None,
        }
    }
}

#[derive(Clone, Debug)]
pub(super) struct Stamp {
    pub(super) quickack_variant: Variant,
    pub(super) reference_sha256: String,
    pub(super) map_sha256: String,
}

impl Stamp {
    pub(super) fn attach(&self, mut row: Value) -> Value {
        row["schema_version"] = json!(2);
        row["quickack_variant"] = json!(self.quickack_variant);
        row["reference_sha256"] = json!(self.reference_sha256);
        row["map_sha256"] = json!(self.map_sha256);
        row
    }
}

pub(super) struct Window<'a> {
    adapters: &'a [GrpcMtlsAdapter],
    before: Vec<Metrics>,
    stamp: Stamp,
}

fn trigger(t: Trigger) -> Value {
    json!({"attempts": t.attempts, "successes": t.successes, "failures": t.failures,
           "unbound": t.unbound, "skipped": t.skipped})
}

fn snapshot(row: Metrics) -> Value {
    json!({"value": trigger(row.value), "window_update": trigger(row.window_update)})
}

fn reconciled(before: Trigger, after: Trigger, calls: Option<u64>, skips: Option<u64>) -> bool {
    let Some(delta) = after.attempts.checked_sub(before.attempts) else {
        return false;
    };
    before.attempts == before.successes
        && after.attempts == after.successes
        && after.successes.checked_sub(before.successes) == Some(delta)
        && before.failures == 0
        && after.failures == 0
        && before.unbound == 0
        && after.unbound == 0
        && after
            .skipped
            .checked_sub(before.skipped)
            .is_some_and(|skipped| skips.is_none_or(|n| skipped == n))
        && calls.is_none_or(|n| delta == n)
}

fn valid_counts(variant: Variant, before: Metrics, after: Metrics, n: u64) -> bool {
    if variant == Variant::A {
        return before == Metrics::default() && after == Metrics::default();
    }
    let (value_calls, value_skips) = variant.value_counts(n);
    let window_calls = variant.window_calls();
    let value_inactive = matches!(variant, Variant::B | Variant::D);
    reconciled(
        before.value,
        after.value,
        Some(value_calls),
        Some(value_skips),
    ) && reconciled(
        before.window_update,
        after.window_update,
        window_calls,
        None,
    ) && (window_calls != Some(0) || before.window_update.attempts == 0)
        && (!value_inactive || before.value.attempts == 0)
}

impl<'a> Window<'a> {
    pub(super) fn start(adapters: &'a [GrpcMtlsAdapter], stamp: Stamp) -> Self {
        Self {
            adapters,
            before: adapters
                .iter()
                .map(GrpcMtlsAdapter::quickack_metrics)
                .collect(),
            stamp,
        }
    }

    pub(super) fn finish(
        self,
        path: &Path,
        window: &str,
        plan: &schedule::CellPlan<'_>,
        count: usize,
    ) -> Result<(), String> {
        let after = self.adapters.iter().map(GrpcMtlsAdapter::quickack_metrics);
        let mut expected = [0u64; 3];
        let mut passed = count > 0 && count <= plan.slots.len() && self.adapters.len() == 3;
        for row in plan.slots.iter().take(count) {
            if let Some(n) = expected.get_mut(row.endpoint) {
                *n += 1;
                passed &= row.endpoint == row.owner && row.operation == schedule::Operation::Get;
            } else {
                passed = false;
            }
        }
        let variant = self.stamp.quickack_variant;
        let slots: Vec<_> = self
            .before
            .into_iter()
            .zip(after)
            .zip(self.adapters)
            .enumerate()
            .map(|(slot, ((before, after), adapter))| {
                let actual = Variant::from_policy(adapter.quickack_policy());
                let n = expected.get(slot).copied();
                let ok =
                    actual == variant && n.is_some_and(|n| valid_counts(variant, before, after, n));
                passed &= ok;
                json!({"slot": slot, "variant": actual, "expected_values": n,
                    "before": snapshot(before), "after": snapshot(after), "passed": ok})
            })
            .collect();
        fixed_owners::save(
            path,
            &self
                .stamp
                .attach(json!({"window": window, "planned": count, "passed": passed, "slots": slots})),
        )?;
        passed
            .then_some(())
            .ok_or_else(|| "QUICKACK did not reconcile with fixed owner GETs and variant".into())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn settled(calls: u64, skipped: u64) -> Trigger {
        Trigger {
            attempts: calls,
            successes: calls,
            skipped,
            ..Trigger::default()
        }
    }

    #[test]
    fn exact_owner_deltas_reject_wrong_counts_resets_missing_bindings_and_errors() {
        let a = settled(4, 0);
        let b = settled(11, 0);
        assert!(reconciled(a, b, Some(7), Some(0)));
        assert!(!reconciled(a, b, Some(6), Some(0)));
        assert!(!reconciled(b, a, None, None));
        let in_flight = Trigger { successes: 3, ..a };
        let still_in_flight = Trigger { successes: 10, ..b };
        assert!(!reconciled(in_flight, still_in_flight, None, None));
        assert!(!reconciled(in_flight, still_in_flight, Some(7), None));
        for bad in [
            Trigger { successes: 10, ..b },
            Trigger { failures: 1, ..b },
            Trigger { unbound: 1, ..b },
        ] {
            assert!(!reconciled(a, bad, Some(7), None));
            assert!(!reconciled(a, bad, None, None));
        }
        let exposed = Trigger { skipped: 2, ..b };
        assert!(reconciled(a, a, None, None));
        assert!(reconciled(a, exposed, None, None));
        assert!(!reconciled(a, exposed, Some(7), Some(0)));
        assert!(!reconciled(exposed, b, None, None));
    }

    #[test]
    fn variant_gates_check_skipped_values_and_separate_window_updates() {
        let baseline = Metrics::default();
        for variant in [Variant::A, Variant::B, Variant::C, Variant::D, Variant::E] {
            let (attempts, skipped) = variant.value_counts(7);
            let v = Metrics {
                value: settled(attempts, skipped),
                ..baseline
            };
            assert!(valid_counts(variant, baseline, v, 7));
            assert!(!valid_counts(
                variant,
                baseline,
                Metrics {
                    value: settled(attempts, skipped + 1),
                    ..v
                },
                7
            ));
            assert_eq!(
                valid_counts(
                    variant,
                    baseline,
                    Metrics {
                        window_update: settled(2, 1),
                        ..v
                    },
                    7
                ),
                matches!(variant, Variant::D | Variant::E)
            );
            assert!(!valid_counts(
                variant,
                baseline,
                Metrics {
                    window_update: Trigger {
                        failures: 1,
                        ..Trigger::default()
                    },
                    ..v
                },
                7
            ));
            assert_eq!(Variant::from_policy(variant.policy()), variant);
        }
        for variant in [Variant::A, Variant::B, Variant::D] {
            let b = Metrics {
                value: settled(1, 0),
                ..baseline
            };
            let a = Metrics {
                value: settled(1, 7),
                ..baseline
            };
            assert!(!valid_counts(variant, b, a, 7));
        }
        assert!(Variant::parse("A").is_ok());
        assert!(Variant::parse("a").is_err());
        assert!(Variant::parse("").is_err());
    }
}
