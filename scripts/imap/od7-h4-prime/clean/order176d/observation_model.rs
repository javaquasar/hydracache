pub(super) fn model_pages(owners: &[Pair], sequence: u64) -> Vec<Pages> {
    (0..3)
        .map(|slot| {
            let ids = |primary: bool| {
                owners
                    .iter()
                    .enumerate()
                    .filter(|(_, row)| {
                        if primary {
                            row.primary == slot
                        } else {
                            row.backup == slot
                        }
                    })
                    .map(|(id, _)| id)
                    .collect()
            };
            Pages {
                sequence,
                page_ages_ms: vec![0; owners.len().div_ceil(64)],
                conflicts: 0,
                primary: ids(true),
                backup: ids(false),
            }
        })
        .collect()
}
