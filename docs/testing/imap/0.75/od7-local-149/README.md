# OD-7 H3.3a repeated-key background

The short and long local WSL runs are in `short/` and `long/`. Each has the raw plan, phase, probe, result and independently recomputed summary. Use Rust 1.94.0 with the [H3.3 instructions](../od7-local-147/README.md) and current H3.3a source.

```bash
HYDRACACHE_RUN_DAEMON_PROCESS_E2E=1 HYDRACACHE_OD7_H33_LOOPBACK_DIR="$H33_LOOPBACK" \
  cargo +1.94.0 test --offline --locked --jobs 4 -p hydracache-server \
  --test hc2_daemon_process -- --ignored --exact od7_h33a_loopback_reused_keys --nocapture
HYDRACACHE_OD7_H33A_INPUT="$H33_LOOPBACK" python3 -B -m unittest discover \
  -s scripts/imap -p test_od7_verify_h33.py -v
python3 -B scripts/imap/od7_verify_h33.py "$H33_SCENARIO/scenario-rtt.json" "$H33_LOOPBACK"
```

Use the immutable §147 scripted scenario as the first replay argument. The long fixture registers 800 slots at 25/s, with two seconds of warmup and a 30-second window. The verifier checks the actual SDK method, key fingerprint, schedule and previous settlement for each slot. Intervals use a half-open right boundary. The 60 idle and 60 loaded samples use the existing capabilities route.

The files contain test keys and brief diagnostics. The temporary member journals, token and PKI are excluded.
