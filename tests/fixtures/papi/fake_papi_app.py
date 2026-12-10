#!/usr/bin/env python3
"""Fake PAPI application used by the end-to-end tests (no PAPI needed).

Behaves like a Kokkos/PAPI-HL run: reads PAPI_EVENTS and PAPI_OUTPUT_DIRECTORY
from the environment and writes <dir>/papi_hl_output/rank_<i>.json.

Every event of every region instance is set to --value, so totals are
predictable. Modes:
  default  region "TimeLoop" repeated --iters times, one thread, per rank
  hl       "TimeLoop" with a nested child "Solve" (parent_region_id = the
           parent's rid), written by two threads ("0" and "1")
--drop EVENT (repeatable) leaves EVENT out of the files, like PAPI-HL does
with an event it cannot add.
"""
import argparse
import json
import os
from pathlib import Path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ranks", type=int, default=1)
    ap.add_argument("--iters", type=int, default=1)
    ap.add_argument("--value", type=int, default=1)
    ap.add_argument("--mode", choices=["default", "hl"], default="default")
    ap.add_argument("--drop", action="append", default=[])
    a = ap.parse_args()

    events = [e for e in os.environ["PAPI_EVENTS"].split(",") if e and e not in a.drop]
    out = Path(os.environ["PAPI_OUTPUT_DIRECTORY"]) / "papi_hl_output"
    out.mkdir(parents=True, exist_ok=True)

    def entry(name, parent):
        return {"name": name, "parent_region_id": parent,
                **{e: str(a.value) for e in events}}

    for rank in range(a.ranks):
        threads = {}
        for tid in (("0", "1") if a.mode == "hl" else ("0",)):
            regions, rid = {}, 0
            for _ in range(a.iters):
                parent_rid = str(rid)
                regions[parent_rid] = entry("TimeLoop", "-1")
                rid += 1
                if a.mode == "hl":
                    regions[str(rid)] = entry("Solve", parent_rid)
                    rid += 1
            threads[tid] = {"regions": regions}
        (out / f"rank_{rank}.json").write_text(
            json.dumps({"papi_version": "7.0.0", "threads": threads}))


if __name__ == "__main__":
    main()
