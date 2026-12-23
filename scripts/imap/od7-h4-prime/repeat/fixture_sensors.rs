use super::{json, Deserialize, Value};
use hydracache_client_hc2::od7_pair::Capture;
use std::collections::BTreeSet;

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq)]
#[serde(rename_all = "snake_case")]
pub(super) enum Sensors {
    Off,
    Sdk,
    Server,
    Both,
}

impl Sensors {
    pub(super) const fn name(self) -> &'static str {
        match self {
            Self::Off => "off",
            Self::Sdk => "sdk",
            Self::Server => "server",
            Self::Both => "both",
        }
    }

    pub(super) const fn for_window(self, marked: bool) -> Self {
        if marked { self } else { Self::Off }
    }

    pub(super) const fn sdk(self) -> bool {
        matches!(self, Self::Sdk | Self::Both)
    }

    pub(super) const fn server(self) -> bool {
        matches!(self, Self::Server | Self::Both)
    }
}

/// Prove the ID-to-invocation association needed by server-only observations.
/// This uses one identity receipt per invocation, with no SDK stage timestamps.
pub(super) fn identities(capture: &Capture, endpoints: impl Iterator<Item = Option<usize>>) -> Option<Value> {
    let endpoints = endpoints.collect::<Vec<_>>();
    if capture.repeated_stages != 0 || capture.rows.len() != endpoints.len() || endpoints.is_empty() {
        return None;
    }
    let mut keys = BTreeSet::new();
    let mut rows = Vec::with_capacity(endpoints.len());
    for (id, (row, endpoint)) in capture.rows.iter().zip(endpoints).enumerate() {
        let endpoint = endpoint.filter(|slot| *slot < 3)?;
        if row.generation != 75001 + endpoint as u64
            || row.correlation == 0
            || row.invoke_submit_ns.is_some()
            || row.grpc_send_poll_ns.is_some()
            || row.grpc_decoded_response_ns.is_some()
            || row.invoke_done_ns.is_some()
            || !keys.insert((row.generation, row.correlation))
        {
            return None;
        }
        rows.push(json!({"id":id,"generation":row.generation,"correlation":row.correlation}));
    }
    Some(json!({"rows":rows,"repeated_stages":capture.repeated_stages}))
}

#[cfg(test)]
mod tests {
    use super::*;
    use hydracache_client_hc2::od7_pair::RequestStages;

    #[test]
    fn repeat_sensors_leave_warmup_and_unmarked_windows_off() {
        for (sensor, sdk, server) in [
            (Sensors::Off, false, false),
            (Sensors::Sdk, true, false),
            (Sensors::Server, false, true),
            (Sensors::Both, true, true),
        ] {
            assert_eq!(sensor.for_window(false), Sensors::Off);
            assert_eq!(sensor.for_window(true).sdk(), sdk);
            assert_eq!(sensor.for_window(true).server(), server);
        }
    }

    #[test]
    fn repeat_join_rejects_lost_identity_mixed_generation_duplicate_and_sdk_stamp() {
        let valid = RequestStages { generation: 75002, correlation: 7, ..RequestStages::default() };
        let collect = |rows, repeated_stages| identities(
            &Capture { rows, repeated_stages }, [Some(1), Some(1)].into_iter());
        let other = RequestStages { correlation: 8, ..valid };
        let observed = collect(vec![valid, other], 0).unwrap();
        assert_eq!(observed["rows"][1], json!({"id":1,"generation":75002,"correlation":8}));
        assert!(collect(vec![valid], 0).is_none());
        assert!(collect(vec![valid, other], 1).is_none());
        assert!(collect(vec![valid, valid], 0).is_none());
        assert!(collect(vec![valid, RequestStages::default()], 0).is_none());
        assert!(collect(vec![valid, RequestStages { generation: 75003, ..other }], 0).is_none());
        assert!(collect(vec![valid, RequestStages { grpc_send_poll_ns: Some(5), ..other }], 0).is_none());
    }
}
