# Self-Test

A WAV played through the whole Ward-Beck signal chain and measured at every point, plus the CBC / Radio-Canada MXL
test set when its stack is up. It runs as part of every release.

```
python3 self_test.py              # every stage; exit 0 = PASS
python3 self_test.py --no-meters  # the Tap stages only (no Chrome)
python3 self_test.py --no-cbc     # leave the CBC test set out
python3 self_test.py --keep       # leave its Tap running on :18467 to look at
```

It starts its own Audio Tap on :18467 with its own shared memory, log and carts folders. AES67 is host-only
(`WBS_PROFILE=full` so that it may transmit, `WBS_DRY_RUN=1`, `WBS_AES67_TTL=0`). The live Tap on :8467 and the network are not touched. The meters stage opens
the XTM headless, and Node answers every request the page makes to :8467 from the Self-Test's Tap instead.

## The chain

| Stage | What is read | Wanted |
|---|---|---|
| WAV in the carts library | `/api/carts` | `self-test.wav` (10 s, 1 kHz, L −20, R −14 dBFS peak) |
| PL400 1 · MXL | `/api/mxl/flow/wbs-carts-pl400-1/levels` | −20.00 / −14.00 ± 0.1 |
| AES67 TX PL400 1 | `/api/aes67` | running, > 500 packets |
| TEST POINT on the wire | `/api/testpoint` (aoip, SAP name) | > 1000 packets, none lost |
| RX 1 · MXL | `/api/mxl/flow/wbs-rx1/levels` | −20.00 / −14.00 ± 0.1 |
| ROUTER OUT 1 | `/api/router` + its flow | −20.00 / −14.00 ± 0.1 |
| CBC test set · Test-Audio-1 | its MXL flow (domain_1, read-only) | the level it says it sends |
| CBC · WBS reader = MXL SDK reader | `/api/mxlsdk/compare` | every sample equal |
| CBC · ROUTER OUT 2 | `/api/router` | its level |
| XTM meters · ROUTER OUT 1 / OUT 2 | `xtmAudio.getLevels()` in the page: `dbfs`, `vuDb`, `rmsDb`, WASM and JS paths | the same peaks, VU = peak + 18, RMS = peak − 3.01, each ± 0.5 |

The report goes to `report/self-test.json` and `report/self-test.md`. It names the commit of the Tap checkout and of
the XTM checkout (`-dirty`: a tracked file differs), so build the Tap from the checkout before the run. `validate_report` then checks it: every stage
is there once and in order, each verdict matches its numbers, and the overall verdict follows from the stages. A
report that does not check out is a FAIL. A stage that cannot run (the CBC stack down) is a SKIP, and the report says so.

## What it has found

- 2026-12-11: receivers never put what they received into MXL, so the router could not take an RX line (`wbs-rx1
  not found`). Fixed in Ward-Beck-Audio-Tap: receivers publish `wbs-rxN` / `wbs-rxN-ams81`.
- 2026-12-11: the XTM's Tap link answered the meter feed's `/pcm` reads from its shared stream, which drops the
  feed's headers and its binary body, so a meter on an MXL flow read noise. Fixed in XTM.WBSps.ca (`local-network.ts`).
- 2026-12-11: on an MXL feed the XTM's `vuDb` stayed at 4.21 on both channels and `rmsDb` at −60, while the dBFS
  peaks were right. Fixed in XTM.WBSps.ca#77: the page load set the McCurdy attenuator (−20 dB, so +24 dB too hot:
  the VU pin stop), and the WASM path gave no RMS. Now judged: VU and RMS on the WASM and the JS path.

## Next

Each insert module (EQ, compressor, filter) gets a test routine and a result that checks its report: a known signal
through the module at known settings, its measured response against what the settings say.

## No connection or affiliation

This is an independent project. It has **no connection to, affiliation with, sponsorship by or endorsement from** any
company, broadcaster, standards body or project named in it, including CBC/Radio-Canada (whose MXL test set it reads when that is running), the Linux Foundation and the EBU (MXL), the AES (AES67) and Google (Chrome, used headless).

Those names, and any trademarks they carry, belong to their owners. They are used here only to say what this software
works with, reads or follows (a format, a protocol, a standard, a test set), which is a description, not a claim of any
relationship. Nothing here is a product of those organisations, and they do not support it: questions go to this
repository's issues, never to them.

Licensed under the Apache License 2.0 (LICENSE, NOTICE).
