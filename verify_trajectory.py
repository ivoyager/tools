#!/usr/bin/env python3
# verify_trajectory.py
# This file is part of I, Voyager
# https://ivoyager.dev
# *****************************************************************************
# Copyright 2019-2026 Charlie Whitfield
# I, Voyager is a registered trademark of Charlie Whitfield in the US
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
# *****************************************************************************
"""In-sim verification for a generated spacecraft trajectory (companion to
horizons_trajectory.py).

Launches the Planetarium, then via the Assistant TCP server confirms that the
craft loaded and that its patched-conic trajectory swaps to the correct
gravitational primary in each segment. Expected primaries and sample epochs are
read from the same hand-maintained config used to generate the data, so the two
stay in lock-step.

Checks per craft:
  1. The SPACECRAFT_<NAME> body exists; retired placeholder rows are gone.
  2. At each segment's sample epoch, set_time then read the body's parent ->
     must equal the segment's configured primary (the runtime segment swap).
  3. get_body_position at each sample epoch is finite, and heliocentric-cruise
     distances dwarf planet-flyby distances (scale-free geometry sanity).
  4. No errors/leaks in the Godot console at quit.

Usage (run from the project directory; refresh table imports first, since headless
runs use cached table data):
    <godot-console> --path . --import --headless
    python addons/tools/verify_trajectory.py voyager_1 --launch
"""

import argparse
import math
import sys
import time as time_module

from horizons_trajectory import CRAFT, CENTER_BODY, PROJECT_DIR, date_to_jd, jd_to_sim_seconds

# Reuse the assistant plugin's launcher + TCP client (its tools dir isn't a package).
ASSISTANT_TOOLS = (PROJECT_DIR / "addons" / "ivoyager_assistant" / "tools")
sys.path.insert(0, str(ASSISTANT_TOOLS))
from assistant_client import DEFAULT_PORT, AssistantClient, GodotLauncher  # noqa: E402
from godot_executable import find_godot_executable                # noqa: E402

CONSOLE_ERROR_MARKERS = ("SCRIPT ERROR", "ERROR:", "Assertion failed",
                         "Trajectory segment", "not found in IVBody.bodies")


def is_fix_gaps_cruise(entry):
    """A heliocentric cruise the engine re-fits at runtime to close its joins. Only boundaries
    adjacent to one are continuity-enforced; planet-centric visual_orbit snapshots, which jump
    between independent orbits, are reported for information only."""
    return entry[1] == "@10"


def checkpoints(craft_name):
    """(sample_seconds, expected_parent, label) per segment, from the config."""
    points = []
    for entry in CRAFT[craft_name]["segments"]:
        suffix, center, _begin, _end, sample = entry[:5]
        seconds = jd_to_sim_seconds(date_to_jd(sample))
        points.append((seconds, CENTER_BODY[center], suffix))
    return points


def wait_until_ready(client, attempts=240):
    for _ in range(attempts):
        if client.result("get_project_info").get("ready"):
            return True
        time_module.sleep(1.0)
    return False


def body_address(body):
    return {"class": "IVBody", "name": body}


def position_km(client, body, seconds, km):
    """[body]'s parent-relative position at [seconds] in km, or None on failure."""
    response = client.call("call", {"object": body_address(body),
                                    "method": "get_position_vector", "args": {"time": seconds}})
    position = response.get("result")
    if not position:
        return None
    return [component / km for component in position]


def vector_length(vec):
    return math.sqrt(sum(component * component for component in vec))


def vector_sub(a, b):
    return [a[i] - b[i] for i in range(3)]


def heliocentric(client, body, seconds, parent, km):
    """Spacecraft heliocentric position (km) at [seconds], using whichever segment is
    active there (parent-relative position + the parent's heliocentric position).
    Returns None on query failure."""
    sc = position_km(client, body, seconds, km)
    if not sc:
        return None
    if parent == "STAR_SUN":
        return sc
    planet = position_km(client, parent, seconds, km)
    if not planet:
        return None
    return [sc[i] + planet[i] for i in range(3)]


def main():
    parser = argparse.ArgumentParser(description="Verify a spacecraft trajectory in-sim")
    parser.add_argument("craft", nargs="?", default="voyager_1")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=None,
                        help="Assistant port (default: %d, or a free one with --launch)"
                             % DEFAULT_PORT)
    parser.add_argument("--launch", action="store_true")
    parser.add_argument("--godot", default=None)
    parser.add_argument("--project", default=".")
    args = parser.parse_args()
    if args.craft not in CRAFT:
        sys.exit(f"Unknown craft '{args.craft}'. Known: {', '.join(CRAFT)}")

    # Body name comes from the config's spacecraft entity (with the table's SPACECRAFT_
    # prefix), not the CLI key -- they differ when the craft key isn't the entity name
    # (e.g. craft 'juno' -> entity 'JUNO' -> body 'SPACECRAFT_JUNO').
    spacecraft_config = CRAFT[args.craft].get("spacecraft_row")
    entity = spacecraft_config["name"] if spacecraft_config else args.craft.upper()
    body = "SPACECRAFT_" + entity
    points = checkpoints(args.craft)
    failures = []

    launcher = None
    if args.launch:
        godot = args.godot or find_godot_executable(args.project, on_message=print)
        if not godot:
            sys.exit("No Godot console executable found; use --godot PATH")
        print(f"Launching: {godot} --path {args.project}")
        launcher = GodotLauncher(godot, args.project, port=args.port or 0)
        launcher.start()

    port = launcher.port if launcher else args.port or DEFAULT_PORT
    client = AssistantClient(host=args.host, port=port)
    try:
        print(f"Connecting to {args.host}:{port}...")
        client.connect()
        if launcher:
            launcher.check_instance(client)
        if not wait_until_ready(client):
            failures.append("simulator never reached ready state")
            raise RuntimeError("not ready")

        described = client.describe(widgets=False, actions=False)
        timekeeper = described["objects"].get("Timekeeper")
        can_set_time = timekeeper is not None and "set_time" not in timekeeper.get(
            "unavailable", [])
        km = client.get("IVUnits", "KM")["KM"] # sim units per km

        spacecraft_flag = described["enums"]["IVBody.BodyFlags"]["BODYFLAGS_SPACECRAFT"]
        bodies = [i["name"] for i in described["classes"].get("IVBody", {}).get("instances", [])]
        responses = client.batch([("get", {"object": body_address(name), "properties": "flags"})
                                  for name in bodies])
        names = [name for name, response in zip(bodies, responses)
                 if AssistantClient.check(response)["flags"] & spacecraft_flag]
        print(f"spacecraft bodies: {names}")
        if body not in names:
            failures.append(f"{body} not present in spacecraft list")
        for retired in ("SPACECRAFT_TEST_PROBE_EARTH_MOON", "SPACECRAFT_TEST_PROBE_INTERPLANETARY"):
            if retired in names:
                failures.append(f"retired placeholder {retired} still present")

        if "error" in client.call("get", {"object": body_address(body), "properties": "parent"}):
            failures.append(f"no IVBody {body}")

        print(f"\n{'segment':<12} {'expected parent':<16} {'set_time parent':<16} "
              f"{'|pos| (km)':>14}  result")
        print("-" * 72)
        distances = {}
        for seconds, expected_parent, label in points:
            # Geometry at the explicit sample epoch (correct per-segment evaluation).
            position = position_km(client, body, seconds, km)
            length = vector_length(position) if position else float("nan")
            distances[label] = length

            # Runtime parent swap: move the clock there, let a frame run, read parent.
            swap_parent = "n/a"
            if can_set_time:
                client.invoke("Timekeeper", "set_time", new_time=seconds)
                time_module.sleep(0.1)  # let a frame run so _process can swap
                parent = client.get(body_address(body), "parent")["parent"]
                swap_parent = parent["name"] if parent else "?"

            ok = (math.isfinite(length) and length > 0.0
                  and (not can_set_time or swap_parent == expected_parent))
            if not ok:
                failures.append(f"{label}: parent {swap_parent} (expected {expected_parent}), "
                                f"|pos|={length}")
            print(f"{label:<12} {expected_parent:<16} {swap_parent:<16} "
                  f"{length:>14.3e}  {'PASS' if ok else 'FAIL'}")

        # Scale-free sanity: cruise (heliocentric) distances should dwarf flyby
        # (planet-relative) distances. Compare the smallest cruise leg to the
        # largest flyby leg.
        cruise = [distances[c] for _, parent, c in points if parent == "STAR_SUN"]
        flyby = [distances[c] for _, parent, c in points if parent != "STAR_SUN"]
        if cruise and flyby and min(cruise) <= max(flyby) * 10.0:
            failures.append(f"geometry: cruise distances ({min(cruise):.2e}) not >> "
                            f"flyby distances ({max(flyby):.2e})")

        # Continuity: at each interior boundary the heliocentric position from the
        # two adjacent segments must coincide. Sample 1 s inside each side; a torn
        # join reads ~1e6 km, a connected one ~1e2 km (the float32 path floor).
        # Only joins adjacent to a fix_gaps cruise are ENFORCED -- that is where the
        # engine re-fits to close the gap (including a run of consecutive cruises, each
        # re-anchored to its predecessor's fixed end). A visual_orbit snapshot-to-snapshot
        # boundary is open by design and reported for information only (it jumps by an
        # orbit's worth of km).
        segments = CRAFT[args.craft]["segments"]
        print(f"\n{'boundary':<34}{'gap (km)':>13}  result")
        print("-" * 56)
        for k in range(len(segments) - 1):
            t_boundary = jd_to_sim_seconds(date_to_jd(segments[k][3]))
            before = heliocentric(client, body, t_boundary - 1.0, CENTER_BODY[segments[k][1]], km)
            after = heliocentric(client, body, t_boundary + 1.0, CENTER_BODY[segments[k + 1][1]],
                                 km)
            label = f"{segments[k][0]} -> {segments[k + 1][0]}"
            enforced = is_fix_gaps_cruise(segments[k]) or is_fix_gaps_cruise(segments[k + 1])
            if before is None or after is None:
                if enforced:
                    failures.append(f"continuity {label}: query failed")
                print(f"{label:<34}{'n/a':>13}  {'FAIL' if enforced else 'info'} (query failed)")
                continue
            gap = vector_length(vector_sub(after, before))
            if not enforced:
                print(f"{label:<34}{gap:>13.3e}  info (open join)")
                continue
            ok = gap < 1.0e4
            if not ok:
                failures.append(f"continuity {label}: gap {gap:.3e} km")
            print(f"{label:<34}{gap:>13.3e}  {'PASS' if ok else 'FAIL'}")

    except Exception as exc:
        failures.append(f"exception: {exc}")
    finally:
        try:
            client.call("quit", {"force": True})
        except Exception:
            pass
        client.close()
        if launcher:
            launcher.shutdown_and_report()
            captured = getattr(launcher, "_captured", [])
            error_lines = [line.rstrip() for line in captured
                           if any(marker in line for marker in CONSOLE_ERROR_MARKERS)]
            if error_lines:
                print("\n--- console error lines ---")
                for line in error_lines[:20]:
                    print(line)
            output = "\n".join(captured)
            for marker in CONSOLE_ERROR_MARKERS:
                if marker in output:
                    failures.append(f"console contains '{marker}'")
            if getattr(launcher, "leaks", None):
                failures.append("Godot reported leaks at exit")

    if failures:
        print(f"\n{len(failures)} FAILURE(S):")
        for failure in failures:
            print(f"  - {failure}")
        sys.exit(1)
    print(f"\n{body}: trajectory verified — all segments swap to the correct primary.")
    sys.exit(0)


if __name__ == "__main__":
    main()
