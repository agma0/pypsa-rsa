#!/bin/bash
# Start the run viewer:  bash start.sh        (see README.md)
# On a compute node (inside srun/sbatch) the server must be reachable from the frontend: --public is set.
cd "$(dirname "$0")"
PY=/beegfs/home/users/a/agma/.pixi/envs/pypsa-rsa/bin/python
if [ -n "$SLURM_JOB_ID" ]; then set -- --public "$@"; fi
exec "$PY" server.py "$@" 2> >(grep -v -e "proj_create_from_database" -e "getfattr" >&2)
