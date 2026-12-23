use super::*;

// The active readback and ports are from the AX42 no-load preflight 06c.
// Preflight SHA-256 703f5e0c9dedab59276ff5e74f8b62cfb96932d02d9351e059384f319d94cb1d
// The repeat preflight supplied the raw psched profile.
// Repeat SHA-256 a4deeae3901b025ca39c43e6bd6c7b75ebb0e3d4cbcc6e93c8c86575c0bd5e46
const PORTS: [u16; 3] = [48101, 48102, 48103];
const AX42_NO_LOAD: &str = r#"{
  "filter_text": "filter protocol ip pref 1 u32 chain 0 \nfilter protocol ip pref 1 u32 chain 0 fh 800: ht divisor 1 \nfilter protocol ip pref 1 u32 chain 0 fh 800::800 order 2048 key ht 800 bkt 0 *flowid 1:4 not_in_hw \n  match 0000bbe5/0000ffff at 20\nfilter protocol ip pref 1 u32 chain 0 fh 800::801 order 2049 key ht 800 bkt 0 *flowid 1:4 not_in_hw \n  match bbe50000/ffff0000 at 20\nfilter protocol ip pref 1 u32 chain 0 fh 800::802 order 2050 key ht 800 bkt 0 *flowid 1:4 not_in_hw \n  match 0000bbe6/0000ffff at 20\nfilter protocol ip pref 1 u32 chain 0 fh 800::803 order 2051 key ht 800 bkt 0 *flowid 1:4 not_in_hw \n  match bbe60000/ffff0000 at 20\nfilter protocol ip pref 1 u32 chain 0 fh 800::804 order 2052 key ht 800 bkt 0 *flowid 1:4 not_in_hw \n  match 0000bbe7/0000ffff at 20\nfilter protocol ip pref 1 u32 chain 0 fh 800::805 order 2053 key ht 800 bkt 0 *flowid 1:4 not_in_hw \n  match bbe70000/ffff0000 at 20\n",
  "filters": [
    {
      "chain": 0,
      "kind": "u32",
      "pref": 1,
      "protocol": "ip"
    },
    {
      "chain": 0,
      "kind": "u32",
      "options": {
        "fh": "800:",
        "ht_divisor": 1
      },
      "pref": 1,
      "protocol": "ip"
    },
    {
      "chain": 0,
      "kind": "u32",
      "options": {
        "bkt": "0",
        "fh": "800::800",
        "flowid": "1:4",
        "key_ht": "800",
        "match": {
          "mask": "ffff",
          "off": 20,
          "offmask": "",
          "value": "bbe5"
        },
        "not_in_hw": true,
        "order": 2048
      },
      "pref": 1,
      "protocol": "ip"
    },
    {
      "chain": 0,
      "kind": "u32",
      "options": {
        "bkt": "0",
        "fh": "800::801",
        "flowid": "1:4",
        "key_ht": "800",
        "match": {
          "mask": "ffff0000",
          "off": 20,
          "offmask": "",
          "value": "bbe50000"
        },
        "not_in_hw": true,
        "order": 2049
      },
      "pref": 1,
      "protocol": "ip"
    },
    {
      "chain": 0,
      "kind": "u32",
      "options": {
        "bkt": "0",
        "fh": "800::802",
        "flowid": "1:4",
        "key_ht": "800",
        "match": {
          "mask": "ffff",
          "off": 20,
          "offmask": "",
          "value": "bbe6"
        },
        "not_in_hw": true,
        "order": 2050
      },
      "pref": 1,
      "protocol": "ip"
    },
    {
      "chain": 0,
      "kind": "u32",
      "options": {
        "bkt": "0",
        "fh": "800::803",
        "flowid": "1:4",
        "key_ht": "800",
        "match": {
          "mask": "ffff0000",
          "off": 20,
          "offmask": "",
          "value": "bbe60000"
        },
        "not_in_hw": true,
        "order": 2051
      },
      "pref": 1,
      "protocol": "ip"
    },
    {
      "chain": 0,
      "kind": "u32",
      "options": {
        "bkt": "0",
        "fh": "800::804",
        "flowid": "1:4",
        "key_ht": "800",
        "match": {
          "mask": "ffff",
          "off": 20,
          "offmask": "",
          "value": "bbe7"
        },
        "not_in_hw": true,
        "order": 2052
      },
      "pref": 1,
      "protocol": "ip"
    },
    {
      "chain": 0,
      "kind": "u32",
      "options": {
        "bkt": "0",
        "fh": "800::805",
        "flowid": "1:4",
        "key_ht": "800",
        "match": {
          "mask": "ffff0000",
          "off": 20,
          "offmask": "",
          "value": "bbe70000"
        },
        "not_in_hw": true,
        "order": 2053
      },
      "pref": 1,
      "protocol": "ip"
    }
  ],
  "netem_packets": 0,
  "qdisc": [
    {
      "backlog": 0,
      "bytes": 0,
      "drops": 0,
      "handle": "1:",
      "kind": "prio",
      "options": {
        "bands": 4,
        "multiqueue": false,
        "priomap": [
          1,
          2,
          2,
          2,
          1,
          2,
          0,
          0,
          1,
          1,
          1,
          1,
          1,
          1,
          1,
          1
        ]
      },
      "overlimits": 0,
      "packets": 0,
      "qlen": 0,
      "refcnt": 2,
      "requeues": 0,
      "root": true
    },
    {
      "backlog": 0,
      "bytes": 0,
      "drops": 0,
      "handle": "40:",
      "kind": "netem",
      "options": {
        "delay": {
          "correlation": 0,
          "delay": 9.9968e-05,
          "jitter": 0
        },
        "ecn": false,
        "gap": 0,
        "limit": 1000
      },
      "overlimits": 0,
      "packets": 0,
      "parent": "1:4",
      "qlen": 0,
      "requeues": 0
    }
  ],
  "qdisc_text": "qdisc prio 1: root refcnt 2 bands 4 priomap 1 2 2 2 1 2 0 0 1 1 1 1 1 1 1 1\n Sent 0 bytes 0 pkt (dropped 0, overlimits 0 requeues 0) \n backlog 0b 0p requeues 0\nqdisc netem 40: parent 1:4 limit 1000 delay 99us\n Sent 0 bytes 0 pkt (dropped 0, overlimits 0 requeues 0) \n backlog 0b 0p requeues 0\n",
  "qdisc_json_text": "[{\"backlog\":0,\"bytes\":0,\"drops\":0,\"handle\":\"1:\",\"kind\":\"prio\",\"options\":{\"bands\":4,\"multiqueue\":false,\"priomap\":[1,2,2,2,1,2,0,0,1,1,1,1,1,1,1,1]},\"overlimits\":0,\"packets\":0,\"qlen\":0,\"refcnt\":2,\"requeues\":0,\"root\":true},{\"backlog\":0,\"bytes\":0,\"drops\":0,\"handle\":\"40:\",\"kind\":\"netem\",\"options\":{\"delay\":{\"correlation\":0,\"delay\":9.9968e-05,\"jitter\":0},\"ecn\":false,\"gap\":0,\"limit\":1000},\"overlimits\":0,\"packets\":0,\"parent\":\"1:4\",\"qlen\":0,\"requeues\":0}]",
  "psched": "000003e8 00000040 000f4240 3b9aca00\n"
}"#;

fn sample() -> Value {
    serde_json::from_str(AX42_NO_LOAD).unwrap()
}

fn change_qdisc(snapshot: &mut Value, from: &str, to: &str) {
    let source = snapshot["qdisc_json_text"].as_str().unwrap();
    assert!(source.contains(from));
    let raw = source.replace(from, to);
    snapshot["qdisc"] = serde_json::from_str(&raw).unwrap();
    snapshot["qdisc_json_text"] = json!(raw);
}

#[test]
fn ax42_06c_accepts_only_the_profile_derived_delay() {
    let current = sample();
    let expected = ExpectedNetem::new(&current, &PORTS).unwrap();
    assert_eq!(
        (NETEM_DELAY_US, expected.tick_ns, expected.delay_ns),
        (100, 64, 99_968)
    );
    assert_eq!(expected.verified_packets(&current).unwrap(), 0);

    let mut decimal = current.clone();
    change_qdisc(&mut decimal, "9.9968e-05", "0.000099968");
    assert_eq!(expected.verified_packets(&decimal).unwrap(), 0);

    for invalid in [
        "000003e8 00000041 000f4240 3b9aca00",
        "000003e8 00000040 000f4241 3b9aca00",
        "000003e8 00000040 000f4240",
        "not a psched profile",
    ] {
        let mut changed = current.clone();
        changed["psched"] = json!(invalid);
        assert!(ExpectedNetem::new(&changed, &PORTS).is_err());
        assert!(expected.verified_packets(&changed).is_err());
    }
}

#[test]
fn ax42_rejects_nearby_or_inexact_delays_and_nonzero_variation() {
    let current = sample();
    let expected = ExpectedNetem::new(&current, &PORTS).unwrap();
    for invalid in [
        "0.000099",
        "0.000099967",
        "0.000099969",
        "0.0001",
        "9.99680000000000001e-05",
        "\"0.000099968\"",
    ] {
        let mut changed = current.clone();
        change_qdisc(&mut changed, "9.9968e-05", invalid);
        assert!(expected.verified_packets(&changed).is_err(), "{invalid}");
    }
    for field in ["jitter", "correlation"] {
        let mut changed = current.clone();
        change_qdisc(
            &mut changed,
            &format!("\"{field}\":0"),
            &format!("\"{field}\":0.001"),
        );
        assert!(expected.verified_packets(&changed).is_err(), "{field}");
    }
    let mut changed = current.clone();
    changed["qdisc_text"] = json!(current["qdisc_text"]
        .as_str()
        .unwrap()
        .replace("99us", "100us"));
    assert!(expected.verified_packets(&changed).is_err());
}

#[test]
fn ax42_rejects_wrong_netem_layout_and_filter_destination() {
    let current = sample();
    let expected = ExpectedNetem::new(&current, &PORTS).unwrap();
    for (from, to) in [
        ("\"parent\":\"1:4\"", "\"parent\":\"1:3\""),
        ("\"handle\":\"40:\"", "\"handle\":\"41:\""),
    ] {
        let mut changed = current.clone();
        change_qdisc(&mut changed, from, to);
        assert!(expected.verified_packets(&changed).is_err());
    }
    let mut wrong_port = current.clone();
    wrong_port["filter_text"] = json!(current["filter_text"]
        .as_str()
        .unwrap()
        .replace("bbe50000", "bbe90000"));
    assert!(expected.verified_packets(&wrong_port).is_err());
    let mut wrong_flow = current.clone();
    wrong_flow["filters"][2]["options"]["flowid"] = json!("1:3");
    assert!(expected.verified_packets(&wrong_flow).is_err());
    let mut missing = current.clone();
    missing["filters"].as_array_mut().unwrap().pop();
    assert!(expected.verified_packets(&missing).is_err());
}

#[test]
fn ax42_requires_valid_final_readback_and_packet_growth() {
    let initial = sample();
    let expected = ExpectedNetem::new(&initial, &PORTS).unwrap();
    let mut terminal = initial.clone();
    let text = initial["qdisc_text"].as_str().unwrap();
    let (root, shaped) = text.split_once("qdisc netem 40: ").unwrap();
    terminal["qdisc_text"] = json!(format!(
        "{root}qdisc netem 40: {}",
        shaped.replace("Sent 0 bytes 0 pkt", "Sent 128 bytes 1 pkt")
    ));
    terminal["netem_packets"] = json!(1);
    assert_eq!(expected.verified_packets(&terminal).unwrap(), 1);
    assert!(expected.verify_growth(0, &terminal).is_ok());
    assert!(expected.verify_growth(1, &terminal).is_err());
    assert!(expected.verify_growth(0, &initial).is_err());

    change_qdisc(&mut terminal, "9.9968e-05", "0.000099967");
    assert!(expected.verify_growth(0, &terminal).is_err());
}
