//! Process-local raw HC/2 timing for the opt-in OD-7 daemon fixture.

use std::fs::File;
use std::io::{self, Write};
use std::sync::{Mutex, OnceLock};
use std::time::{SystemTime, UNIX_EPOCH};

static TRACE: OnceLock<Option<Mutex<File>>> = OnceLock::new();

fn write_stage(
    writer: &mut impl Write,
    time: u128,
    generation: u64,
    correlation: u64,
    stage: &'static str,
) -> io::Result<()> {
    writeln!(writer, "{time}\t{generation}\t{correlation}\t{stage}")
}

pub(crate) fn record(generation: u64, correlation: u64, stage: &'static str) {
    crate::od7_pair::record(generation, correlation, stage);
    let writer = TRACE.get_or_init(|| {
        if std::env::var("HYDRACACHE_RUN_DAEMON_PROCESS_E2E").as_deref() != Ok("1") {
            return None;
        }
        let path = std::env::var_os("HYDRACACHE_OD7_HC2_CLIENT_TRACE")?;
        Some(Mutex::new(
            File::create_new(path).expect("fresh OD-7 HC/2 client trace"),
        ))
    });
    if let Some(writer) = writer {
        let timestamp = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        write_stage(
            &mut *writer.lock().unwrap(),
            timestamp,
            generation,
            correlation,
            stage,
        )
        .expect("write OD-7 HC/2 client trace");
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn stream_generation_and_correlation_are_distinct_trace_columns() {
        let mut buffer = Vec::new();
        write_stage(&mut buffer, 17, 2, 9, "grpc_send_poll").unwrap();
        assert_eq!(buffer, b"17\t2\t9\tgrpc_send_poll\n");
    }
}
