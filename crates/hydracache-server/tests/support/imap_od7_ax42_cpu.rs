use std::fs;
use std::path::Path;

use serde::Serialize;

use super::monotonic_ns;

pub(super) const GRID_CPUS: [usize; 3] = [1, 2, 3];
pub(super) const PACER_CPU: usize = 4;

/// PID, TID and the start time of the attested task.
pub(super) type Reactors = [(u32, u32, u64); 3];

#[derive(Debug, PartialEq, Serialize)]
struct Schedstat {
    runtime_ns: u64,
    delay_ns: u64,
    intervals: u64,
}

fn schedstat(raw: &str) -> Option<Schedstat> {
    let fields = raw
        .split_whitespace()
        .map(str::parse::<u64>)
        .collect::<Result<Vec<_>, _>>()
        .ok()?;
    let &[runtime_ns, delay_ns, intervals] = fields.as_slice() else {
        return None;
    };
    Some(Schedstat {
        runtime_ns,
        delay_ns,
        intervals,
    })
}

fn migrations(raw: &str) -> Option<u64> {
    raw.lines()
        .filter_map(|line| line.split_once(':'))
        .find(|(key, _)| key.trim() == "se.nr_migrations")?
        .1
        .trim()
        .parse()
        .ok()
}

fn task_stat(raw: &str) -> Option<(u32, u64, usize)> {
    let (identity, fields) = raw.rsplit_once(") ")?;
    let (tid, _) = identity.split_once(" (")?;
    let fields = fields.split_whitespace().collect::<Vec<_>>();
    // Field 22 is the task start time. Field 39 is the CPU that last ran it.
    Some((
        tid.parse().ok()?,
        fields.get(19)?.parse().ok()?,
        fields.get(36)?.parse().ok()?,
    ))
}

#[derive(Debug, Serialize)]
struct Sample {
    pid: u32,
    tid: u32,
    start_ticks: u64,
    processor: usize,
    affinity: String,
    nr_migrations: u64,
    schedstat: Schedstat,
    read_begin_mono_ns: u64,
    read_end_mono_ns: u64,
}

impl Sample {
    fn read(pid: u32, tid: u32) -> Result<Self, String> {
        let task = Path::new("/proc").join(format!("{pid}/task/{tid}"));
        let read = |file| {
            fs::read_to_string(task.join(file))
                .map_err(|error| format!("{pid}/{tid} {file}: {}", error.kind()))
        };
        let stat = || task_stat(&read("stat")?).ok_or_else(|| format!("{pid}/{tid}: invalid stat"));

        let read_begin_mono_ns = monotonic_ns();
        let (first_tid, first_start, _) = stat()?;
        let status = read("status")?;
        let affinity = status
            .lines()
            .find_map(|line| line.strip_prefix("Cpus_allowed_list:"))
            .map(|mask| mask.trim().to_owned())
            .ok_or_else(|| format!("{pid}/{tid}: CPU affinity is absent"))?;
        let nr_migrations = migrations(&read("sched")?)
            .ok_or_else(|| format!("{pid}/{tid}: migration counter is absent or invalid"))?;
        let schedstat = schedstat(&read("schedstat")?)
            .ok_or_else(|| format!("{pid}/{tid}: schedstat is absent or invalid"))?;
        let (last_tid, start_ticks, processor) = stat()?;
        let read_end_mono_ns = monotonic_ns();
        if first_tid != tid || last_tid != tid || first_start != start_ticks || start_ticks == 0 {
            return Err(format!("{pid}/{tid}: task identity changed while sampling"));
        }
        Ok(Self {
            pid,
            tid,
            start_ticks,
            processor,
            affinity,
            nr_migrations,
            schedstat,
            read_begin_mono_ns,
            read_end_mono_ns,
        })
    }

    fn placed(&self, cpu: usize) -> bool {
        self.processor == cpu && self.affinity == cpu.to_string()
    }

    fn follows(&self, before: &Self) -> bool {
        (self.pid, self.tid, self.start_ticks) == (before.pid, before.tid, before.start_ticks)
            && self.nr_migrations == before.nr_migrations
            && self.schedstat.runtime_ns >= before.schedstat.runtime_ns
            && self.schedstat.delay_ns >= before.schedstat.delay_ns
            && self.schedstat.intervals >= before.schedstat.intervals
            && self.read_begin_mono_ns >= before.read_end_mono_ns
    }
}

#[derive(Debug, Serialize)]
pub(super) struct Boundary {
    read_begin_mono_ns: u64,
    read_end_mono_ns: u64,
    /// Ordered by physical member slot, with CPUs 1, 2 and 3.
    reactors: [Result<Sample, String>; 3],
    timer: Option<Result<Sample, String>>,
}

impl Boundary {
    pub(super) fn read(reactors: &Reactors, timer_tid: Option<u32>) -> Self {
        let read_begin_mono_ns = monotonic_ns();
        let reactors = reactors.map(|(pid, tid, _)| Sample::read(pid, tid));
        let timer = timer_tid.map(|tid| Sample::read(std::process::id(), tid));
        Self {
            read_begin_mono_ns,
            read_end_mono_ns: monotonic_ns(),
            reactors,
            timer,
        }
    }

    pub(super) fn validate(
        &self,
        reactors: &Reactors,
        timer_tid: Option<u32>,
    ) -> Result<(), String> {
        for (slot, (entry, &(pid, tid, start_ticks))) in
            self.reactors.iter().zip(reactors).enumerate()
        {
            let entry = entry.as_ref().map_err(Clone::clone)?;
            if (entry.pid, entry.tid, entry.start_ticks) != (pid, tid, start_ticks)
                || !entry.placed(GRID_CPUS[slot])
            {
                return Err(format!(
                    "reactor slot {slot} changed identity, processor or affinity"
                ));
            }
        }
        match (&self.timer, timer_tid) {
            (None, None) => Ok(()),
            (Some(entry), Some(tid)) => {
                let entry = entry.as_ref().map_err(Clone::clone)?;
                if entry.tid == tid && entry.pid == std::process::id() && entry.placed(PACER_CPU) {
                    Ok(())
                } else {
                    Err("absolute pacer changed identity, processor or affinity".into())
                }
            }
            _ => Err("absolute pacer coverage differs from the phase generator".into()),
        }
    }

    pub(super) fn follows(&self, before: &Self, compare_timer: bool) -> Result<(), String> {
        if before.read_end_mono_ns > self.read_begin_mono_ns {
            return Err("CPU sample boundaries overlap".into());
        }
        for (slot, (entry, before)) in self.reactors.iter().zip(&before.reactors).enumerate() {
            check_counters(entry, before)
                .map_err(|error| format!("reactor slot {slot}: {error}"))?;
        }
        if compare_timer {
            match (&self.timer, &before.timer) {
                (Some(entry), Some(before)) => check_counters(entry, before)
                    .map_err(|error| format!("absolute pacer: {error}"))?,
                (None, None) => (),
                _ => return Err("absolute pacer disappeared across a CPU sample boundary".into()),
            }
        }
        Ok(())
    }
}

fn check_counters(
    entry: &Result<Sample, String>,
    before: &Result<Sample, String>,
) -> Result<(), String> {
    if entry
        .as_ref()
        .map_err(Clone::clone)?
        .follows(before.as_ref().map_err(Clone::clone)?)
    {
        Ok(())
    } else {
        Err("task migrated, changed incarnation or its scheduler counters regressed".into())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn extracts_processor_time_and_scheduler_counters() {
        let mut fields = ["0"; 37];
        fields[19] = "123456";
        fields[36] = "4";
        assert_eq!(
            task_stat(&format!("555 (task ) with spaces) {}", fields.join(" "))),
            Some((555, 123456, 4))
        );
        assert_eq!(task_stat("555 (short) 0"), None);
        assert_eq!(
            migrations("nr_migrations : 99\nse.nr_migrations : 3\n"),
            Some(3)
        );
        assert_eq!(migrations("nr_migrations : 3"), None);
        assert_eq!(
            schedstat("11 0 31\n"),
            Some(Schedstat {
                runtime_ns: 11,
                delay_ns: 0,
                intervals: 31
            })
        );
        for invalid in ["1 2", "1 2 3 4", "1 -2 3"] {
            assert_eq!(schedstat(invalid), None);
        }
    }

    fn example(cpu: usize, instant: u64) -> Result<Sample, String> {
        Ok(Sample {
            pid: std::process::id(),
            tid: 100 + cpu as u32,
            start_ticks: 250,
            processor: cpu,
            affinity: cpu.to_string(),
            nr_migrations: 11,
            schedstat: Schedstat {
                runtime_ns: instant,
                delay_ns: 0,
                intervals: 6,
            },
            read_begin_mono_ns: instant,
            read_end_mono_ns: instant,
        })
    }

    fn boundary(instant: u64) -> Boundary {
        Boundary {
            read_begin_mono_ns: instant,
            read_end_mono_ns: instant,
            reactors: GRID_CPUS.map(|cpu| example(cpu, instant)),
            timer: Some(example(PACER_CPU, instant)),
        }
    }

    #[test]
    fn rejects_mask_only_evidence_migration_counter_regression_and_missing_timer() {
        let reactors = GRID_CPUS.map(|cpu| (std::process::id(), 100 + cpu as u32, 250));
        let before = boundary(10);
        let mut after = boundary(20);
        assert!(after.validate(&reactors, Some(104)).is_ok());
        assert!(after.follows(&before, true).is_ok());
        assert!(before.follows(&after, true).is_err());
        let reactor = after.reactors[1].as_mut().unwrap();
        reactor.processor = 0;
        assert!(after.validate(&reactors, Some(104)).is_err());
        let reactor = after.reactors[1].as_mut().unwrap();
        reactor.processor = 2;
        reactor.nr_migrations += 1;
        assert!(after.validate(&reactors, Some(104)).is_ok());
        assert!(after.follows(&before, true).is_err());
        after.reactors[1] = example(2, 20);
        after.reactors[1].as_mut().unwrap().schedstat.intervals = 5;
        assert!(after.follows(&before, true).is_err());
        after.reactors[1] = example(2, 20);
        after.timer = None;
        assert!(after.validate(&reactors, Some(104)).is_err());
        assert!(after.follows(&before, true).is_err());
    }
}
