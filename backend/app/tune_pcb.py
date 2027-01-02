"""Self-tuning PCB layout: search the router's and placer's judgement-call knobs (pcb.TUNE) on real boards.

Each setting is scored by laying out every training board and adding up one number per board (lower is better):
incomplete connections and DRC errors dominate, then tracks under parts, then vias, track length, board area,
bottom-layer track, ground-plane cuts and time. The search is evolutionary: start from the current knobs, mutate the
best few, keep what scores better. Boards the search never sees (the hold-out set) decide whether the winner is
adopted, so it cannot just memorise the training boards.

    python backend/app/tune_pcb.py BOARD_DIR [--minutes 90] [--workers 2] [--adopt]

BOARD_DIR holds .kicad_sch files (the eval writes them to backend/eval/results/schematics); the repo examples are
added. Results: backend/app/tune_runs/<time>/log.jsonl and summary.md; with --adopt and a hold-out win, the knobs
are written to backend/app/pcb_tuned.json, which pcb.py loads at start.
"""

import argparse
import glob
import json
import math
import multiprocessing as mp
import os
import random
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

# search range of every knob (low, high); mutations stay inside
RANGES = {
    "via_mm": (0.8, 5.0),
    "diag": (1.0, 1.6),
    "wrong_dir": (1.0, 2.5),
    "ripup_penalty": (2.0, 15.0),
    "part_gap": (0.4, 1.6),
    "ic_gap": (1.5, 4.5),
    "bottom_cost": (1.5, 5.0),
    "tight_xtal": (0.1, 0.8),
    "supply_bottom": (1.0, 5.0),
}
ROUTE_TIME = 12.0          # the public site's routing budget for auto layers: tune for what visitors get


def board_score(res, seconds):
    """One number for one laid-out board: lower is better. Also returns the parts, for the report."""
    st = res["stats"]
    si = st.get("signal_integrity") or {}
    bw, bh = st["board_mm"]
    under = len(__import__("pcb").tracks_under_parts(res))
    parts = {
        "unrouted": 1000 * (st["connections"] - st["routed"]),
        "drc": 500 * st["drc_violations"],
        "under_parts": 15 * under,
        "vias": 1.5 * st["vias"],
        "length": 0.15 * st["track_length_mm"],
        "area": 0.03 * bw * bh,
        "bottom": 0.5 * si.get("bottom_track_mm", 0),
        "plane_cuts": 3 * si.get("plane_cut_crossings", 0),
        "time": 0.3 * seconds,
    }
    return sum(parts.values()), parts, under


def _run_board(job):
    """Worker: lay out one board with the given knobs; returns (name, score, parts, raw)."""
    path, knobs = job
    import pcb
    import pcb_service as ps
    from footprints import FootprintLibrary
    pcb.TUNE.update(knobs)
    name = os.path.basename(path).split("__")[0].replace("schematic.kicad_sch", "")
    if name == "":
        name = os.path.basename(os.path.dirname(path))
    try:
        nl = ps.netlist_from_schematic(path, use_kicad_cli=False)
        t = time.monotonic()
        with tempfile.TemporaryDirectory() as tmp:
            res = pcb.generate_pcb(nl, os.path.join(tmp, "b.kicad_pcb"), name, fplib=FootprintLibrary(),
                                   rules=pcb.Rules(route_time_s=ROUTE_TIME))
        sec = time.monotonic() - t
        score, parts, under = board_score(res, sec)
        st = res["stats"]
        raw = dict(routed=st["routed"], conn=st["connections"], drc=st["drc_violations"], under=under,
                   vias=st["vias"], mm=st["board_mm"], length=st["track_length_mm"], top=st.get("top_only"),
                   s=round(sec, 1))
        return name, score, parts, raw
    except Exception as e:                       # a board that cannot be laid out at all
        return name, 5000.0, {"failed": 5000.0}, {"error": str(e)[:120]}


def evaluate(pool, boards, knobs):
    rows = pool.map(_run_board, [(b, knobs) for b in boards])
    return sum(r[1] for r in rows), rows


def mutate(knobs, rng, strength):
    """Change 1-3 knobs by a random factor (log-scale), clamped to their range."""
    out = dict(knobs)
    for k in rng.sample(sorted(RANGES), rng.randint(1, 3)):
        lo, hi = RANGES[k]
        v = out[k] * math.exp(rng.gauss(0, strength))
        out[k] = round(min(hi, max(lo, v)), 3)
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("board_dir")
    ap.add_argument("--minutes", type=float, default=90)
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--adopt", action="store_true", help="write pcb_tuned.json if the winner beats the current "
                                                          "knobs on the hold-out boards")
    ap.add_argument("--seed", type=int, default=1)
    a = ap.parse_args()

    import pcb
    boards = sorted(glob.glob(os.path.join(a.board_dir, "*.kicad_sch")))
    if not os.environ.get("CP_TUNE_NO_EXAMPLES"):
        boards += sorted(glob.glob(os.path.join(HERE, "..", "..", "examples", "*", "schematic.kicad_sch")))
    rng = random.Random(a.seed)
    shuffled = boards[:]
    rng.shuffle(shuffled)
    hold = sorted(shuffled[: max(3, len(boards) // 3)])
    train = sorted(set(boards) - set(hold))

    out = os.path.join(HERE, "tune_runs", time.strftime("%Y%m%d-%H%M%S"))
    os.makedirs(out, exist_ok=True)
    log = open(os.path.join(out, "log.jsonl"), "w")
    start = time.monotonic()
    end = start + a.minutes * 60
    print(f"{len(train)} training boards, {len(hold)} hold-out boards, {a.minutes:.0f} min, {a.workers} workers")

    with mp.get_context("spawn").Pool(a.workers) as pool:
        base = dict(pcb.TUNE)
        base_score, base_rows = evaluate(pool, train, base)
        print(f"[0] current knobs: {base_score:.0f}", flush=True)
        log.write(json.dumps({"i": 0, "knobs": base, "score": base_score,
                              "boards": {r[0]: r[3] for r in base_rows}}) + "\n")
        elite = [(base_score, base)]
        i = 0
        while time.monotonic() < end:
            i += 1
            strength = 0.35 if i < 6 else 0.2
            parent = elite[0][1] if rng.random() < 0.7 or len(elite) == 1 else rng.choice(elite)[1]
            cand = mutate(parent, rng, strength)
            score, rows = evaluate(pool, train, cand)
            better = score < elite[0][0]
            elite = sorted(elite + [(score, cand)], key=lambda e: e[0])[:4]
            log.write(json.dumps({"i": i, "knobs": cand, "score": score,
                                  "boards": {r[0]: r[3] for r in rows}}) + "\n")
            log.flush()
            print(f"[{i}] {score:.0f} {'NEW BEST ' if better else ''}{cand}", flush=True)

        best_score, best = elite[0]
        print(f"\nbest on training: {best_score:.0f} (current knobs {base_score:.0f}); checking hold-out boards")
        # layouts vary a little from run to run (time budgets), and on a hard board that can flip a whole board
        # between complete and incomplete: judge on the sum of two runs each, interleaved
        h_base, hb_rows = evaluate(pool, hold, base)
        h_best, hn_rows = evaluate(pool, hold, best)
        h_base += evaluate(pool, hold, base)[0]
        h_best += evaluate(pool, hold, best)[0]

    won = h_best < h_base and best != base
    summary = [f"# PCB self-tuning run {os.path.basename(out)}", "",
               f"{len(train)} training boards, {len(hold)} hold-out boards, {i} settings tried, "
               f"{(time.monotonic() - start) / 60:.0f} min. Score: lower is better.", "",
               "| | training | hold-out (never seen by the search) |", "| --- | --- | --- |",
               f"| current knobs | {base_score:.0f} | {h_base:.0f} |",
               f"| best found | {best_score:.0f} | {h_best:.0f} |", "",
               "Hold-out scores are the sum of two runs (layouts vary a little from run to run).", "",
               f"**{'Adopted' if won and a.adopt else 'Better on hold-out' if won else 'Not adopted'}**"
               f"{'' if won else ': the winner did not beat the current knobs on boards it had not seen.'}", "",
               "## Knobs", "", "| knob | current | best |", "| --- | --- | --- |"]
    summary += [f"| {k} | {base[k]} | {best[k]} |" for k in sorted(RANGES)]
    summary += ["", "## Hold-out boards", "", "| board | current: routed, under parts, vias, mm | best |",
                "| --- | --- | --- |"]
    fmt = lambda r: r.get("error") or f"{r['routed']}/{r['conn']}, {r['under']}, {r['vias']}, {r['mm'][0]}x{r['mm'][1]}"  # noqa: E731
    for (n, _, _, rb), (_, _, _, rn) in zip(hb_rows, hn_rows):
        summary.append(f"| {n} | {fmt(rb)} | {fmt(rn)} |")
    open(os.path.join(out, "summary.md"), "w").write("\n".join(summary) + "\n")
    print("\n".join(summary))
    if won and a.adopt:
        with open(os.path.join(HERE, "pcb_tuned.json"), "w", encoding="utf-8") as f:
            json.dump({"knobs": best, "train_score": best_score, "holdout_score": h_best,
                       "holdout_before": h_base, "run": os.path.basename(out),
                       "boards": len(boards)}, f, indent=2)
        print("wrote pcb_tuned.json")


if __name__ == "__main__":
    main()
