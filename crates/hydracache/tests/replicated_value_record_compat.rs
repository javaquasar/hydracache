#![cfg(feature = "durable-value-store")]

use hydracache::{
    ClusterEpoch, DurableValueStore, PartitionId, ReplicatedValueRecord, ReplicatedValueStore,
};

const MARKER: &[u8] = b"hydracache:durable-value-store:format";
const LEGACY: &str = concat!(
    "3d0000004843445601000000010000006b03000000070000000000000002000000",
    "000000000107000000000000000300000061006201000000df9931450e6e53e3"
);
const UPGRADED: &str = concat!(
    "5e0000004843445602000000010000006b03000000070000000000000002000000",
    "000000000107000000000000000300000061006201000000df9931450e6e53e300",
    "b0f4381818bcb1e3b10cfd146c29fd81185721e681cf035cb6174c94ba8e9e4d"
);

fn fixture(text: &str) -> Vec<u8> {
    (0..text.len())
        .step_by(2)
        .map(|i| u8::from_str_radix(&text[i..i + 2], 16).unwrap())
        .collect()
}

fn seed() -> tempfile::TempDir {
    let dir = tempfile::tempdir().unwrap();
    let mut store = DurableValueStore::open(&dir).unwrap();
    store.put_raw_record_for_test("k", fixture(LEGACY)).unwrap();
    store
        .upsert(
            "deleted",
            ReplicatedValueRecord::tombstone(
                PartitionId::new(3),
                8,
                ClusterEpoch::new(2),
                Some(ClusterEpoch::new(9)),
            ),
        )
        .unwrap();
    dir
}

#[test]
fn v1_record_migrates_to_v2_idempotently() {
    let dir = seed();
    let legacy = DurableValueStore::open(&dir).unwrap();
    let before = legacy.scan_all().unwrap();
    assert_eq!(
        legacy.get("k").unwrap().unwrap(),
        ReplicatedValueRecord::value(
            PartitionId::new(3),
            7,
            ClusterEpoch::new(2),
            b"a\0b".to_vec()
        )
    );
    assert_eq!(
        legacy.raw_record_for_test("k").unwrap().unwrap(),
        fixture(LEGACY)
    );
    drop(legacy);
    assert!(DurableValueStore::open_v2(&dir, 4).is_err());
    assert_eq!(DurableValueStore::migrate_to_v2(&dir).unwrap(), 2);
    assert!(DurableValueStore::open(&dir).is_err());
    let store = DurableValueStore::open_v2(&dir, 4).unwrap();
    assert_eq!(store.scan_all().unwrap(), before);
    assert_eq!(store.total_bytes().unwrap(), 4);
    let tombstone = store.raw_record_for_test("deleted").unwrap().unwrap();
    assert_eq!(
        store.raw_record_for_test("k").unwrap().unwrap(),
        fixture(UPGRADED)
    );
    drop(store);
    assert_eq!(DurableValueStore::migrate_to_v2(&dir).unwrap(), 0);
    let mut store = DurableValueStore::open_v2(&dir, 4).unwrap();
    assert_eq!(
        store.raw_record_for_test("deleted").unwrap().unwrap(),
        tombstone
    );
    assert_eq!(
        store.raw_record_for_test("k").unwrap().unwrap(),
        fixture(UPGRADED)
    );
    assert_eq!(store.scan_all().unwrap(), before);
    store
        .upsert(
            "k",
            ReplicatedValueRecord::value(
                PartitionId::new(3),
                9,
                ClusterEpoch::new(2),
                b"new".to_vec(),
            ),
        )
        .unwrap();
    assert_eq!(
        store.raw_record_for_test("k").unwrap().unwrap()[8..12],
        2u32.to_le_bytes()
    );
    drop(store);
    assert_eq!(
        DurableValueStore::open_v2(&dir, 4)
            .unwrap()
            .get("k")
            .unwrap()
            .unwrap()
            .version,
        9
    );
}

#[test]
fn interrupted_upgrade_refuses_both_openers_and_resumes_same_key() {
    let dir = seed();
    {
        let db = sled::open(&dir).unwrap();
        db.insert(MARKER, b"HCMIG012".as_slice()).unwrap();
        db.insert(b"record:k", fixture(UPGRADED)).unwrap();
        db.flush().unwrap();
    }
    assert!(DurableValueStore::open(&dir).is_err());
    assert!(DurableValueStore::open_v2(&dir, 4).is_err());
    assert_eq!(DurableValueStore::migrate_to_v2(&dir).unwrap(), 1);
    let store = DurableValueStore::open_v2(&dir, 4).unwrap();
    assert_eq!(
        store.raw_record_for_test("k").unwrap().unwrap(),
        fixture(UPGRADED)
    );
    assert!(store.get("deleted").unwrap().unwrap().is_tombstone());
}

#[test]
fn migration_preflight_rejects_future_or_corrupt_records_without_rewriting() {
    for (version, offset) in [(1, 8), (1, 55), (2, 8), (2, 65), (2, 97)] {
        let dir = seed();
        if version == 2 {
            DurableValueStore::migrate_to_v2(&dir).unwrap();
        }
        let mut row = fixture(if version == 2 { UPGRADED } else { LEGACY });
        if offset == 8 {
            row[offset] = 3;
        } else {
            row[offset] ^= 1;
        }
        let db = sled::open(&dir).unwrap();
        db.insert(b"record:k", row.clone()).unwrap();
        db.flush().unwrap();
        let image = || {
            sled::open(&dir)
                .unwrap()
                .iter()
                .collect::<Result<Vec<_>, _>>()
                .unwrap()
        };
        drop(db);
        let before = image();
        assert!(DurableValueStore::migrate_to_v2(&dir).is_err());
        assert!(DurableValueStore::open_v2(&dir, 4).is_err());
        assert!(DurableValueStore::open(&dir).is_err());
        assert_eq!(image(), before);
    }
}
