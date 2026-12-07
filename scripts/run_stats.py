# Run statistics: one row per solved scenario in a shared Excel workbook.
#
# Used in two ways:
#   1. As the script of the Snakemake rule `run_stats` (runs after each solve): collects
#      model size, solve time, cores, peak RAM per step and machine, writes them to
#      <results>/outputs/run_stats.json and appends one row to STATS_XLSX.
#   2. From the command line, to add rows for runs that were solved before this existed:
#          python scripts/run_stats.py backfill <repo_dir> [<repo_dir> ...]
#
# The rule must never break a model run: every failure ends in a (partial) row.

import datetime as dt
import glob
import json
import os
import re
import socket
import subprocess
import sys
import time

STATS_XLSX = "/beegfs/scratch/agma/pypsa_run_statistics.xlsx"

COLUMNS = [
    "run_finished", "repo", "working_folder", "scenario", "options",
    "regions_buses", "simulation_years", "investment_periods", "snapshots", "unit_commitment",
    "generators", "links", "storage_units",
    "model_rows", "model_cols", "model_nonzeros",
    "solver", "threads_used", "barrier_iterations", "solve_time_s", "solve_time_h", "objective",
    "build_wall_s", "build_peak_ram_gb", "solve_rule_wall_s", "solve_rule_peak_ram_gb",
    "job_peak_ram_gb", "solves_in_same_job",
    "node", "cpu_model", "node_cores", "cores_allocated", "mem_requested_gb",
    "slurm_job_id", "job_elapsed", "git_commit", "source", "log_file", "note",
]
KEY = ("repo", "working_folder", "scenario", "options", "run_finished")
BUILD_RULES = ("build_topology", "base_network", "add_electricity")
SOLVE_RULE = "prepare_and_solve_network"

TS = r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)"
RE_INFO = re.compile(r"^(?:INFO|WARNING|ERROR):\s*" + TS + r":\s?(.*)$")
RE_OPT = re.compile(r"Optimize a model with (\d+) rows, (\d+) columns and (\d+) nonzeros")
RE_THREADS = re.compile(r"Thread count: (\d+) physical cores, (\d+) logical processors, using up to (\d+) threads")
RE_CPU = re.compile(r"CPU model: (.*?)(?:, instruction set.*)?$")
RE_VERSION = re.compile(r"Gurobi Optimizer version (\S+)")
RE_BARRIER = re.compile(r"Barrier solved model in (\d+) iterations and ([\d.]+) seconds")
RE_OBJ = re.compile(r"Optimal objective\s+([-+\d.eE]+)")
RE_EXPORT = re.compile(r"saved to '?(?:\S*/)?results/([^/]+)/([^/]+)/([^/]+)/networks/solved\.nc")


def _ts(s):
    return dt.datetime.strptime(s, "%Y-%m-%d %H:%M:%S")


def parse_log(text):
    """Return one dict per finished Gurobi solve found in a Snakemake/Slurm log.

    Several solves may run at once and interleave their lines, so lines are matched by
    time: an "Optimize a model" line belongs to the "Barrier solved" line whose reported
    run time ends where its own time stamp says, and the solved network exported next
    names the scenario.
    """
    starts, ends, exports = [], [], []
    threads = cpu = version = None
    last_end = None
    for line in text.splitlines():
        m = RE_INFO.match(line.rstrip("\r"))
        if not m:
            continue
        t, msg = _ts(m.group(1)), m.group(2)
        if (x := RE_THREADS.search(msg)):
            threads = (int(x.group(1)), int(x.group(3)))
        elif (x := RE_CPU.search(msg)):
            cpu = x.group(1).strip()
        elif (x := RE_VERSION.search(msg)):
            version = x.group(1)
        elif (x := RE_OPT.search(msg)):
            starts.append(dict(t=t, rows=int(x.group(1)), cols=int(x.group(2)), nnz=int(x.group(3)),
                               threads=threads, cpu=cpu, version=version, used=False))
        elif (x := RE_BARRIER.search(msg)):
            last_end = dict(t=t, iters=int(x.group(1)), secs=float(x.group(2)), obj=None)
            ends.append(last_end)
        elif (x := RE_OBJ.search(msg)) and last_end is not None and last_end["obj"] is None:
            last_end["obj"] = float(x.group(1))
        elif (x := RE_EXPORT.search(msg)):
            exports.append(dict(t=t, wf=x.group(1), scenario=x.group(2), options=x.group(3), used=False))

    solves = []
    for e in ends:
        t0 = e["t"] - dt.timedelta(seconds=e["secs"])
        cand = [s for s in starts if not s["used"] and abs((s["t"] - t0).total_seconds()) < 300]
        s = min(cand, key=lambda s: abs((s["t"] - t0).total_seconds())) if cand else None
        if s:
            s["used"] = True
        x = next((x for x in exports if not x["used"] and x["t"] >= e["t"]), None)
        if x is None:
            continue
        x["used"] = True
        solves.append(dict(
            working_folder=x["wf"], scenario=x["scenario"], options=x["options"],
            run_finished=x["t"].strftime("%Y-%m-%d %H:%M:%S"),
            model_rows=s and s["rows"], model_cols=s and s["cols"], model_nonzeros=s and s["nnz"],
            solver="gurobi " + (s["version"] or "") if s else "gurobi",
            threads_used=s["threads"][1] if s and s["threads"] else None,
            node_cores=s["threads"][0] if s and s["threads"] else None,
            cpu_model=s and s["cpu"],
            barrier_iterations=e["iters"], solve_time_s=round(e["secs"]),
            solve_time_h=round(e["secs"] / 3600, 2), objective=e["obj"],
            _start=s and s["t"], _end=e["t"],
        ))
    for a in solves:  # how many solves overlapped with this one in the same log
        if a["_start"] is None:
            a["solves_in_same_job"] = None
            continue
        a["solves_in_same_job"] = sum(
            1 for b in solves if b["_start"] is not None and b["_start"] < a["_end"] and a["_start"] < b["_end"])
    for a in solves:
        a.pop("_start"), a.pop("_end")
    return solves


def network_dims(path):
    import netCDF4
    with netCDF4.Dataset(path) as d:
        n = lambda k: len(d.dimensions[k]) if k in d.dimensions else None
        periods = n("investment_periods")
        years = None
        if "investment_periods" in d.variables:
            years = ", ".join(str(int(y)) for y in d.variables["investment_periods"][:])
        return dict(regions_buses=n("buses_i"), snapshots=n("snapshots"), investment_periods=periods,
                    simulation_years=years, generators=n("generators_i"), links=n("links_i"),
                    storage_units=n("storage_units_i"))


def scenario_settings(repo, working_folder, scenario):
    import pandas as pd
    try:
        f = os.path.join(repo, "scenarios", working_folder, "scenarios_to_run.xlsx")
        row = pd.read_excel(f, sheet_name="scenario_definition", index_col=1).loc[scenario]
        return dict(unit_commitment=int(row["unit_committment"]), simulation_years=str(row["simulation_years"]))
    except Exception:
        return {}


def read_benchmark(path):
    """(wall seconds, peak RSS in GB) of a Snakemake benchmark file, or (None, None)."""
    try:
        with open(path) as f:
            head, vals = f.readline().split("\t"), f.readline().split("\t")
        rec = dict(zip([h.strip() for h in head], [v.strip() for v in vals]))
        return float(rec["s"]), round(float(rec["max_rss"]) / 1024, 2)
    except Exception:
        return None, None


def git_commit(repo):
    try:
        run = lambda *a: subprocess.run(["git", "-C", repo, *a], capture_output=True, text=True, timeout=60).stdout
        dirty = "-dirty" if run("status", "--porcelain", "--", "scripts", "Snakefile", "config.yaml").strip() else ""
        return run("rev-parse", "--short", "HEAD").strip() + dirty
    except Exception:
        return None


def sacct(job_id):
    """Job-level facts from Slurm accounting; empty dict if unavailable."""
    try:
        out = subprocess.run(
            ["sacct", "-j", str(job_id), "-P", "-n",
             "--format=JobID,NodeList,AllocCPUS,ReqMem,Elapsed,MaxRSS,State"],
            capture_output=True, text=True, timeout=120).stdout
        res = {}
        for line in out.splitlines():
            jid, node, cpus, reqmem, elapsed, maxrss, state = line.split("|")
            if jid == str(job_id):
                res.update(node=node, cores_allocated=int(cpus), job_elapsed=elapsed,
                           mem_requested_gb=_mem_gb(reqmem))
            if maxrss:
                res["job_peak_ram_gb"] = max(res.get("job_peak_ram_gb") or 0, _mem_gb(maxrss))
        return res
    except Exception:
        return {}


def _mem_gb(s):
    s = s.strip()
    unit = {"K": 1 / 1024**2, "M": 1 / 1024, "G": 1, "T": 1024}
    if s and s[-1] in unit:
        return round(float(s[:-1]) * unit[s[-1]], 2)
    return round(float(s) / 1024**3, 2) if s else None


def append_rows(rows, xlsx=STATS_XLSX):
    """Append rows to the workbook; rows whose KEY is already present are skipped."""
    import fcntl
    import openpyxl
    with open(xlsx + ".lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
        except OSError:
            pass
        if os.path.exists(xlsx):
            wb = openpyxl.load_workbook(xlsx)
            ws = wb.active
        else:
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "runs"
            ws.append(COLUMNS)
            ws.freeze_panes = "A2"
        header = [c.value for c in ws[1]]
        for c in COLUMNS:
            if c not in header:
                header.append(c)
                ws.cell(1, len(header)).value = c
        col = {h: i for i, h in enumerate(header)}
        seen = {tuple(str(r[col[k]]) for k in KEY) for r in ws.iter_rows(min_row=2, values_only=True)}
        added = 0
        for row in rows:
            key = tuple(str(row.get(k)) for k in KEY)
            if key in seen:
                continue
            seen.add(key)
            ws.append([row.get(h) for h in header])
            added += 1
        tmp = xlsx + ".tmp"
        wb.save(tmp)
        os.replace(tmp, xlsx)
    return added


def hardware():
    cpu = None
    try:
        with open("/proc/cpuinfo") as f:
            cpu = next(l.split(":", 1)[1].strip() for l in f if l.startswith("model name"))
    except Exception:
        pass
    mem = os.environ.get("SLURM_MEM_PER_NODE")
    return dict(node=socket.gethostname().split(".")[0], cpu_model=cpu, node_cores=os.cpu_count(),
                cores_allocated=int(os.environ.get("SLURM_CPUS_PER_TASK") or 0) or None,
                mem_requested_gb=round(int(mem) / 1024, 1) if mem else None,
                slurm_job_id=os.environ.get("SLURM_JOB_ID"))


def job_log():
    """Path of the running Slurm job's output file, if any."""
    try:
        out = subprocess.run(["scontrol", "show", "job", os.environ["SLURM_JOB_ID"]],
                             capture_output=True, text=True, timeout=60).stdout
        return re.search(r"StdOut=(\S+)", out).group(1)
    except Exception:
        return None


def live_row(sm):
    """Row for the scenario the Snakemake rule was called for."""
    repo = os.getcwd()
    wf = sm.config["scenarios"]["working_folder"]
    scenario, options = sm.wildcards.scenario, sm.wildcards.options
    net = sm.input.network
    row = dict(repo=os.path.basename(repo), working_folder=wf, scenario=scenario, options=options,
               run_finished=dt.datetime.fromtimestamp(os.path.getmtime(net)).strftime("%Y-%m-%d %H:%M:%S"),
               source="live", git_commit=git_commit(repo))
    notes = []
    row.update(hardware())
    try:
        row.update(network_dims(net))
    except Exception as e:
        notes.append(f"network size not read: {e}")
    row.update(scenario_settings(repo, wf, scenario))

    walls, rams = [], []
    for r in BUILD_RULES:
        s, gb = read_benchmark(os.path.join(sm.params.benchmark_dir, r + ".tsv"))
        if s is not None:
            walls.append(s), rams.append(gb)
    if walls:
        row.update(build_wall_s=round(sum(walls)), build_peak_ram_gb=max(rams))
    s, gb = read_benchmark(os.path.join(sm.params.benchmark_dir, SOLVE_RULE + ".tsv"))
    if s is not None:
        row.update(solve_rule_wall_s=round(s), solve_rule_peak_ram_gb=gb)
    else:
        notes.append("no benchmark file for the solve step")

    # Solver facts come from the job log, which may lag a little behind the solve.
    # With the Slurm executor (run_head.job) every solve is its own Slurm job with its own log.
    own = sorted(glob.glob(os.path.join(".snakemake", "slurm_logs", "rule_" + SOLVE_RULE,
                                        f"{scenario}_{options}", "*.log")), key=os.path.getmtime)
    if own:
        log = os.path.abspath(own[-1])
        job_id = os.path.splitext(os.path.basename(log))[0]
        facts = sacct(job_id)
        row.update(slurm_job_id=job_id, node_cores=None, cpu_model=None, **facts)
        if facts.get("job_peak_ram_gb"):
            row["solves_in_same_job"] = 1
    else:
        log = job_log()
    row["log_file"] = log and os.path.relpath(log, repo)
    mine = None
    for _ in range(6):
        try:
            with open(log, errors="replace") as f:
                found = [s for s in parse_log(f.read())
                         if (s["working_folder"], s["scenario"], s["options"]) == (wf, scenario, options)]
            if found:
                mine = found[-1]
                break
        except Exception:
            pass
        time.sleep(20)
    if mine:
        finished = mine.pop("run_finished")
        row.update({k: v for k, v in mine.items() if v is not None and not (own and k == "solves_in_same_job")})
        row["run_finished"] = finished
    else:
        notes.append("solver lines not found in job log")
    row["note"] = "; ".join(notes) or None
    return row


def backfill(repos):
    """Rows for solves found in the logs of existing repos (job-level RAM only)."""
    rows = []
    for repo in repos:
        repo = os.path.abspath(repo)
        commit_note = "from log; RAM is the whole job's peak, not per step"
        for log in sorted(glob.glob(os.path.join(repo, "logs", "*")) +
                          glob.glob(os.path.join(repo, ".snakemake", "slurm_logs", "**", "*.log"), recursive=True)):
            if not os.path.isfile(log):
                continue
            try:
                with open(log, errors="replace") as f:
                    text = f.read()
            except Exception:
                continue
            solves = parse_log(text)
            if not solves:
                continue
            m = re.search(r"(\d{6,})\.(?:out|log)$", log)
            job = sacct(m.group(1)) if m else {}
            for s in solves:
                row = dict(repo=os.path.basename(repo), source="backfill",
                           log_file=os.path.relpath(log, repo), slurm_job_id=m.group(1) if m else None,
                           note=commit_note if job.get("job_peak_ram_gb") else "from log; no RAM figure available")
                row.update({k: v for k, v in s.items() if v is not None})
                row.update({k: v for k, v in job.items() if v is not None})
                net = os.path.join(repo, "results", s["working_folder"], s["scenario"], s["options"],
                                   "networks", "solved.nc")
                # Network size only if the stored network is the one this solve wrote.
                try:
                    written = dt.datetime.fromtimestamp(os.path.getmtime(net))
                    if abs((written - _ts(s["run_finished"])).total_seconds()) < 600:
                        row.update({k: v for k, v in network_dims(net).items() if v is not None})
                        row.update(scenario_settings(repo, s["working_folder"], s["scenario"]))
                except Exception:
                    pass
                rows.append(row)
    return rows


if __name__ == "__main__":
    if "snakemake" in globals():
        sm = snakemake  # noqa: F821
        try:
            row = live_row(sm)
        except Exception as e:
            row = dict(scenario=sm.wildcards.scenario, options=sm.wildcards.options,
                       source="live", note=f"run_stats failed: {e!r}")
        try:
            append_rows([row])
        except Exception as e:
            row["note"] = f"{row.get('note') or ''}; not written to workbook: {e!r}".strip("; ")
        with open(sm.output.stats, "w") as f:
            json.dump(row, f, indent=1, default=str)
    elif len(sys.argv) >= 3 and sys.argv[1] == "backfill":
        rows = backfill(sys.argv[2:])
        dry = os.environ.get("RUN_STATS_DRY")
        print(f"{len(rows)} solves found" + ("" if dry else f", {append_rows(rows)} rows added to {STATS_XLSX}"))
        if dry:
            import pandas as pd
            pd.set_option("display.width", 250, "display.max_columns", None, "display.max_rows", None)
            print(pd.DataFrame(rows).reindex(columns=COLUMNS).drop(columns=["cpu_model", "note", "git_commit"]))
    else:
        sys.exit(__doc__ or "usage: run_stats.py backfill <repo_dir> [<repo_dir> ...]")
