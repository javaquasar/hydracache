use serde::Serialize;

/// Half-open SDK issue-order boundaries. Sequence breaks ties when two starts
/// share a clock tick. Completion time never determines cohort membership.
#[derive(Debug, Serialize)]
pub(super) struct ObservationWindow {
    first: (u64, usize),
    first_after: (u64, usize),
    measured_gets: usize,
    last_measured_finish_ns: u64,
    first_worker_finish_ns: u64,
}

impl ObservationWindow {
    pub(super) fn measure(
        guard: usize,
        concurrency: usize,
        observations: impl Iterator<Item = (usize, u64, u64)>,
    ) -> Self {
        let mut ordered: Vec<_> = observations.collect();
        assert!(concurrency > 0 && guard >= concurrency);
        assert!(
            guard <= (ordered.len().saturating_sub(1)) / 2,
            "empty observation window"
        );
        ordered.sort_unstable_by_key(|&(sequence, start, _)| (start, sequence));
        let cut = ordered.len() - guard;
        let middle = &ordered[guard..cut];
        let first = (middle[0].1, middle[0].0);
        let first_after = (ordered[cut].1, ordered[cut].0);
        let last_measured_finish_ns = middle.iter().map(|row| row.2).max().unwrap();

        // The closed-loop fixture assigns worker i every concurrency-th ID.
        // The guards prove the requested load was sustained on both boundaries.
        let mut active_before = vec![false; concurrency];
        let mut active_after = vec![false; concurrency];
        let mut last_finish = vec![0; concurrency];
        for &(sequence, start, finish) in &ordered {
            assert!(start <= finish);
            let worker = sequence % concurrency;
            active_before[worker] |= finish < first.0;
            active_after[worker] |= start > last_measured_finish_ns;
            last_finish[worker] = last_finish[worker].max(finish);
        }
        assert!(active_before.iter().all(|&ok| ok), "worker missed lead-in");
        assert!(
            active_after.iter().all(|&ok| ok),
            "worker retired before window completion"
        );

        Self {
            first,
            first_after,
            measured_gets: middle.len(),
            last_measured_finish_ns,
            first_worker_finish_ns: last_finish.into_iter().min().unwrap(),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn observation_window_keeps_slow_get_crossing_cut_and_orders_by_start() {
        let rows = [
            (0, 0, 1),
            (1, 0, 1),
            (2, 2, 3),
            (3, 2, 3),
            (4, 5, 20),
            (5, 6, 7),
            (6, 21, 22),
            (7, 8, 9),
            (8, 23, 24),
            (9, 22, 23),
        ];
        let w = ObservationWindow::measure(4, 2, rows.into_iter());
        assert_eq!((w.first, w.first_after), ((5, 4), (8, 7)));
        assert_eq!(w.measured_gets, 2);
        assert_eq!(w.last_measured_finish_ns, 20);
        assert_eq!(w.first_worker_finish_ns, 23);
    }

    #[test]
    fn observation_window_uses_sequence_to_break_start_ties() {
        let rows = [
            (0, 0, 1),
            (1, 0, 1),
            (2, 2, 3),
            (3, 2, 4),
            (4, 5, 6),
            (5, 5, 6),
            (6, 7, 8),
        ];
        let w = ObservationWindow::measure(3, 2, rows.into_iter().rev());
        assert_eq!(
            (w.first, w.first_after, w.measured_gets),
            ((2, 3), (5, 4), 1)
        );
    }

    #[test]
    #[should_panic(expected = "retired before window completion")]
    fn observation_window_rejects_exhausted_worker() {
        let rows = [
            (0, 0, 1),
            (1, 0, 1),
            (2, 2, 20),
            (3, 3, 4),
            (4, 21, 22),
            (5, 5, 6),
        ];
        ObservationWindow::measure(2, 2, rows.into_iter());
    }

    #[test]
    #[should_panic(expected = "missed lead-in")]
    fn observation_window_rejects_late_worker() {
        let rows = [
            (0, 0, 1),
            (2, 2, 3),
            (1, 4, 5),
            (3, 6, 7),
            (4, 8, 9),
            (5, 8, 9),
        ];
        ObservationWindow::measure(2, 2, rows.into_iter());
    }

    #[test]
    #[should_panic(expected = "empty observation window")]
    fn observation_window_rejects_empty_middle() {
        ObservationWindow::measure(1, 1, [(0, 0, 1), (1, 1, 2)].into_iter());
    }
}
