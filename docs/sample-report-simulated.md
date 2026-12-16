# Drive burn-in report - run-20261204-180406

- **Host:** example-host
- **Mode:** QUICK
- **Patterns:** 0x00
- **Phases:** baseline, short, long, badblocks, final_long
- **Started:** 2026-12-04 18:04:06
- **Last update:** 2026-12-04 18:04:28
- **Tool:** drive-burnin 1.0 (SIMULATED)

## Summary

| Verdict | Drive |
|---|---|
| **PASS** | SIMDISK1  WUH721816ALE6L4  67.1 MB |
| **FAIL** | SIMDISK2  WUH721816ALE6L4  67.1 MB |

## SIMDISK1  WUH721816ALE6L4  67.1 MB - PASS

Device `/tmp/sample-run/disk1.img`, resumes 0, max temp 34 C, badblocks errors r/w/c 0/0/0.

| Phase | Status | Duration | Detail |
|---|---|---|---|
| baseline | done | 0s |  |
| short | done | 2s |  |
| long | done | 6s |  |
| badblocks | done | 6s |  |
| final_long | done | 6s |  |
| verdict | done | 0s |  |

| ID | Attribute | Baseline | Final | Delta |
|---|---|---:|---:|---:|
| 1 | Raw_Read_Error_Rate | 0 | 0 | 0 |
| 5 | Reallocated_Sector_Ct | 0 | 0 | 0 |
| 7 | Seek_Error_Rate | 0 | 0 | 0 |
| 9 | Power_On_Hours | 9120 | 9120 | 0 |
| 10 | Spin_Retry_Count | 0 | 0 | 0 |
| 194 | Temperature_Celsius | 34 | 34 | 0 |
| 196 | Reallocated_Event_Count | 0 | 0 | 0 |
| 197 | Current_Pending_Sector | 0 | 0 | 0 |
| 198 | Offline_Uncorrectable | 0 | 0 | 0 |
| 199 | UDMA_CRC_Error_Count | 0 | 0 | 0 |

## SIMDISK2  WUH721816ALE6L4  67.1 MB - FAIL

Device `/tmp/sample-run/disk2.img`, resumes 0, max temp 34 C, badblocks errors r/w/c 0/0/0.

**Fail reasons**

- Reallocated_Sector_Ct increased by 4 (allowed 0)
- Current_Pending_Sector increased by 1 (allowed 0)
- 1 pending sector(s) remain at the end (allowed 0)

| Phase | Status | Duration | Detail |
|---|---|---|---|
| baseline | done | 0s |  |
| short | done | 2s |  |
| long | done | 6s |  |
| badblocks | done | 6s |  |
| final_long | failed | 2s | criteria exceeded (see fail reasons) |
| verdict | done | 0s |  |

| ID | Attribute | Baseline | Final | Delta |
|---|---|---:|---:|---:|
| 1 | Raw_Read_Error_Rate | 0 | 0 | 0 |
| 5 | Reallocated_Sector_Ct | 0 | 4 | 4 |
| 7 | Seek_Error_Rate | 0 | 0 | 0 |
| 9 | Power_On_Hours | 9120 | 9121 | 1 |
| 10 | Spin_Retry_Count | 0 | 0 | 0 |
| 194 | Temperature_Celsius | 34 | 34 | 0 |
| 196 | Reallocated_Event_Count | 0 | 0 | 0 |
| 197 | Current_Pending_Sector | 0 | 1 | 1 |
| 198 | Offline_Uncorrectable | 0 | 0 | 0 |
| 199 | UDMA_CRC_Error_Count | 0 | 0 | 0 |
