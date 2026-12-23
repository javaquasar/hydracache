fn prepared_gate(
    prepared: &Prepared,
    capture: &Mutex<Capture>,
    active: &mut Option<u64>,
    epoch: u64,
    enabled: bool,
) -> (usize, usize) {
    // Writers never need the output, and close waits without holding Capture.
    AX42_MARKED.store(false, Ordering::Release);
    let result = if enabled {
        prepared.window.open(epoch).map(|()| {
            *active = Some(epoch);
            h6::open_block(epoch, prepared.origin);
            AX42_MARKED.store(true, Ordering::Release);
            0
        })
    } else {
        let result = if let Some(previous) = active.take() {
            let mut output = {
                let mut inner = capture.lock().expect("prepared marker output");
                std::mem::replace(&mut inner.output, Box::new(std::io::sink()))
            };
            let collected = prepared.window.close(previous, output.as_mut());
            capture.lock().expect("restore prepared marker output").output = output;
            collected
        } else {
            prepared.window.healthy().map(|()| 0)
        };
        h6::close_block(epoch);
        result
    };
    match result {
        Ok(rows) => (rows, 0),
        Err(error) => {
            retain_fault(prepared, &error);
            (0, 1)
        }
    }
}
