use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

/// The registration for new clean runs with writer progress and GET receipts.
/// Archived per-call fixtures are handled by their existing validator.
#[derive(Debug, Deserialize, Eq, PartialEq, Serialize)]
pub(super) enum HistoryProfile {
    #[serde(rename = "plan027-6-v1")]
    V1,
}

impl HistoryProfile {
    pub(super) fn register(self, mut registration: Value) -> Value {
        registration["history_profile"] = json!(self);
        registration
    }
}

#[test]
fn plan027_history_profile_requires_an_explicit_supported_registration() {
    #[derive(Debug, Deserialize)]
    struct Registration {
        history_profile: HistoryProfile,
        forward_profile: String,
    }

    let registration = HistoryProfile::V1.register(json!({"forward_profile":"plan027-b33c"}));
    let decoded: Registration = serde_json::from_value(registration.clone()).unwrap();
    assert_eq!(decoded.history_profile, HistoryProfile::V1);
    assert_eq!(decoded.forward_profile, "plan027-b33c");
    for field in ["history_profile", "forward_profile"] {
        let mut missing = registration.clone();
        assert!(missing.as_object_mut().unwrap().remove(field).is_some());
        assert!(
            serde_json::from_value::<Registration>(missing).is_err(),
            "{field}"
        );
    }
    let mut unknown = registration;
    unknown["history_profile"] = json!("future");
    assert!(serde_json::from_value::<Registration>(unknown).is_err());
}
