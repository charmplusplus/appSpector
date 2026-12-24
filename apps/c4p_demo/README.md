# c4p_demo: a charm4py program for appSpector

A K x K chare array (charm4py) covers the unit square; each chare owns an
n x n patch of a field: two travelling waves plus a hot spot that circles
the square. A driver chare on PE 0 runs the steps in lock step (broadcast
`step`, the reduction calls `stepped`, which starts the next), until killed.
Each step a chare smooths its patch up to `-hot` extra times, more the
closer the hot spot is, so the load is uneven and moves around; the
image's green tint shows each chare's load.

- **Image**: liveViz through `charm4py.liveviz`. An `lvImage` request is
  carried by the next step: every chare paints its share of the requested
  width x height from its patch and deposits it, so the image always fills
  the viewer's pane. Each step serves one request, the oldest first, and
  never skips one: charm4py's liveViz answers requests strictly in order
  with one deposit each, so a dropped request would hand every later reply
  to the wrong request.
- **Clicks**: `c4pInject` takes the viewer's click payload (x, y, sigma as
  network-order doubles, an int32 count) and adds a second hot spot there
  for `-bump` seconds. The site entry passes `--inject c4pInject`.
- **Load panes**: `appspector.serve()` feeds all three.
- **Steering**: `steer set_hot 80` in the appSpector shell, or in the
  viewer's Steer line (`view -- --steer`), sets the extra smoothing passes
  on every chare while the program runs.
- No Balance handler.

Arguments: `-k` chares per side (8), `-n` cells per chare side (32),
`-hot` extra smoothing passes at the hot spot (40), `-period` seconds per
orbit (30), `-bump` seconds a click lasts (20), `-steps` (0: until killed).

Run one PE per process (`procs=pes` in the site entry does this):

    srun --mpi=pmix -n 4 c4p-python c4p_demo.py +pe 4 ++server ++server-port 1234
    python -m charmrun.start +p4 c4p_demo.py ++server ++server-port 1234     # laptop

Measured on Delta (job 23524531; 4 processes x 1 PE, cpu-interactive,
viewer on the laptop through an ssh forward, raw 1100x400): 1263 ms per
image request (median of 21, of which 0.83 s is charm4py's Python image
assembly on PE 0), a frame every 3 to 5 s with the viewer's adaptive
pacing, 150 to 270 steps/s while the viewer polls. pfield on the same path:
about 0.30 s per image. On an M-series laptop: 340 ms per request, 450
steps/s while viewing, 900 without.

A charm4py pitfall this program avoids, worth knowing when writing your
own:

- A liveViz deposit is a reduction on the array. Deposit at the same point
  of every element's sequence of reductions (here: inside `step`), not from
  a separately broadcast request while steps are reducing.
