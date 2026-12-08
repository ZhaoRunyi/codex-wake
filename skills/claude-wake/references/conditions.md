# Designing a condition

A probe must be bounded, non-interactive and read authoritative state. Emit a match token and exit
zero only for a known satisfied condition. Exit zero without a token means known but not ready.
Every nonzero exit, including timeout, is UNKNOWN and never matches even if stdout contains the
match token. Include terminal workload failures when they should wake the session for diagnosis;
keep them distinct from failures to query the workload.

Use a stable semantic `--probe-key` for comparable calls. Calibration measures wall time, child CPU,
host load and failures to limit polling duty. Repeated query failures back off up to `--max-seconds`.
Probes run as `bash -lc` in `--workdir` with stdin closed and a timeout; login profiles affect cost
and environment. Do not print a match token merely as part of an echoed command.

Use the domain skill's lifecycle probe for PBS:

```bash
--probe-key pbs-job-state \
--probe-command '/path/to/pbs-gpu job-state JOBID' \
--match '^LEFT_QUEUE'
```

`IN_QUEUE Q|R|H|...` exits 0, `LEFT_QUEUE` exits 0 on Unknown Job Id or finished state F, and
`UNKNOWN <reason>` exits 3 for query/auth/network/timeout/parse failures. Do not turn arbitrary
`qstat` errors into completion. `LEFT_QUEUE` proves only that the job left the active queue;
reread logs, exit status and output artifacts to decide task success. To wake on allocation too,
use `--match '^(IN_QUEUE R|LEFT_QUEUE)'`; R does not prove application health.

The usage-limit probe is a specialized availability check: it waits for reset plus grace and then
makes a minimal model request. `WAITING` and `LIMITED` are known nonmatches, `UNKNOWN` exits 3,
and only `AVAILABLE` matches. A parse failure cannot itself imply availability. Reset time alone
is usable only with the explicit `--no-verify` option; the hook does not use that option.
