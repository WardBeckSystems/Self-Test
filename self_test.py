#!/usr/bin/env python3
# Copyright (c) 2016 Tony Kuzub, contributor and maintainer (i@like.audio). Licensed under the Apache License, Version 2.0 (http://www.apache.org/licenses/LICENSE-2.0). Ward-Beck Systems is a trademark (Ward-Beck.com - Ward-Beck.ca).
"""Self-Test: a WAV played through the whole Ward-Beck signal chain, measured at every point, as part of a release.

Purpose
    The user (2026-12-11): "a wave player to be generated as an AES67 and MXL and be passed through the entire signal
    chain and tested on the meters as a part of the release", "this automated test to be its own repository",
    "Self test". A known WAV goes into a PL400 cart player and the level is read at each point it passes:

        WAV  ->  PL400 1 (MXL flow wbs-carts-pl400-1)          the player, MXL shared memory
             ->  AES67 transmitter "PL400 1" (L24, 1 ms)        the network (host-only: TTL 0)
             ->  TEST POINT on the wire (packets, none lost)     the probe
             ->  RX 1 receiver (MXL flow wbs-rx1)               AES67 back into MXL
             ->  ROUTER OUT 1 (MXL flow wbs-router-out-1)       the router
             ->  the XTM's meters (headless Chrome)             what the operator sees

    and the CBC / Radio-Canada MXL test set (user, 2026-12-11: "the CBC test set is also there to use"), when its
    stack is up on this computer: its Test-Audio-1 flow (written by its own MXL writer, outside the Tap) read by the
    WBS reader and the official MXL SDK reader (they must agree sample for sample), through ROUTER OUT 2 to the meters,
    at the level the test set says it sends.

    The WAV is a 1 kHz sine, left at -20 dBFS and right at -14 dBFS peak (6 dB apart, so a swapped or dropped channel
    shows). Every point must read those peaks within 0.1 dB, and the meters within 0.5 dB.

Function
    Starts its own Audio Tap (WBS_PORT 18467, every control port free (the Tap's host/tests/test_tap_ports.py), its
    own shared memory, log, carts, settings and state folders, its own copy of the binary (a rebuild of the Tap during
    the test does not roll it), WBS_DRY_RUN=1 with WBS_AES67_TTL=0: nothing leaves this computer, the live Tap on :8467
    and its ports are not touched), runs the stages in order,
    prints a table, writes the report (JSON + Markdown), validates the report against the stages, stops its Tap.

Reads
    ../Ward-Beck-Audio-Tap/target/release/ward-beck-audio-tap (or --tap) and its host/tests/test_tap_ports.py,
    ../XTM.WBSps.ca (for the meters stage)
Writes
    report/self-test.json, report/self-test.md (or --out); a scratch folder under $TMPDIR, removed at the end
Status
    Stages 1-6 (WAV → MXL → AES67 → wire → RX → router) built 2026-12-11; meters stage: tools/meters.mjs.
Rerun
    Every release (release_increment.py's gate), and by hand after changing the Tap's audio path.
Needs
    Python 3.9+ (standard library only), a release build of the Tap; Node + Chrome for the meters stage.
Usage
    python3 self_test.py                  # every stage
    python3 self_test.py --no-meters      # the Tap stages only
    python3 self_test.py --keep           # leave the Tap running after (to look at it on :18467)
    python3 self_test.py --dry-run        # say what it would do
Tutorial
    Run it; a stage that fails says what it read and what it wanted. The report's "verdict" is PASS only when every
    stage passed and the report itself checks out (validate_report).
Related
    Ward-Beck-Audio-Tap (the engine), XTM.WBSps.ca (the meters), WBSps.ca/tools/release_increment.py (the gate).
"""

import argparse
import importlib.util
import json
import math
import os
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request
import wave
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent  # WBSps.ca: the Tap and the XTM beside this repo
PORT = 18467
BASE = f"http://127.0.0.1:{PORT}"
RATE = 48000
SECS = 10
# the test signal: (peak dBFS, Hz) per channel
SIGNAL = [(-20.0, 1000.0), (-14.0, 1000.0)]
TOL_DB = 0.1
METER_TOL_DB = 0.5


def make_wav(path: Path) -> None:
    """A 24-bit 48 kHz stereo WAV: each channel its sine at its peak level."""
    frames = bytearray()
    for n in range(RATE * SECS):
        for db, hz in SIGNAL:
            v = int(round(10 ** (db / 20) * math.sin(2 * math.pi * hz * n / RATE) * 8388607))
            frames += struct.pack("<i", v)[:3]
    with wave.open(str(path), "wb") as w:
        w.setnchannels(len(SIGNAL))
        w.setsampwidth(3)
        w.setframerate(RATE)
        w.writeframes(bytes(frames))


def api(path: str, body=None, timeout=8):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(BASE + path, data=data, method="GET" if body is None else "POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def wait_for(fn, secs: float, step=0.5):
    """fn() until it returns something truthy (or secs pass): its last value."""
    end = time.time() + secs
    v = None
    while time.time() < end:
        try:
            v = fn()
        except Exception as e:  # the Tap still starting
            v = None
            last = e
        if v:
            return v
        time.sleep(step)
    return v


def peaks_ok(peaks, want=None, tol=TOL_DB):
    want = want or [db for db, _ in SIGNAL]
    if not isinstance(peaks, list) or len(peaks) < len(want):
        return False
    return all(abs(p - w) <= tol for p, w in zip(peaks, want))


def fmt(peaks):
    return " / ".join(f"{p:.2f}" for p in peaks) if isinstance(peaks, list) and peaks else "none"


class Run:
    def __init__(self):
        self.stages = []

    def stage(self, key, name, ok, measured, wanted, note=""):
        ok = None if ok is None else bool(ok)
        self.stages.append({"key": key, "name": name, "pass": ok, "measured": measured, "wanted": wanted, "note": note})
        print(f"  {'SKIP' if ok is None else 'PASS' if ok else 'FAIL'}  {name:<34} {measured!s:<28} want {wanted}{('  · ' + note) if note else ''}", flush=True)
        return ok


def flow_peaks(flow):
    d = api(f"/api/mxl/flow/{flow}/levels")
    return d.get("peak_db") or []


def tap_port_env(binary: Path) -> dict:
    """Every control port of the Tap on a free port of its own: the Tap repo's host/tests/test_tap_ports.py.

    Why: on the default ports (Ember+ :9000, NMOS :9012-:9014, ST 2138 :9015, RPC :9016, OSC :9017, SNMP UDP 1161)
    the Self-Test's Tap took them first, and the live Tap's control protocols stayed off (Tap #69, 2026-12-18)."""
    for repo in (binary.resolve().parents[2], ROOT / "Ward-Beck-Audio-Tap"):
        helper = repo / "host" / "tests" / "test_tap_ports.py"
        if helper.exists():
            spec = importlib.util.spec_from_file_location("test_tap_ports", helper)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod.tap_port_env()
    sys.exit(f"no host/tests/test_tap_ports.py in the Tap repo of {binary}: the test Tap would take the live Tap's ports")


def start_tap(binary: Path, scratch: Path) -> subprocess.Popen:
    env = dict(os.environ)
    for k in ("shm", "log", "carts", "config", "data", "state"):
        (scratch / k).mkdir(parents=True, exist_ok=True)
    env.update(tap_port_env(binary))
    env.update({
        "WBS_PORT": str(PORT), "WBS_SHM_BASE": str(scratch / "shm"), "WBS_LOG_FILE": str(scratch / "log" / "tap.log"),
        "WBS_CARTS_DIR": str(scratch / "carts"), "WBS_DRY_RUN": "1", "WBS_AES67_TTL": "0", "WBS_PANEL_PORTS": "0",
        # its own settings and state: the live Tap's tap.json and state folder are neither read nor written
        "WBS_CONFIG": str(scratch / "config" / "tap.json"), "XDG_CONFIG_HOME": str(scratch / "config"),
        "XDG_DATA_HOME": str(scratch / "data"), "XDG_STATE_HOME": str(scratch / "state"),
    })
    # Its own copy of the binary, in the scratch folder. Why: the split Tap watches its binary and rolls every process
    # onto a new file (the rolling upgrade), and makes its processes' named links beside it. Run from target/release,
    # any cargo build of the Tap during the test (the release gate builds the plugins beside it) rolled the test Tap
    # mid-stage: its carts bucket was replaced and wbs-carts-pl400-1 never came back (Ward-Beck-Audio-Tap#65).
    (scratch / "bin").mkdir(parents=True, exist_ok=True)
    own = scratch / "bin" / binary.name
    shutil.copy2(binary, own)
    out = open(scratch / "tap.out", "w")
    return subprocess.Popen([str(own)], env=env, stdout=out, stderr=subprocess.STDOUT, start_new_session=True)


def run_chain(run: Run, scratch: Path, wav: Path) -> None:
    """Stages 1-6 against the Tap on PORT."""
    # 1 the WAV, in the carts library
    lib = wait_for(lambda: api("/api/carts", {"rescan": True}).get("library"), 10)
    names = [x.get("path", "") for x in lib or []]
    run.stage("wav", "WAV in the carts library", wav.name in names, f"{len(names)} file(s)", wav.name)

    # 2 the player: PL400 1, cart 1, looped, playing → its MXL flow
    api("/api/carts", {"assign": [0, 0], "track": wav.name})
    wait_for(lambda: api("/api/carts")["modules"][0]["carts"][0].get("ready"), 10)
    api("/api/carts", {"loop": [0, 0]})
    cart = api("/api/carts", {"play": [0, 0]})["modules"][0]["carts"][0]
    pk = wait_for(lambda: (lambda p: p if peaks_ok(p) else None)(flow_peaks("wbs-carts-pl400-1")), 8) or flow_peaks("wbs-carts-pl400-1")
    run.stage("mxl", "PL400 1 · MXL wbs-carts-pl400-1", peaks_ok(pk), fmt(pk), fmt([d for d, _ in SIGNAL]),
              f"playing={cart.get('playing')} loop={cart.get('loop')}")

    # 3 its AES67 transmitter
    api("/api/aes67", {"flow_id": "wbs-carts-pl400-1", "enabled": True})

    def tx():
        t = [t for t in api("/api/aes67")["transmitters"] if t["flow_id"] == "wbs-carts-pl400-1"][0]
        return t if t.get("running") and t.get("packets", 0) > 500 else None
    t = wait_for(tx, 10) or {}
    run.stage("aes67", "AES67 TX PL400 1", bool(t), f"{t.get('packets', 0)} packets",
              "> 500 packets", f"{t.get('multicast_ip')}:{t.get('port')} {t.get('encoding')} {t.get('ptime_ms')} ms")

    # 4 the test point on the wire (it waits for the SAP announcement)
    api("/api/testpoint", {"kind": "aoip", "ref": "PL400 1"})
    p = wait_for(lambda: (lambda q: q if q.get("status") == "running" and q.get("packets", 0) > 1000 else None)(api("/api/testpoint").get("point") or {}), 45, 1) or {}
    run.stage("wire", "TEST POINT · AES67 on the wire", bool(p) and p.get("lost_packets", 1) == 0,
              f"{p.get('packets', 0)} packets, {p.get('lost_packets', '?')} lost", "> 1000, none lost", p.get("source", "") or p.get("hint", ""))

    # 5 RX 1 receives it → MXL wbs-rx1
    api("/api/receiver", {"slot": "rx1", "kind": "aoip", "ref": "PL400 1"})
    pk = wait_for(lambda: (lambda q: q if peaks_ok(q) else None)(flow_peaks("wbs-rx1")), 45, 1) or flow_peaks("wbs-rx1")
    rx = (api("/api/receiver").get("rx1") or {}).get("point") or {}
    run.stage("rx", "RX 1 · MXL wbs-rx1", peaks_ok(pk), fmt(pk), fmt([d for d, _ in SIGNAL]),
              f"{rx.get('packets', 0)} packets, {rx.get('lost_packets', '?')} lost")

    # 6 the router: OUT 1 ← RX 1
    api("/api/router", {"out": 1, "inputs": ["wbs-rx1"]})

    def router():
        o = api("/api/router")["outputs"][0]
        return (o, pk) if peaks_ok(o.get("dbfs")) and peaks_ok(pk := flow_peaks("wbs-router-out-1")) else None
    o, pk = wait_for(router, 15) or (api("/api/router")["outputs"][0], flow_peaks("wbs-router-out-1"))
    run.stage("router", "ROUTER OUT 1 · MXL wbs-router-out-1", peaks_ok(o.get("dbfs")) and peaks_ok(pk),
              f"{fmt(o.get('dbfs'))} (flow {fmt(pk)})", fmt([d for d, _ in SIGNAL]), o.get("error") or "")


CBC_DOMAIN = Path("/dev/shm/mxl/domain_1")


def run_cbc(run: Run, scratch: Path) -> dict:
    """The CBC test set's audio: its flow, both MXL readers, the router. Skipped (said so) when the stack is down."""
    try:
        st = api("/api/cbc/status")
    except Exception:
        st = {}
    flow = (st.get("flows") or {}).get("audio1")
    if not (st.get("online") and st.get("running") and flow and (CBC_DOMAIN / f"{flow}.mxl-flow").exists()):
        run.stage("cbc", "CBC test set · Test-Audio-1", None, "not running", "the CBC MXL stack up",
                  "skipped: start it from /CBC (POWER) to include it")
        return {}
    # a read-only view of its domain beside the Self-Test's own (never the live Tap's base)
    link = scratch / "shm" / CBC_DOMAIN.name
    if not link.exists():
        link.symlink_to(CBC_DOMAIN)
    level = float(st.get("level_db", -20.0))
    want = [level, level]
    pk = wait_for(lambda: (lambda q: q if peaks_ok(q, want) else None)(flow_peaks(flow)), 15) or flow_peaks(flow)
    run.stage("cbc", "CBC test set · Test-Audio-1", peaks_ok(pk, want), fmt(pk), fmt(want), f"{st.get('audio_pattern')} · {flow}")
    c = api(f"/api/mxlsdk/compare?flow={flow}&count=4800")
    run.stage("cbc_sdk", "CBC · WBS reader = MXL SDK reader", bool(c.get("match")) and c.get("samples", 0) > 0,
              f"{c.get('equal', 0)}/{c.get('samples', 0)} equal, max diff {c.get('max_diff')}", "every sample equal",
              c.get("error", "") or f"in play {c.get('in_play')}")
    api("/api/router", {"out": 2, "inputs": [flow]})
    o = wait_for(lambda: (lambda x: x if peaks_ok(x.get("dbfs"), want) else None)(api("/api/router")["outputs"][1]), 15) or api("/api/router")["outputs"][1]
    run.stage("cbc_router", "CBC · ROUTER OUT 2", peaks_ok(o.get("dbfs"), want), fmt(o.get("dbfs")), fmt(want), o.get("error") or "")
    return {"flow": "wbs-router-out-2", "want": want}


def run_meters(run: Run, scratch: Path, key="meters", name="XTM meters · ROUTER OUT 1", flow="wbs-router-out-1", want=None, reuse=False) -> None:
    """The XTM's meters, headless, on a flow (tools/meters.mjs)."""
    want = want or [d for d, _ in SIGNAL]
    script = HERE / "tools" / "meters.mjs"
    xtm = ROOT / "XTM.WBSps.ca"
    p = subprocess.run(["node", str(script), "--xtm", str(xtm), "--port", str(PORT), "--flow", flow,
                        "--scratch", str(scratch / "meters")] + (["--reuse-build"] if reuse else []), capture_output=True, text=True, timeout=600)
    line = next((l for l in p.stdout.splitlines() if l.startswith("meters: ")), "")
    try:
        got = json.loads(line[len("meters: "):]) if line else {}
    except ValueError:
        got = {}
    pk = got.get("peak_db") or []
    note = got.get("note") or (p.stderr.strip().splitlines() or [""])[-1][:160]
    # VU and RMS are judged too (XTM#77): 0 VU = -18 dBFS, so a sine reads its peak + 18 VU and its peak - 3.01 dB RMS,
    # on the WASM path and on the JS path
    want_vu, want_rms = [w + 18 for w in want], [w - 3.01 for w in want]
    js = got.get("js") or {}
    ok_vu = peaks_ok(got.get("vu_db"), want_vu, tol=METER_TOL_DB) and (not js.get("vu_db") or peaks_ok(js["vu_db"], want_vu, tol=METER_TOL_DB))
    ok_rms = peaks_ok(got.get("rms_db"), want_rms, tol=METER_TOL_DB) and (not js.get("rms_db") or peaks_ok(js["rms_db"], want_rms, tol=METER_TOL_DB))
    if got.get("vu_db"):
        note = (note + " · " if note else "") + (f"VU {fmt(got.get('vu_db'))} (want {fmt(want_vu)}), "
                                                 f"RMS {fmt(got.get('rms_db'))} (want {fmt(want_rms)})"
                                                 + (f", JS path VU {fmt(js.get('vu_db'))} RMS {fmt(js.get('rms_db'))}" if js.get("vu_db") else ""))
    run.stage(key, name, peaks_ok(pk, want, tol=METER_TOL_DB) and ok_vu and ok_rms, fmt(pk), f"{fmt(want)} ± {METER_TOL_DB}", note)


def validate_report(report: dict) -> list:
    """The report checks out: every stage there once, in order, its verdict what its numbers say, the verdict the
    stages'. Returns the problems (none: valid)."""
    problems = []
    keys = [s["key"] for s in report["stages"]]
    want = ["wav", "mxl", "aes67", "wire", "rx", "router"]
    if "cbc" in keys:
        cbc_ran = next(s for s in report["stages"] if s["key"] == "cbc")["pass"] is not None
        want += ["cbc"] + (["cbc_sdk", "cbc_router"] if cbc_ran else [])
    if report.get("meters"):
        want += ["meters"] + (["cbc_meters"] if "cbc_router" in keys else [])
    if keys != want:
        problems.append(f"stages {keys}, want {want}")
    for s in report["stages"]:
        if s["key"] in ("mxl", "rx") and s["pass"] != peaks_ok([float(x) for x in s["measured"].split(" / ")] if s["measured"] != "none" else []):
            problems.append(f"{s['key']}: pass={s['pass']} does not match its measured {s['measured']}")
    if report["verdict"] != ("PASS" if report["stages"] and all(s["pass"] is not False for s in report["stages"]) else "FAIL"):
        problems.append("the verdict does not follow the stages")
    return problems


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--tap", type=Path, default=ROOT / "Ward-Beck-Audio-Tap" / "target" / "release" / "ward-beck-audio-tap")
    ap.add_argument("--out", type=Path, default=HERE / "report")
    ap.add_argument("--no-meters", action="store_true")
    ap.add_argument("--keep", action="store_true")
    ap.add_argument("--no-cbc", action="store_true", help="leave the CBC test set out")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    if a.dry_run:
        print(f"would start {a.tap} on :{PORT} (dry run, AES67 TTL 0), play a {SECS} s WAV {SIGNAL} through "
              f"PL400 → AES67 → test point → RX 1 → ROUTER OUT 1{'' if a.no_meters else ' → XTM meters'}, report to {a.out}")
        return 0
    if not a.tap.exists():
        print(f"no Tap build at {a.tap}: cargo build --release in Ward-Beck-Audio-Tap", file=sys.stderr)
        return 2
    try:
        urllib.request.urlopen(BASE + "/api/status", timeout=1)
        print(f"something already answers on :{PORT}: stop it first", file=sys.stderr)
        return 2
    except Exception:
        pass
    scratch = Path(tempfile.mkdtemp(prefix="wbs-self-test-"))
    wav = scratch / "carts" / "self-test.wav"
    (scratch / "carts").mkdir(parents=True)
    make_wav(wav)
    tap = start_tap(a.tap, scratch)
    run = Run()
    started = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    print(f"Self-Test: {wav.name} ({SECS} s, 1 kHz, L {SIGNAL[0][0]} R {SIGNAL[1][0]} dBFS) through the chain, Tap :{PORT}")
    try:
        if not wait_for(lambda: api("/api/status", timeout=2), 30):
            run.stage("wav", "Tap answering", False, "no answer", f":{PORT}")
        else:
            run_chain(run, scratch, wav)
            cbc = {} if a.no_cbc else run_cbc(run, scratch)
            if not a.no_meters:
                run_meters(run, scratch)
                if cbc:
                    run_meters(run, scratch, "cbc_meters", "XTM meters · CBC on ROUTER OUT 2", cbc["flow"], cbc["want"], reuse=True)
    finally:
        if not a.keep:
            os.killpg(tap.pid, signal.SIGINT)
            try:
                tap.wait(10)
            except subprocess.TimeoutExpired:
                os.killpg(tap.pid, signal.SIGKILL)
    report = {
        "test": "Self-Test", "started": started, "tap": str(a.tap), "signal": [{"peak_dbfs": d, "hz": h} for d, h in SIGNAL],
        "tolerance_db": TOL_DB, "meters": not a.no_meters, "stages": run.stages,
        "verdict": "PASS" if run.stages and all(s["pass"] is not False for s in run.stages) else "FAIL",
    }
    problems = validate_report(report)
    report["report_valid"] = not problems
    report["report_problems"] = problems
    if problems:
        report["verdict"] = "FAIL"
    a.out.mkdir(parents=True, exist_ok=True)
    (a.out / "self-test.json").write_text(json.dumps(report, indent=2) + "\n")
    md = [f"# Self-Test {report['verdict']}", "", f"{started} · signal 1 kHz L {SIGNAL[0][0]} / R {SIGNAL[1][0]} dBFS", "",
          "| Stage | Result | Measured | Wanted | Note |", "|---|---|---|---|---|"]
    md += [f"| {s['name']} | {'SKIP' if s['pass'] is None else 'PASS' if s['pass'] else 'FAIL'} | {s['measured']} | {s['wanted']} | {s['note']} |" for s in run.stages]
    md += ["", f"Report valid: {'yes' if not problems else 'no: ' + '; '.join(problems)}", ""]
    (a.out / "self-test.md").write_text("\n".join(md))
    print(f"Self-Test {report['verdict']} · report {a.out / 'self-test.md'}" + (f" · report problems: {problems}" if problems else ""))
    if a.keep:
        print(f"Tap left running on :{PORT} (pid {tap.pid}), scratch {scratch}")
    else:
        shutil.rmtree(scratch, ignore_errors=True)
    return 0 if report["verdict"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
