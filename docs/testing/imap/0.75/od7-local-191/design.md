# §191 · Local C1 protocol before network measurement

Single-host diagnostic only. No R9 commands or release score. Use eight fresh three-process registrations in ABCDDCBA order. No selection by p99. Keep unsuccessful attempts and stop on setup errors. A failed setup may be repaired and explicitly retried at the same position. Use one pair of optimized executables across accepted positions. Require leader in term 1 on all three voters before and after each window. Require unchanged owners and roster, R11 projection with bootstrap 2 and a separate digest of the actual leader. Slot 0 is diagnostic only. Require commit = applied at a common stable index, identical before/after state over 271 keys and real CPU affinity evidence. Keep one closed operation at a time, original seed 75007, 128 B, QUICKACK E, 100000 planned slots, 2 s warmup, 30 s scored by completion and nearest rank of primary reply minus scheduled. Netem 100 µs per direction on member traffic. Keep 64 MiB free and preserve all attempts.

| Arm | First campaign | Affinity | Process observation |
|---|---:|---|---|
| A | 2 | inherited | initial inventory, no periodic task samples |
| B | 2 | inherited | every 100 ms |
| C | 2 | grid group of slot 0/1/2 pinned to guest CPU 2/3/4 | every 100 ms |
| D | 0 | as C | every 100 ms |

The observer itself is on CPU 7. Other tasks keep their masks. No exclusive core is assumed. The Linux comm prefix may be shared by blocking workers. Pin and report the entire matching grid group, record TIDs, avoid claiming a unique reactor by name alone. Save all task samples in memory until the measured process exits. Missing mask coverage or unexplained changes prevent placement attribution. No inference about the physical host from virtual topology.

Compare A→B for observation, B→C for pinning and C→D for role separately in each traversal, always normalizing to the first named variant. Record p50, p99, SDK intervals and throughput. A directional improvement requires matching signs twice. Flag differences over 5% in both orders as material diagnostic differences only. Neither this rule nor any pair replaces the four-pair A/A test. The changed leader should reduce slot 0 latency, increase slot 2 latency and leave slot 1 as a common-time control. Check the same-ID prefix, equal plans except leader identity, and relative differences versus slot 1. Randomize nothing post hoc. Rate is an outcome of C1. No guaranteed equal offered rate.

Compare per-task running, runnable wait and involuntary switches in 100 ms bins overlapping slow GETs versus remaining bins. If wait counters are disabled or unchanged, mark wait unavailable. A correlation of switches with slow bins is a lead only. Do not equate time in SDK with local CPU or remote processing. Keep the disk probe, D1 and compilation out of C1 windows. Do not start OFF/ON, change the budget or adopt the alternate campaign for production.
