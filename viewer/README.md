# Run viewer

Shows all solved runs in `results/Coal_Flexibilisation/<run>/LC/`: map with capacity and grid,
hourly dispatch (zoomable; values of the hour under the cursor in the box below it), and two rows
of bar charts per year: capacity, new build, energy, CO2, cost; curtailment, storage, existing
coal, carbon tax, grid use. Select run, year, bus and period at the top. Click a line in the map
for the flow of that corridor (table below the map, hourly chart). Hover a bar for its
total and parts; click a bar to select the year.

## Start

In a VS Code terminal on the frontend:

    bash /beegfs/scratch/agma/pypsa-rsa/viewer/start.sh

Then open the printed address (`http://localhost:8050/`) inside VS Code: Ctrl+Shift+P ->
"Simple Browser: Show" -> enter the address. If the page stays empty: panel "Ports" ->
"Forward a Port" -> 8050. Stop the viewer with Ctrl+C.

Inside an `srun` session (compute node) the script prints two steps instead: forward
`<node>:<port>` in the panel "Ports", then open the printed address (with its access key) in
the Simple Browser.

## How it works

- The run list is read from disk at every page load. New runs appear by themselves.
- A run is read the first time it is opened (about 30 s for one region, 1 to 2 min for ten
  regions, about 2.5 GB RAM, one run at a time) and stored in `cache/<run>/`. After that it opens
  at once. If `solved.nc` changes, the run is read again.
- Delete `cache/` to force a new read of everything. After a change to `extract.py` raise
  `CACHE_VERSION` in `common.py` and restart the viewer.

## Files

| File | Purpose |
|---|---|
| `start.sh` | start |
| `server.py` | web server, queue for reading runs |
| `extract.py` | reads one `solved.nc`, writes `cache/<run>/summary.json`, `hourly_<year>.npz` and `flows_<year>.npz` |
| `common.py` | paths, technology groups and colours, run descriptions |
| `index.html` | the page |

## Definitions

Same as the paper scripts; checked against `p0_n1_sensitivity_all_periods.csv` and
`p0_grid_corridors_2030_by_scenario.csv` for `N1_CT_R` and `CT0G_CT_R` (identical).

| Item | Definition |
|---|---|
| Installed capacity | in service in the year (build year <= year < build year + lifetime); existing coal less the retired share (`decom_status.csv`, via `p0_cost_accounting.retired_share`) |
| New capacity | built by the model in that period |
| Energy | generation by technology; storage discharge not counted |
| CO2 | generation x emission factor (`generator_emissions.csv`) |
| Cost | `n.statistics()` capital + operating expenditure, minus fixed cost of retired coal, minus carbon tax payments (emissions x rate of the run's `carbon_tax` row in `emissions.xlsx`), divided by demand; national only |
| Curtailment | available minus generated, wind and PV |
| Coal lines | available = capacity in service x availability; online min/max = status x capacity x minimum load / availability. In the first hour of a year the model allows a higher status |
| Storage | discharge per year; stored energy (state of charge, MWh) as a line in the hourly chart, off until clicked in the legend |
| Existing coal | stations within their lifetime: in service and retired (schedule + model) |
| Carbon tax paid | emissions x tax rate of the run |
| Grid use | per corridor and year: hours with flow >= 99.9 % of the capacity of that hour in one direction; mean use of the busier direction; all links of a direction, expansion included |
| Flow of a corridor | click a line in the map: energy per direction in the year, hourly flow per direction and limit of the hour; at the sending end (`p0`), all links of a direction, expansion included |
| Table below the map | plants = entries of the model with at least 1 MW in service; MW; generation |
| Grid | per corridor: existing and planned lines of the year, larger direction; expansion = links `-exp-`, below 1 MW shown as zero. Model values, without the Gamma-Kappa correction of the paper maps |
| Run description | from the run's row in the scenario files (`scenarios_to_run.xlsx`, `iew_paper_outputs/*_runs_*/scenarios_*.xlsx`); "Main paper" = the runs named in `p0_runs.py` |

## Limits

- Only `LC` runs (full hourly year).
- Tax rates come from the current `emissions.xlsx`; if a row is changed after a run, the cost of that run shifts.
- Not in the viewer: the "ramp-reachable band" for coal of the screenshot (definition unknown).
