# cfd2d

2D incompressible Navier-Stokes flow over a bottom-wall rectangular obstacle
with configurable left inflow and right outflow apertures, written with
Charm++ 9.0 C++20 coroutine entry methods (`ckcoro.h`) and zero-scheduler-hop
`CkRegion`/`CkCounter`/`CkTarget` double-buffered halos, wired for **appSpector**
(`liveViz` with JPEG compression, `-tracemode utilization`, interactive CCS
handlers, declarative `params.json` launcher manifest, and `AtSync` load balancing).

## Numerical Method

- **Staggered MAC grid**: pressure `p` at cell centers, horizontal velocity `u`
  on east faces, vertical velocity `v` on north faces, passive tracer `dye` at
  cell centers.
- **Chorin projection method**:
  1. Explicit tentative velocity with blended donor-cell upwind advection
     (`-gamma`) and kinematic viscosity `nu = uIn * H / Re`.
  2. Pressure Poisson solve (`Nabla^2 p = div(u*) / dt`) via parallel
     **Geometric Multigrid V-cycle** (`-mg 1`, default): coarsens each tile by
     2x down to `>= 2x2` cells per tile with Red-Black Gauss-Seidel smoothing
     and gathers the coarsest distributed level to PE 0 for a serial
     multigrid solve (3 V(2,2)-cycles with 60 coarsest-level RB-SOR sweeps,
     `-coarse-gather 1`, default; `-coarse-gather 0` uses distributed RB-SOR,
     `-mg 0` falls back to plain RB-SOR). Note that the coarse gather builds
     the full coarse grid at each reduction-tree node and broadcasts the
     solution every V-cycle (`O(P * T)` traffic with PE 0's serial solve on
     the critical path): fast for interactive demos up to a few hundred PEs,
     but not intended for massive-scale runs.
     Boundary conditions: `p = 0` Dirichlet on the right outflow aperture,
     `dp/dn = 0` Neumann on closed walls, obstacle faces, and the left inflow
     aperture.
  3. Divergence-free velocity projection `u = u* - dt * grad(p)`.
  4. Passive dye advection (striped inflow bands + interactive click puffs).

## Build

Point `CHARM_HOME` at a Charm++ 9.0 (`recharm`) build with `liveViz`,
`CommonLBs`, and `--enable-tracing`:

```bash
make -C apps/cfd2d CHARM_HOME=/path/to/charm/reconverse-...
```

On a Slurm cluster (Delta, Anvil, etc.), `bash cluster/setup.sh <site> <alloc>`
builds `cfd2d` automatically alongside `pfield`.

## Launch with appSpector

```bash
# Pre-launch GUI (configure presets, grid, geometry preview, PEs, and view live)
python3 -m appspector --gui --site local --program cfd2d

# Or via the interactive appSpector shell
python3 -m appspector
```

### Interactive steering while running

- **Click interior of the flow image**: injects a bright dye puff at that spot.
- **Click left wall (green strip or gray wall above/below it)**: snaps the left
  inflow aperture center to that height live while running.
- **Click right wall (orange strip or gray wall above/below it)**: snaps the
  right outflow aperture center to that height live while running.
- **Field buttons (`Flow / Speed / Pressure / Vorticity`)**: switch live display
  field directly from the viewer toolbar.
- **Balance button**: triggers `AtSync()` (`GreedyRefineLB`) at the next stats
  barrier, migrating suspended coroutines and `CkRegion`/`CkCounter` handles.
- **CCS handlers** (via `python3 -m ccsio HOST PORT [-k KEY] <handler>`):
  - `cfdGeom -d "inlet 0.65"` or `cfdGeom -d "outlet 0.50 0.76"`
  - `cfdMode -d vorticity` (`flow`, `speed`, `pressure`, `vorticity`)
  - `cfdMetrics` (JSON telemetry: step, `t`, `maxSpeed`, `maxDiv`, `qIn`, `qOut`, `dP`, `ke`, `stepsPerSec`, `lbCount`)
  - `pfieldInject` / `cfdInject`, `pfieldBalance` / `cfdBalance`

## Command-line options

| Option | Default | Meaning |
|---|---|---|
| `-nx N`, `-ny N` | `192`, `96` | Global grid resolution |
| `-tx N`, `-ty N` | `8`, `4` | Chare tile grid (`Nx % Tx == 0`, `Ny % Ty == 0`) |
| `-inlet y0 y1` | `0.08 0.36` | Left-wall inflow aperture as fraction of height |
| `-outlet y0 y1` | `0.08 0.34` | Right-wall outflow aperture as fraction of height |
| `-obs x0 x1 h` | `0.25 0.32 0.46` | Bottom-wall obstacle x-span and height (fractions) |
| `-re R` | `800` | Reynolds number |
| `-uin U` | `1.0` | Peak parabolic inflow velocity |
| `-gamma G` | `0.18` | Donor-cell upwind blend (`0`=central, `1`=upwind) |
| `-dt DT` | auto CFL | Timestep |
| `-mg 0\|1` | `1` | `1`=Geometric Multigrid V-cycle, `0`=plain RB-SOR |
| `-vcycles V` | `1` | Multigrid V-cycles per step |
| `-smooth S` | `2` | Pre/post RB-GS smoothing sweeps per MG level |
| `-coarse-gather 0\|1` | `1` | `1`=PE-0 gather + serial MG solve, `0`=distributed RB-SOR |
| `-piters K` | `60` | RB-SOR sweeps (when `-mg 0` or `-coarse-gather 0`) |
| `-omega W` | `1.85` | SOR relaxation parameter |
| `-stats-every K` | `4` | Global metrics reduction / steering interval in steps |
| `-steps N` | `0` (infinite) | Steps to run before exiting |
| `-lb N` | `0` | Periodic `AtSync` interval in steps (`0` = button only) |
| `-view MODE` | `flow` | Initial view: `flow`, `speed`, `pressure`, `vorticity` |
| `-no-hud` | off | Hide top metrics HUD bar in `liveViz` image |
| `-show-tiles` | off | Draw faint chare tile boundaries |
| `-prof` | off | Print per-phase timing breakdown on tile `(0,0)` at `-steps` |
