# Verification

The original workspace and this debranded release each passed **210 pytest tests** on Windows with Python 3.12.10. The previous project record listed 202; the results below are from new full-suite runs.

| Target | Passed | Wall time |
| --- | ---: | ---: |
| Unmodified local application | 210 | 99.96 s |
| This release | 210 | 62.07 s |

The release was started with the Windows launcher on an alternate loopback port. The health endpoint returned ok, the root returned HTTP 200, and the verified listener was stopped using the project shutdown script. These are software checks, not evidence of transcription accuracy or improved model output. The suite uses temporary working data; the repository includes only a synthetic demo.

See the root README for the reproducible test command.

## Neutral naming release

The full regression run passed 210 tests in 64.29 seconds. Two additional
migration tests passed in 0.38 seconds. An isolated backup copy of an existing
v5 catalog preserved task, file, recording group and blob row counts and passed
integrity and foreign-key checks. The copied prompt database had no baseline
records; preservation of nonempty baseline bytes and dependent references was
tested separately with synthetic data. Both upgrade paths were exercised twice.
