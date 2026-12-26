#!/usr/bin/env python3
# Copyright (c) 2016 Tony Kuzub, contributor and maintainer (i@like.audio). Licensed under the Apache License, Version 2.0 (http://www.apache.org/licenses/LICENSE-2.0). Ward-Beck Systems is a trademark (Ward-Beck.com - Ward-Beck.ca).
"""Self-Test: a WAV (Waveform Audio File Format) file played through the whole Ward-Beck signal chain, measured at every point, as part of a release.

Purpose
    The user (2026-12-11): "a wave player to be generated as an AES67 and MXL and be passed through the entire signal
    chain and tested on the meters as a part of the release", "this automated test to be its own repository",
    "Self test". A known WAV goes into a PL400 cart player, out as AES67 (Audio Engineering Society standard 67 for
    audio over Internet Protocol) and MXL (Media eXchange Layer), and the level is read at each point it passes:

        WAV  ->  PL400 1 (MXL flow wbs-carts-pl400-1)          the player, MXL shared memory
             ->  AES67 transmitter "PL400 1" (L24, 1 millisecond)  the network (host-only: TTL (Time To Live) 0)
             ->  TEST POINT on the wire (packets, none lost)     the probe
             ->  receiver 1 (MXL flow wbs-rx1)                  AES67 back into MXL
             ->  ROUTER OUT 1 (MXL flow wbs-router-out-1)       the router
             ->  the XTM (Ward-Beck XTM console) meters         what the operator sees (headless Chrome)

    and the CBC (Canadian Broadcasting Corporation) / Radio-Canada MXL test set (user, 2026-12-11: "the CBC test set is also there to use"), when its
    stack is up on this computer: its Test-Audio-1 flow (written by its own MXL writer, outside the Tap) read by the
    WBS (Ward-Beck Systems) reader and the official MXL SDK (Software Development Kit) reader (they must agree sample for sample), through ROUTER OUT 2 to the meters,
    at the level the test set says it sends.

    The WAV is a 1 kilohertz sine, left at -20 dBFS (decibels relative to Full Scale) and right at -14 dBFS peak
    (6 decibels apart, so a swapped or dropped channel shows). Every point must read those peaks within 0.1 decibels,
    and the meters within 0.5 decibels.

Function
    Starts its own Audio Tap (WBS_PORT 18467, every control port free (the Tap's host/tests/test_tap_ports.py), its
    own shared memory, log, carts, settings and state folders, its own copy of the binary (a rebuild of the Tap during
    the test does not roll it), the install profile "full" (it transmits), WBS_DRY_RUN=1 with WBS_AES67_TTL=0: nothing leaves this computer, the live Tap on :8467
    and its ports are not touched), runs the stages in order,
    prints a table, writes the report (JSON (JavaScript Object Notation) + Markdown, with the commits of the Tap and the XTM checkouts), validates the report against the stages, stops its Tap.

Reads
    ../Ward-Beck-Audio-Tap/target/release/ward-beck-audio-tap (or --tap) and its host/tests/test_tap_ports.py,
    ../XTM.WBSps.ca (for the meters stage)
Writes
    report/self-test.json, report/self-test.md (or --out); a scratch folder in the temporary folder, removed at the end
Status
    Stages 1-6 (WAV → MXL → AES67 → wire → receiver → router) built 2026-12-11; meters stage: tools/meters.mjs.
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
ROOT = HERE.parent  # WBSps.ca: the Tap and the XTM beside this repository
PORT = 18467
BASE = f"http://127.0.0.1:{PORT}"
RATE = 48000
SECONDS = 10
# the test signal: (peak dBFS, hertz) per channel
SIGNAL = [(-20.0, 1000.0), (-14.0, 1000.0)]
TOLERANCE_DECIBELS = 0.1
METER_TOLERANCE_DECIBELS = 0.5


def make_wav(path: Path) -> None:
    """A 24-bit 48 kilohertz stereo WAV: each channel its sine at its peak level."""
    frames = bytearray()
    for frame_index in range(RATE * SECONDS):
        for peak_decibels, frequency_hertz in SIGNAL:
            sample = int(round(10 ** (peak_decibels / 20) * math.sin(2 * math.pi * frequency_hertz * frame_index / RATE) * 8388607))
            frames += struct.pack("<i", sample)[:3]
    with wave.open(str(path), "wb") as wave_file:
        wave_file.setnchannels(len(SIGNAL))
        wave_file.setsampwidth(3)
        wave_file.setframerate(RATE)
        wave_file.writeframes(bytes(frames))


def api(path: str, body=None, timeout=8):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(BASE + path, data=data, method="GET" if body is None else "POST",
                                     headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read() or b"{}")


def wait_for(probe, seconds: float, step=0.5):
    """probe() until it returns something truthy (or the seconds pass): its last value."""
    end = time.time() + seconds
    result = None
    while time.time() < end:
        try:
            result = probe()
        except Exception:  # the Tap still starting
            result = None
        if result:
            return result
        time.sleep(step)
    return result


def peaks_ok(peaks, want=None, tolerance=TOLERANCE_DECIBELS):
    want = want or [peak_decibels for peak_decibels, _ in SIGNAL]
    if not isinstance(peaks, list) or len(peaks) < len(want):
        return False
    return all(abs(peak - wanted) <= tolerance for peak, wanted in zip(peaks, want))


def format_peaks(peaks):
    return " / ".join(f"{peak:.2f}" for peak in peaks) if isinstance(peaks, list) and peaks else "none"


class Run:
    def __init__(self):
        self.stages = []

    def stage(self, key, name, ok, measured, wanted, note=""):
        ok = None if ok is None else bool(ok)
        self.stages.append({"key": key, "name": name, "pass": ok, "measured": measured, "wanted": wanted, "note": note})
        print(f"  {'SKIP' if ok is None else 'PASS' if ok else 'FAIL'}  {name:<34} {measured!s:<28} want {wanted}{('  · ' + note) if note else ''}", flush=True)
        return ok


def flow_peaks(flow):
    levels = api(f"/api/mxl/flow/{flow}/levels")
    return levels.get("peak_db") or []


def tap_port_environment(binary: Path) -> dict:
    """Every control port of the Tap on a free port of its own: the Tap repository's host/tests/test_tap_ports.py.

    Why: on the default ports (Ember+ :9000, NMOS (Networked Media Open Specifications) :9012-:9014, ST 2138 :9015,
    RPC (Remote Procedure Call) :9016, OSC (Open Sound Control) :9017, SNMP (Simple Network Management Protocol)
    UDP (User Datagram Protocol) 1161) the Self-Test's Tap took them first, and the live Tap's control protocols
    stayed off (Tap #69, 2026-12-18)."""
    helper = tap_repository(binary) / "host" / "tests" / "test_tap_ports.py"
    if helper.exists():
        module_specification = importlib.util.spec_from_file_location("test_tap_ports", helper)
        ports_module = importlib.util.module_from_spec(module_specification)
        module_specification.loader.exec_module(ports_module)
        return ports_module.tap_port_env()
    sys.exit(f"no host/tests/test_tap_ports.py in the Tap repo of {binary}: the test Tap would take the live Tap's ports")


def source_commit(folder: Path) -> str:
    """The commit of the git checkout in `folder` ("-dirty": a tracked file differs from it), or "unknown"."""
    try:
        def git(*command):
            return subprocess.run(["git", "-C", str(folder), *command], capture_output=True, text=True, timeout=60, check=True).stdout.strip()
        # an empty folder of a submodule that is not there would answer with the parent repository's commit
        if Path(git("rev-parse", "--show-toplevel")).resolve() != folder.resolve():
            return "unknown"
        return git("rev-parse", "HEAD") + ("-dirty" if git("status", "--porcelain", "--untracked-files=no") else "")
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def tap_repository(binary: Path) -> Path:
    """The Tap checkout of the binary: the one it was built in (target/release), else the one beside this repository."""
    for repository in (binary.resolve().parents[2], ROOT / "Ward-Beck-Audio-Tap"):
        if (repository / "host" / "tests" / "test_tap_ports.py").exists():
            return repository.resolve()
    return binary.resolve().parents[2]


def start_tap(binary: Path, scratch: Path) -> subprocess.Popen:
    environment = dict(os.environ)
    for folder_name in ("shm", "log", "carts", "config", "data", "state"):
        (scratch / folder_name).mkdir(parents=True, exist_ok=True)
    environment.update(tap_port_environment(binary))
    environment.update({
        # The install profile that transmits, asked for by name: the Tap's default is "listen", which refuses the AES67
        # transmitter with 409 (Tap security M1). With WBS_DRY_RUN=1 it still announces no mDNS (multicast Domain Name
        # System) name, and its control ports stay on 127.0.0.1.
        "WBS_PROFILE": "full",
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
    output_file = open(scratch / "tap.out", "w")
    return subprocess.Popen([str(own)], env=environment, stdout=output_file, stderr=subprocess.STDOUT, start_new_session=True)


def run_chain(run: Run, scratch: Path, wav: Path) -> None:
    """Stages 1-6 against the Tap on PORT."""
    # 1 the WAV, in the carts library
    library = wait_for(lambda: api("/api/carts", {"rescan": True}).get("library"), 10)
    names = [entry.get("path", "") for entry in library or []]
    run.stage("wav", "WAV in the carts library", wav.name in names, f"{len(names)} file(s)", wav.name)

    # 2 the player: PL400 1, cart 1, looped, playing → its MXL flow
    api("/api/carts", {"assign": [0, 0], "track": wav.name})
    wait_for(lambda: api("/api/carts")["modules"][0]["carts"][0].get("ready"), 10)
    api("/api/carts", {"loop": [0, 0]})
    cart = api("/api/carts", {"play": [0, 0]})["modules"][0]["carts"][0]
    peaks = wait_for(lambda: (lambda flow_levels: flow_levels if peaks_ok(flow_levels) else None)(flow_peaks("wbs-carts-pl400-1")), 8) or flow_peaks("wbs-carts-pl400-1")
    run.stage("mxl", "PL400 1 · MXL wbs-carts-pl400-1", peaks_ok(peaks), format_peaks(peaks), format_peaks([peak_decibels for peak_decibels, _ in SIGNAL]),
              f"playing={cart.get('playing')} loop={cart.get('loop')}")

    # 3 its AES67 transmitter
    api("/api/aes67", {"flow_id": "wbs-carts-pl400-1", "enabled": True})

    def transmitter_running():
        transmitter = [candidate for candidate in api("/api/aes67")["transmitters"] if candidate["flow_id"] == "wbs-carts-pl400-1"][0]
        return transmitter if transmitter.get("running") and transmitter.get("packets", 0) > 500 else None
    transmitter = wait_for(transmitter_running, 10) or {}
    run.stage("aes67", "AES67 TX PL400 1", bool(transmitter), f"{transmitter.get('packets', 0)} packets",
              "> 500 packets", f"{transmitter.get('multicast_ip')}:{transmitter.get('port')} {transmitter.get('encoding')} {transmitter.get('ptime_ms')} ms")

    # 4 the test point on the wire (it waits for the SAP (Session Announcement Protocol) announcement)
    api("/api/testpoint", {"kind": "aoip", "ref": "PL400 1"})
    test_point = wait_for(lambda: (lambda point: point if point.get("status") == "running" and point.get("packets", 0) > 1000 else None)(api("/api/testpoint").get("point") or {}), 45, 1) or {}
    run.stage("wire", "TEST POINT · AES67 on the wire", bool(test_point) and test_point.get("lost_packets", 1) == 0,
              f"{test_point.get('packets', 0)} packets, {test_point.get('lost_packets', '?')} lost", "> 1000, none lost", test_point.get("source", "") or test_point.get("hint", ""))

    # 5 receiver 1 receives it → MXL wbs-rx1
    api("/api/receiver", {"slot": "rx1", "kind": "aoip", "ref": "PL400 1"})
    peaks = wait_for(lambda: (lambda flow_levels: flow_levels if peaks_ok(flow_levels) else None)(flow_peaks("wbs-rx1")), 45, 1) or flow_peaks("wbs-rx1")
    receiver_point = (api("/api/receiver").get("rx1") or {}).get("point") or {}
    run.stage("rx", "RX 1 · MXL wbs-rx1", peaks_ok(peaks), format_peaks(peaks), format_peaks([peak_decibels for peak_decibels, _ in SIGNAL]),
              f"{receiver_point.get('packets', 0)} packets, {receiver_point.get('lost_packets', '?')} lost")

    # 6 the router: OUT 1 ← receiver 1
    api("/api/router", {"out": 1, "inputs": ["wbs-rx1"]})

    def router_settled():
        output = api("/api/router")["outputs"][0]
        return (output, flow_levels) if peaks_ok(output.get("dbfs")) and peaks_ok(flow_levels := flow_peaks("wbs-router-out-1")) else None
    output, peaks = wait_for(router_settled, 15) or (api("/api/router")["outputs"][0], flow_peaks("wbs-router-out-1"))
    run.stage("router", "ROUTER OUT 1 · MXL wbs-router-out-1", peaks_ok(output.get("dbfs")) and peaks_ok(peaks),
              f"{format_peaks(output.get('dbfs'))} (flow {format_peaks(peaks)})", format_peaks([peak_decibels for peak_decibels, _ in SIGNAL]), output.get("error") or "")


CBC_DOMAIN = Path("/dev/shm/mxl/domain_1")


def run_cbc(run: Run, scratch: Path) -> dict:
    """The CBC test set's audio: its flow, both MXL readers, the router. Skipped (said so) when the stack is down."""
    try:
        status = api("/api/cbc/status")
    except Exception:
        status = {}
    flow = (status.get("flows") or {}).get("audio1")
    if not (status.get("online") and status.get("running") and flow and (CBC_DOMAIN / f"{flow}.mxl-flow").exists()):
        run.stage("cbc", "CBC test set · Test-Audio-1", None, "not running", "the CBC MXL stack up",
                  "skipped: start it from /CBC (POWER) to include it")
        return {}
    # a read-only view of its domain beside the Self-Test's own (never the live Tap's base)
    link = scratch / "shm" / CBC_DOMAIN.name
    if not link.exists():
        link.symlink_to(CBC_DOMAIN)
    level = float(status.get("level_db", -20.0))
    want = [level, level]
    peaks = wait_for(lambda: (lambda flow_levels: flow_levels if peaks_ok(flow_levels, want) else None)(flow_peaks(flow)), 15) or flow_peaks(flow)
    run.stage("cbc", "CBC test set · Test-Audio-1", peaks_ok(peaks, want), format_peaks(peaks), format_peaks(want), f"{status.get('audio_pattern')} · {flow}")
    # Asked until both readers open the flow. Why: the domain was linked in just now, and a process of the Tap that has not
    # looked for this flow yet keeps its list of domains for 1 second. A sample that differs is not asked again.
    def compare():
        return api(f"/api/mxlsdk/compare?flow={flow}&count=4800")

    def opened():
        answer = compare()
        return None if answer.get("error") else answer
    comparison = wait_for(opened, 10) or compare()
    run.stage("cbc_sdk", "CBC · WBS reader = MXL SDK reader", bool(comparison.get("match")) and comparison.get("samples", 0) > 0,
              f"{comparison.get('equal', 0)}/{comparison.get('samples', 0)} equal, max diff {comparison.get('max_diff')}", "every sample equal",
              comparison.get("error", "") or f"in play {comparison.get('in_play')}")
    api("/api/router", {"out": 2, "inputs": [flow]})
    output = wait_for(lambda: (lambda candidate: candidate if peaks_ok(candidate.get("dbfs"), want) else None)(api("/api/router")["outputs"][1]), 15) or api("/api/router")["outputs"][1]
    run.stage("cbc_router", "CBC · ROUTER OUT 2", peaks_ok(output.get("dbfs"), want), format_peaks(output.get("dbfs")), format_peaks(want), output.get("error") or "")
    return {"flow": "wbs-router-out-2", "want": want}


def run_meters(run: Run, scratch: Path, key="meters", name="XTM meters · ROUTER OUT 1", flow="wbs-router-out-1", want=None, reuse=False) -> None:
    """The XTM's meters, headless, on a flow (tools/meters.mjs)."""
    want = want or [peak_decibels for peak_decibels, _ in SIGNAL]
    script = HERE / "tools" / "meters.mjs"
    xtm = ROOT / "XTM.WBSps.ca"
    completed = subprocess.run(["node", str(script), "--xtm", str(xtm), "--port", str(PORT), "--flow", flow,
                                "--scratch", str(scratch / "meters")] + (["--reuse-build"] if reuse else []), capture_output=True, text=True, timeout=600)
    line = next((output_line for output_line in completed.stdout.splitlines() if output_line.startswith("meters: ")), "")
    try:
        got = json.loads(line[len("meters: "):]) if line else {}
    except ValueError:
        got = {}
    peaks = got.get("peak_db") or []
    note = got.get("note") or (completed.stderr.strip().splitlines() or [""])[-1][:160]
    # VU (Volume Unit) and RMS (Root Mean Square) are judged too (XTM#77): 0 VU = -18 dBFS, so a sine reads its
    # peak + 18 VU and its peak - 3.01 decibels RMS, on the WASM (WebAssembly) path and on the JavaScript path
    want_vu, want_rms = [wanted + 18 for wanted in want], [wanted - 3.01 for wanted in want]
    javascript_path = got.get("js") or {}
    ok_vu = peaks_ok(got.get("vu_db"), want_vu, tolerance=METER_TOLERANCE_DECIBELS) and (not javascript_path.get("vu_db") or peaks_ok(javascript_path["vu_db"], want_vu, tolerance=METER_TOLERANCE_DECIBELS))
    ok_rms = peaks_ok(got.get("rms_db"), want_rms, tolerance=METER_TOLERANCE_DECIBELS) and (not javascript_path.get("rms_db") or peaks_ok(javascript_path["rms_db"], want_rms, tolerance=METER_TOLERANCE_DECIBELS))
    if got.get("vu_db"):
        note = (note + " · " if note else "") + (f"VU {format_peaks(got.get('vu_db'))} (want {format_peaks(want_vu)}), "
                                                 f"RMS {format_peaks(got.get('rms_db'))} (want {format_peaks(want_rms)})"
                                                 + (f", JS path VU {format_peaks(javascript_path.get('vu_db'))} RMS {format_peaks(javascript_path.get('rms_db'))}" if javascript_path.get("vu_db") else ""))
    run.stage(key, name, peaks_ok(peaks, want, tolerance=METER_TOLERANCE_DECIBELS) and ok_vu and ok_rms, format_peaks(peaks), f"{format_peaks(want)} ± {METER_TOLERANCE_DECIBELS}", note)


def validate_report(report: dict) -> list:
    """The report checks out: every stage there once, in order, its verdict what its numbers say, the verdict the
    stages'. Returns the problems (none: valid)."""
    problems = []
    keys = [stage["key"] for stage in report["stages"]]
    want = ["wav", "mxl", "aes67", "wire", "rx", "router"]
    if "cbc" in keys:
        cbc_ran = next(stage for stage in report["stages"] if stage["key"] == "cbc")["pass"] is not None
        want += ["cbc"] + (["cbc_sdk", "cbc_router"] if cbc_ran else [])
    if report.get("meters"):
        want += ["meters"] + (["cbc_meters"] if "cbc_router" in keys else [])
    if keys != want:
        problems.append(f"stages {keys}, want {want}")
    for stage in report["stages"]:
        if stage["key"] in ("mxl", "rx") and stage["pass"] != peaks_ok([float(reading) for reading in stage["measured"].split(" / ")] if stage["measured"] != "none" else []):
            problems.append(f"{stage['key']}: pass={stage['pass']} does not match its measured {stage['measured']}")
    if report["verdict"] != ("PASS" if report["stages"] and all(stage["pass"] is not False for stage in report["stages"]) else "FAIL"):
        problems.append("the verdict does not follow the stages")
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--tap", type=Path, default=ROOT / "Ward-Beck-Audio-Tap" / "target" / "release" / "ward-beck-audio-tap")
    parser.add_argument("--out", type=Path, default=HERE / "report")
    parser.add_argument("--no-meters", action="store_true")
    parser.add_argument("--keep", action="store_true")
    parser.add_argument("--no-cbc", action="store_true", help="leave the CBC test set out")
    parser.add_argument("--dry-run", action="store_true")
    arguments = parser.parse_args()
    if arguments.dry_run:
        print(f"would start {arguments.tap} on :{PORT} (dry run, AES67 TTL 0), play a {SECONDS} s WAV {SIGNAL} through "
              f"PL400 → AES67 → test point → RX 1 → ROUTER OUT 1{'' if arguments.no_meters else ' → XTM meters'}, report to {arguments.out}")
        return 0
    if not arguments.tap.exists():
        print(f"no Tap build at {arguments.tap}: cargo build --release in Ward-Beck-Audio-Tap", file=sys.stderr)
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
    tap = start_tap(arguments.tap, scratch)
    run = Run()
    # read before the stages run: what is checked out now is what the Tap was built from, and what the meters build
    commits = {"tap": source_commit(tap_repository(arguments.tap)),
               "xtm": None if arguments.no_meters else source_commit(ROOT / "XTM.WBSps.ca")}
    started = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    print(f"Self-Test: {wav.name} ({SECONDS} s, 1 kHz, L {SIGNAL[0][0]} R {SIGNAL[1][0]} dBFS) through the chain, Tap :{PORT}")
    try:
        if not wait_for(lambda: api("/api/status", timeout=2), 30):
            run.stage("wav", "Tap answering", False, "no answer", f":{PORT}")
        else:
            run_chain(run, scratch, wav)
            cbc = {} if arguments.no_cbc else run_cbc(run, scratch)
            if not arguments.no_meters:
                run_meters(run, scratch)
                if cbc:
                    run_meters(run, scratch, "cbc_meters", "XTM meters · CBC on ROUTER OUT 2", cbc["flow"], cbc["want"], reuse=True)
    finally:
        if not arguments.keep:
            os.killpg(tap.pid, signal.SIGINT)
            try:
                tap.wait(10)
            except subprocess.TimeoutExpired:
                os.killpg(tap.pid, signal.SIGKILL)
    report = {
        "test": "Self-Test", "started": started, "tap": str(arguments.tap), "commits": commits, "signal": [{"peak_dbfs": peak_decibels, "hz": frequency_hertz} for peak_decibels, frequency_hertz in SIGNAL],
        "tolerance_db": TOLERANCE_DECIBELS, "meters": not arguments.no_meters, "stages": run.stages,
        "verdict": "PASS" if run.stages and all(stage["pass"] is not False for stage in run.stages) else "FAIL",
    }
    problems = validate_report(report)
    report["report_valid"] = not problems
    report["report_problems"] = problems
    if problems:
        report["verdict"] = "FAIL"
    arguments.out.mkdir(parents=True, exist_ok=True)
    (arguments.out / "self-test.json").write_text(json.dumps(report, indent=2) + "\n")
    tested = f"Tap commit {commits['tap']}" + (f" · XTM commit {commits['xtm']}" if commits["xtm"] else "")
    markdown = [f"# Self-Test {report['verdict']}", "", f"{started} · signal 1 kHz L {SIGNAL[0][0]} / R {SIGNAL[1][0]} dBFS", "", tested, "",
          "| Stage | Result | Measured | Wanted | Note |", "|---|---|---|---|---|"]
    markdown += [f"| {stage['name']} | {'SKIP' if stage['pass'] is None else 'PASS' if stage['pass'] else 'FAIL'} | {stage['measured']} | {stage['wanted']} | {stage['note']} |" for stage in run.stages]
    markdown += ["", f"Report valid: {'yes' if not problems else 'no: ' + '; '.join(problems)}", ""]
    (arguments.out / "self-test.md").write_text("\n".join(markdown))
    print(f"Self-Test {report['verdict']} · report {arguments.out / 'self-test.md'}" + (f" · report problems: {problems}" if problems else ""))
    if arguments.keep:
        print(f"Tap left running on :{PORT} (pid {tap.pid}), scratch {scratch}")
    else:
        shutil.rmtree(scratch, ignore_errors=True)
    return 0 if report["verdict"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
