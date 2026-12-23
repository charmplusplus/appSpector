/*
 * cfd2d: 2D Incompressible Navier-Stokes flow over a bottom-wall obstacle
 * with left inflow and right outflow apertures.
 *
 * Numerical method:
 *   - Staggered MAC grid (p at cell centers, u on east faces, v on north faces)
 *   - Chorin projection method:
 *       1) Explicit tentative velocity (blended donor-cell upwind + viscosity)
 *       2) Pressure Poisson solve via Geometric Multigrid V-cycle with PE-0
 *          serial coarse-grid multigrid solve (or plain RB-SOR fallback)
 *       3) Divergence-free velocity projection
 *       4) Passive scalar dye advection (with inflow bands + click injection)
 *
 * Charm++ 9.0 features:
 *   - 2D chare array with C++20 coroutine entry method (ckcoro.h)
 *   - Zero-scheduler-hop double-buffered CkRegion / CkCounter / CkTarget halos
 *   - Live visualization via liveViz + appSpector (with live metrics HUD strip)
 *   - Live per-chare and per-EP load monitoring (-tracemode utilization)
 *   - Interactive CCS handlers: click to inject dye (pfieldInject / cfdInject),
 *     Balance button to trigger AtSync() (pfieldBalance / cfdBalance),
 *     cfdMetrics for live physics telemetry, cfdMode to switch display field.
 */

#include <algorithm>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include <vector>

#include "ckcoro.h"
#include "liveViz.h"
#include "pup_stl.h"
#include "pup_toNetwork.h"
#include "cfd2d.decl.h"

/* readonly */ CProxy_Main mainProxy;
/* readonly */ CProxy_FluidTile tiles;
/* readonly */ CProxy_VizRelay vizRelay;
/* readonly */ CProxy_TileRelay tileRelay;

/* readonly */ int Nx;
/* readonly */ int Ny;
/* readonly */ int Tx;
/* readonly */ int Ty;
/* readonly */ int Bx;
/* readonly */ int By;

/* readonly */ int coarseBx;
/* readonly */ int coarseBy;
/* readonly */ int coarseStride;
/* readonly */ int coarseNx;
/* readonly */ int coarseNy;

/* readonly */ double dh;
/* readonly */ double dt;
/* readonly */ double nu;
/* readonly */ double uIn;
/* readonly */ double gammaUp;
/* readonly */ double omegaSor;
/* readonly */ int poissonIters;
/* readonly */ int useMg;
/* readonly */ int mgVcycles;
/* readonly */ int mgSmooth;
/* readonly */ int coarseGather;
/* readonly */ int statsEvery;
/* readonly */ int maxSteps;
/* readonly */ int lbPeriod;
/* readonly */ int initialView;
/* readonly */ int showHud;
/* readonly */ int showTiles;
/* readonly */ int profFlag;

/* readonly */ int inletJ0;
/* readonly */ int inletJ1;
/* readonly */ int outletJ0;
/* readonly */ int outletJ1;
/* readonly */ int obsI0;
/* readonly */ int obsI1;
/* readonly */ int obsH;

// Cardinal halo directions (opposite = dir ^ 1)
enum HaloDir { DIR_WEST = 0, DIR_EAST = 1, DIR_SOUTH = 2, DIR_NORTH = 3 };

// Visualization modes
enum ViewMode { VIEW_FLOW = 0, VIEW_SPEED = 1, VIEW_PRESSURE = 2, VIEW_VORTICITY = 3 };

static const char *viewModeName(int m) {
  switch (m) {
    case VIEW_FLOW: return "flow";
    case VIEW_SPEED: return "speed";
    case VIEW_PRESSURE: return "pressure";
    case VIEW_VORTICITY: return "vorticity";
    default: return "flow";
  }
}

static inline size_t align64(size_t n) { return (n + 63u) & ~size_t(63u); }

// ---------------------------------------------------------------------------
// Global geometry helpers (exact on every tile)
// ---------------------------------------------------------------------------
static inline bool isObstacleCell(int gi, int gj) {
  return gi >= obsI0 && gi < obsI1 && gj >= 0 && gj < obsH;
}

static inline bool isSolidGlobal(int gi, int gj) {
  if (gi < 0 || gi >= Nx || gj < 0 || gj >= Ny) return true;
  return isObstacleCell(gi, gj);
}

static inline bool isSolidCoarseGlobal(int gI, int gJ, int stride) {
  int fi0 = gI * stride, fj0 = gJ * stride;
  if (fi0 < 0 || fi0 >= Nx || fj0 < 0 || fj0 >= Ny) return true;
  for (int dj = 0; dj < stride; dj++)
    for (int di = 0; di < stride; di++)
      if (!isSolidGlobal(fi0 + di, fj0 + dj)) return false;
  return true;
}

// ---------------------------------------------------------------------------
// Custom reduction for all per-step CFD physics metrics in one pass
// ---------------------------------------------------------------------------
struct StepStats {
  int step;
  double maxSpeed;
  double maxDiv;
  double minP;
  double maxP;
  double qIn;
  double qOut;
  double pInSum;
  double pOutSum;
  double nIn;
  double nOut;
  double keSum;
  double fluidCells;
};

static CkReduction::reducerType metricsReducerType;
static CkReduction::reducerType coarseReducerType;

static CkReductionMsg *metricsReducer(int nMsg, CkReductionMsg **msgs) {
  StepStats acc{};
  acc.minP = 1e300;
  acc.maxP = -1e300;
  for (int i = 0; i < nMsg; i++) {
    const StepStats *s = reinterpret_cast<const StepStats *>(msgs[i]->getData());
    acc.step = std::max(acc.step, s->step);
    acc.maxSpeed = std::max(acc.maxSpeed, s->maxSpeed);
    acc.maxDiv = std::max(acc.maxDiv, s->maxDiv);
    acc.minP = std::min(acc.minP, s->minP);
    acc.maxP = std::max(acc.maxP, s->maxP);
    acc.qIn += s->qIn;
    acc.qOut += s->qOut;
    acc.pInSum += s->pInSum;
    acc.pOutSum += s->pOutSum;
    acc.nIn += s->nIn;
    acc.nOut += s->nOut;
    acc.keSum += s->keSum;
    acc.fluidCells += s->fluidCells;
  }
  return CkReductionMsg::buildNew(sizeof(StepStats), &acc);
}

// Coarse-grid gather reduction: leaves send (CoarseTileHdr + cbx*cby doubles),
// tree nodes scatter/accumulate into a flat (CoarseGridHdr + coarseNx*coarseNy doubles) buffer.
struct CoarseTileHdr {
  int kind; // 0 = single tile
  int tx;
  int ty;
  int pad;
};

struct CoarseGridHdr {
  int kind; // 1 = full global coarse grid
  int pad;
};

static CkReductionMsg *coarseReducer(int nMsg, CkReductionMsg **msgs) {
  const int cN = coarseNx * coarseNy;
  CkReductionMsg *out = CkReductionMsg::buildNew(
      (int)(sizeof(CoarseGridHdr) + (size_t)cN * sizeof(double)), nullptr);
  CoarseGridHdr *hdr = reinterpret_cast<CoarseGridHdr *>(out->getData());
  hdr->kind = 1;
  hdr->pad = 0;
  double *dst = reinterpret_cast<double *>(hdr + 1);
  std::memset(dst, 0, (size_t)cN * sizeof(double));

  for (int m = 0; m < nMsg; m++) {
    const int kind = *reinterpret_cast<const int *>(msgs[m]->getData());
    if (kind == 0) {
      const CoarseTileHdr *th = reinterpret_cast<const CoarseTileHdr *>(msgs[m]->getData());
      const double *src = reinterpret_cast<const double *>(th + 1);
      const int x0 = th->tx * coarseBx;
      const int y0 = th->ty * coarseBy;
      for (int j = 0; j < coarseBy; j++) {
        double *row = &dst[(y0 + j) * coarseNx + x0];
        const double *srow = &src[j * coarseBx];
        for (int i = 0; i < coarseBx; i++) row[i] = srow[i];
      }
    } else {
      const CoarseGridHdr *gh = reinterpret_cast<const CoarseGridHdr *>(msgs[m]->getData());
      const double *src = reinterpret_cast<const double *>(gh + 1);
      for (int k = 0; k < cN; k++) dst[k] += src[k];
    }
  }
  return out;
}

void registerReducers() {
  metricsReducerType = CkReduction::addReducer(metricsReducer);
  coarseReducerType = CkReduction::addReducer(coarseReducer);
}

// ---------------------------------------------------------------------------
// Fast serial Geometric Multigrid solver on PE 0 for the gathered coarse grid
// ---------------------------------------------------------------------------
struct SerialMgLevel {
  int nx = 0, ny = 0, w = 0, h = 0, stride = 1;
  double dhL = 0.0;
  std::vector<uint8_t> solid;
  std::vector<double> diag, invDiag, u, f;
};

class SerialCoarseMg {
  std::vector<SerialMgLevel> lvls;
  int cachedOutJ0 = -1, cachedOutJ1 = -1;

  static inline bool isOutlet(int gJ, int stride, int outJ0, int outJ1) {
    return (gJ + 1) * stride > outJ0 && gJ * stride < outJ1;
  }

  void smooth(int l, int color, double omega) {
    SerialMgLevel &lv = lvls[l];
    const int nx = lv.nx, ny = lv.ny, w = lv.w;
    const double h2 = lv.dhL * lv.dhL;
    double * __restrict__ u = lv.u.data();
    const double * __restrict__ f = lv.f.data();
    const double * __restrict__ invD = lv.invDiag.data();
    if (omega == 1.0) {
      for (int j = 1; j <= ny; j++) {
        int row = j * w;
        int i0 = 1 + (((j - 1) + color) & 1);
        for (int i = i0; i <= nx; i += 2) {
          int k = row + i;
          double sum = u[k - 1] + u[k + 1] + u[k - w] + u[k + w];
          u[k] = (sum - h2 * f[k]) * invD[k];
        }
      }
    } else {
      const double om1 = 1.0 - omega;
      for (int j = 1; j <= ny; j++) {
        int row = j * w;
        int i0 = 1 + (((j - 1) + color) & 1);
        for (int i = i0; i <= nx; i += 2) {
          int k = row + i;
          double uGS = (u[k - 1] + u[k + 1] + u[k - w] + u[k + w] - h2 * f[k]) * invD[k];
          u[k] = om1 * u[k] + omega * uGS;
        }
      }
    }
  }

  void restrictResidual(int fineL) {
    const SerialMgLevel &F = lvls[fineL];
    SerialMgLevel &C = lvls[fineL + 1];
    const int wF = F.w;
    const double invH2 = 1.0 / (F.dhL * F.dhL);
    const double * __restrict__ uF = F.u.data();
    const double * __restrict__ fF = F.f.data();
    const double * __restrict__ dF = F.diag.data();
    const uint8_t * __restrict__ sF = F.solid.data();
    std::fill(C.u.begin(), C.u.end(), 0.0);
    std::fill(C.f.begin(), C.f.end(), 0.0);
    for (int J = 1; J <= C.ny; J++) {
      int fj = 2 * J - 1;
      for (int I = 1; I <= C.nx; I++) {
        int cIdx = J * C.w + I;
        if (C.solid[cIdx]) continue;
        int fi = 2 * I - 1;
        double acc = 0.0;
        const int ks[4] = {
            fj * wF + fi, fj * wF + fi + 1,
            (fj + 1) * wF + fi, (fj + 1) * wF + fi + 1
        };
        for (int q = 0; q < 4; q++) {
          int k = ks[q];
          if (!sF[k]) {
            double Lu = (uF[k - 1] + uF[k + 1] + uF[k - wF] + uF[k + wF] - dF[k] * uF[k]) * invH2;
            acc += fF[k] - Lu;
          }
        }
        C.f[cIdx] = 0.25 * acc;
      }
    }
  }

  void prolongate(int coarseL) {
    SerialMgLevel &F = lvls[coarseL - 1];
    const SerialMgLevel &C = lvls[coarseL];
    const int wF = F.w;
    double * __restrict__ uF = F.u.data();
    const uint8_t * __restrict__ sF = F.solid.data();
    for (int J = 1; J <= C.ny; J++) {
      int fj = 2 * J - 1;
      for (int I = 1; I <= C.nx; I++) {
        int cIdx = J * C.w + I;
        if (C.solid[cIdx]) continue;
        double e = C.u[cIdx];
        int fi = 2 * I - 1;
        int k0 = fj * wF + fi;
        int k1 = (fj + 1) * wF + fi;
        if (!sF[k0])     uF[k0]     += e;
        if (!sF[k0 + 1]) uF[k0 + 1] += e;
        if (!sF[k1])     uF[k1]     += e;
        if (!sF[k1 + 1]) uF[k1 + 1] += e;
      }
    }
  }

public:
  void init(int nx0, int ny0, int stride0, double dh0, int outJ0, int outJ1) {
    lvls.clear();
    int nx = nx0, ny = ny0, stride = stride0;
    double dhL = dh0;
    for (;;) {
      SerialMgLevel lv;
      lv.nx = nx; lv.ny = ny; lv.w = nx + 2; lv.h = ny + 2;
      lv.stride = stride; lv.dhL = dhL;
      lv.solid.assign(lv.w * lv.h, 1);
      for (int j = 1; j <= ny; j++)
        for (int i = 1; i <= nx; i++)
          lv.solid[j * lv.w + i] = isSolidCoarseGlobal(i - 1, j - 1, stride) ? 1 : 0;
      lv.diag.assign(lv.w * lv.h, 0.0);
      lv.invDiag.assign(lv.w * lv.h, 0.0);
      lv.u.assign(lv.w * lv.h, 0.0);
      lv.f.assign(lv.w * lv.h, 0.0);
      lvls.push_back(std::move(lv));
      if (nx < 4 || ny < 4 || (nx % 2 != 0) || (ny % 2 != 0)) break;
      nx /= 2; ny /= 2; stride *= 2; dhL *= 2.0;
    }
    cachedOutJ0 = -1;
    cachedOutJ1 = -1;
    updateOutlet(outJ0, outJ1);
  }

  void updateOutlet(int outJ0, int outJ1) {
    if (outJ0 == cachedOutJ0 && outJ1 == cachedOutJ1) return;
    cachedOutJ0 = outJ0;
    cachedOutJ1 = outJ1;
    for (SerialMgLevel &lv : lvls) {
      const int nx = lv.nx, ny = lv.ny, w = lv.w;
      std::fill(lv.diag.begin(), lv.diag.end(), 0.0);
      std::fill(lv.invDiag.begin(), lv.invDiag.end(), 0.0);
      for (int j = 1; j <= ny; j++) {
        int row = j * w;
        bool outRow = isOutlet(j - 1, lv.stride, outJ0, outJ1);
        for (int i = 1; i <= nx; i++) {
          int k = row + i;
          if (lv.solid[k]) continue;
          double d = 0.0;
          if (!lv.solid[k - 1]) d += 1.0;
          if (i == nx && outRow) d += 2.0;
          else if (!lv.solid[k + 1]) d += 1.0;
          if (!lv.solid[k - w]) d += 1.0;
          if (!lv.solid[k + w]) d += 1.0;
          lv.diag[k] = d;
          lv.invDiag[k] = d > 0.0 ? (1.0 / d) : 0.0;
        }
      }
    }
  }

  void solve(const double *rhsFlat, double *uFlat) {
    SerialMgLevel &L0 = lvls[0];
    std::fill(L0.u.begin(), L0.u.end(), 0.0);
    std::fill(L0.f.begin(), L0.f.end(), 0.0);
    for (int j = 1; j <= L0.ny; j++) {
      double *row = &L0.f[j * L0.w + 1];
      const double *src = &rhsFlat[(j - 1) * L0.nx];
      std::memcpy(row, src, (size_t)L0.nx * sizeof(double));
    }

    const int bottom = (int)lvls.size() - 1;
    const int nCycles = (bottom > 0) ? 3 : 1;
    const int botIters = (bottom > 0) ? 60 : std::max(80, poissonIters);
    const double botOmega = (bottom > 0) ? 1.65 : omegaSor;

    for (int c = 0; c < nCycles; c++) {
      for (int l = 0; l < bottom; l++) {
        for (int s = 0; s < 2; s++) {
          smooth(l, 0, 1.0);
          smooth(l, 1, 1.0);
        }
        restrictResidual(l);
      }
      for (int it = 0; it < botIters; it++) {
        smooth(bottom, 0, botOmega);
        smooth(bottom, 1, botOmega);
      }
      for (int l = bottom - 1; l >= 0; l--) {
        prolongate(l + 1);
        for (int s = 0; s < 2; s++) {
          smooth(l, 0, 1.0);
          smooth(l, 1, 1.0);
        }
      }
    }

    for (int j = 1; j <= L0.ny; j++) {
      std::memcpy(&uFlat[(j - 1) * L0.nx], &L0.u[j * L0.w + 1], (size_t)L0.nx * sizeof(double));
    }
  }
};

// ---------------------------------------------------------------------------
// Tiny 5x7 bitmap font for the live metrics HUD bar inside the liveViz image
// ---------------------------------------------------------------------------
static const uint8_t *glyph5x7(char c) {
  if (c >= 'a' && c <= 'z') c = (char)(c - 'a' + 'A');
  static const uint8_t SPACE[7] = {0x00,0x00,0x00,0x00,0x00,0x00,0x00};
  static const uint8_t DIGITS[10][7] = {
    {0x0E,0x11,0x13,0x15,0x19,0x11,0x0E}, // 0
    {0x04,0x0C,0x04,0x04,0x04,0x04,0x0E}, // 1
    {0x0E,0x11,0x01,0x06,0x08,0x10,0x1F}, // 2
    {0x1F,0x02,0x04,0x06,0x01,0x11,0x0E}, // 3
    {0x02,0x06,0x0A,0x12,0x1F,0x02,0x02}, // 4
    {0x1F,0x10,0x1E,0x01,0x01,0x11,0x0E}, // 5
    {0x06,0x08,0x10,0x1E,0x11,0x11,0x0E}, // 6
    {0x1F,0x01,0x02,0x04,0x08,0x08,0x08}, // 7
    {0x0E,0x11,0x11,0x0E,0x11,0x11,0x0E}, // 8
    {0x0E,0x11,0x11,0x0F,0x01,0x02,0x0C}  // 9
  };
  static const uint8_t LETTERS[26][7] = {
    {0x0E,0x11,0x11,0x1F,0x11,0x11,0x11}, // A
    {0x1E,0x11,0x11,0x1E,0x11,0x11,0x1E}, // B
    {0x0E,0x11,0x10,0x10,0x10,0x11,0x0E}, // C
    {0x1C,0x12,0x11,0x11,0x11,0x12,0x1C}, // D
    {0x1F,0x10,0x10,0x1E,0x10,0x10,0x1F}, // E
    {0x1F,0x10,0x10,0x1E,0x10,0x10,0x10}, // F
    {0x0E,0x11,0x10,0x17,0x11,0x11,0x0F}, // G
    {0x11,0x11,0x11,0x1F,0x11,0x11,0x11}, // H
    {0x0E,0x04,0x04,0x04,0x04,0x04,0x0E}, // I
    {0x07,0x02,0x02,0x02,0x02,0x12,0x0C}, // J
    {0x11,0x12,0x14,0x18,0x14,0x12,0x11}, // K
    {0x10,0x10,0x10,0x10,0x10,0x10,0x1F}, // L
    {0x11,0x1B,0x15,0x15,0x11,0x11,0x11}, // M
    {0x11,0x19,0x15,0x13,0x11,0x11,0x11}, // N
    {0x0E,0x11,0x11,0x11,0x11,0x11,0x0E}, // O
    {0x1E,0x11,0x11,0x1E,0x10,0x10,0x10}, // P
    {0x0E,0x11,0x11,0x11,0x15,0x12,0x0D}, // Q
    {0x1E,0x11,0x11,0x1E,0x14,0x12,0x11}, // R
    {0x0F,0x10,0x10,0x0E,0x01,0x01,0x1E}, // S
    {0x1F,0x04,0x04,0x04,0x04,0x04,0x04}, // T
    {0x11,0x11,0x11,0x11,0x11,0x11,0x0E}, // U
    {0x11,0x11,0x11,0x11,0x11,0x0A,0x04}, // V
    {0x11,0x11,0x11,0x15,0x15,0x1B,0x11}, // W
    {0x11,0x11,0x0A,0x04,0x0A,0x11,0x11}, // X
    {0x11,0x11,0x0A,0x04,0x04,0x04,0x04}, // Y
    {0x1F,0x01,0x02,0x04,0x08,0x10,0x1F}  // Z
  };
  static const uint8_t DOT[7]   = {0x00,0x00,0x00,0x00,0x00,0x0C,0x0C};
  static const uint8_t COLON[7] = {0x00,0x0C,0x0C,0x00,0x0C,0x0C,0x00};
  static const uint8_t MINUS[7] = {0x00,0x00,0x00,0x1F,0x00,0x00,0x00};
  static const uint8_t PLUS[7]  = {0x00,0x04,0x04,0x1F,0x04,0x04,0x00};
  static const uint8_t EQ[7]    = {0x00,0x00,0x1F,0x00,0x1F,0x00,0x00};
  static const uint8_t SLASH[7] = {0x01,0x02,0x02,0x04,0x08,0x08,0x10};
  static const uint8_t BAR[7]   = {0x04,0x04,0x04,0x04,0x04,0x04,0x04};
  static const uint8_t LP[7]    = {0x02,0x04,0x08,0x08,0x08,0x04,0x02};
  static const uint8_t RP[7]    = {0x08,0x04,0x02,0x02,0x02,0x04,0x08};
  static const uint8_t LB[7]    = {0x0E,0x08,0x08,0x08,0x08,0x08,0x0E};
  static const uint8_t RB[7]    = {0x0E,0x02,0x02,0x02,0x02,0x02,0x0E};

  if (c >= '0' && c <= '9') return DIGITS[c - '0'];
  if (c >= 'A' && c <= 'Z') return LETTERS[c - 'A'];
  switch (c) {
    case '.': return DOT;
    case ':': return COLON;
    case '-': return MINUS;
    case '+': return PLUS;
    case '=': return EQ;
    case '/': return SLASH;
    case '|': return BAR;
    case '(': return LP;
    case ')': return RP;
    case '[': return LB;
    case ']': return RB;
    default:  return SPACE;
  }
}

// Smooth viridis/turbo-inspired colormap for speed (t in [0,1])
static inline void speedColor(double t, unsigned char &r, unsigned char &g, unsigned char &b) {
  t = std::clamp(t, 0.0, 1.0);
  if (t < 0.35) {
    double s = t / 0.35;
    r = (unsigned char)(14 + 12 * s);
    g = (unsigned char)(24 + 86 * s);
    b = (unsigned char)(52 + 100 * s);
  } else if (t < 0.70) {
    double s = (t - 0.35) / 0.35;
    r = (unsigned char)(26 + 104 * s);
    g = (unsigned char)(110 + 96 * s);
    b = (unsigned char)(152 + 38 * s);
  } else {
    double s = (t - 0.70) / 0.30;
    r = (unsigned char)(130 + 125 * s);
    g = (unsigned char)(206 + 44 * s);
    b = (unsigned char)(190 - 110 * s);
  }
}

// Diverging blue-white-red colormap (t in [-1, 1]) for pressure and vorticity
static inline void divergingColor(double t, unsigned char &r, unsigned char &g, unsigned char &b) {
  t = std::clamp(t, -1.0, 1.0);
  if (t < 0.0) {
    double s = -t;
    r = (unsigned char)(235 - 205 * s);
    g = (unsigned char)(238 - 170 * s);
    b = (unsigned char)(245 - 30 * s);
  } else {
    double s = t;
    r = (unsigned char)(235 + 15 * s);
    g = (unsigned char)(238 - 188 * s);
    b = (unsigned char)(245 - 205 * s);
  }
}

// ---------------------------------------------------------------------------
// Main chare: CLI setup, coarse MG solve, liveViz + CCS handlers, steering
// ---------------------------------------------------------------------------
class Main : public CBase_Main {
  int stepNo;
  int lbCount;
  int viewMode;
  int curInJ0, curInJ1;
  int curOutJ0, curOutJ1;
  int activeOutJ0, activeOutJ1;
  int coarseSeq;
  bool lbRequested;
  double t0, lastPrint;
  StepStats lastStats;
  std::string lastHud;
  SerialCoarseMg coarseMg;
  std::vector<double> coarseRhsScratch;
  std::vector<double> coarseSolScratch;

  std::string formatHud(const StepStats &s, double stepsPerSec) const {
    double pIn = s.nIn > 0 ? s.pInSum / s.nIn : 0.0;
    double pOut = s.nOut > 0 ? s.pOutSum / s.nOut : 0.0;
    double dP = pIn - pOut;
    char buf[200];
    snprintf(buf, sizeof(buf),
             "STEP %d T=%.2f MAXU=%.2f DIV=%.1E Q=%.3f/%.3f DP=%.2f FPS=%.1f LB=%d [%s]",
             stepNo, stepNo * dt, s.maxSpeed, s.maxDiv, s.qIn, s.qOut, dP,
             stepsPerSec, lbCount, viewModeName(viewMode));
    return std::string(buf);
  }

public:
  Main(CkArgMsg *m) {
    Nx = 192;
    Ny = 96;
    Tx = 8;
    Ty = 4;
    double Re = 800.0;
    uIn = 1.0;
    gammaUp = 0.18;
    dt = -1.0;
    omegaSor = 1.85;
    poissonIters = 60;
    useMg = 1;
    mgVcycles = 1;
    mgSmooth = 2;
    coarseGather = 1;
    statsEvery = -1;
    maxSteps = 0;
    lbPeriod = 0;
    initialView = VIEW_FLOW;
    showHud = 1;
    showTiles = 0;
    profFlag = 0;

    // Fractional defaults: lower-left inlet, bottom-wall baffle, lower-right outlet -> strong wake eddies
    double inY0 = 0.08, inY1 = 0.36;
    double outY0 = 0.08, outY1 = 0.34;
    double obsX0 = 0.25, obsX1 = 0.32, obsY = 0.46;

    for (int i = 1; i < m->argc; i++) {
      std::string a = m->argv[i];
      if (a == "-nx" && i + 1 < m->argc) { Nx = atoi(m->argv[++i]); }
      else if (a == "-ny" && i + 1 < m->argc) { Ny = atoi(m->argv[++i]); }
      else if (a == "-tx" && i + 1 < m->argc) { Tx = atoi(m->argv[++i]); }
      else if (a == "-ty" && i + 1 < m->argc) { Ty = atoi(m->argv[++i]); }
      else if (a == "-re" && i + 1 < m->argc) { Re = atof(m->argv[++i]); }
      else if (a == "-uin" && i + 1 < m->argc) { uIn = atof(m->argv[++i]); }
      else if (a == "-gamma" && i + 1 < m->argc) { gammaUp = atof(m->argv[++i]); }
      else if (a == "-dt" && i + 1 < m->argc) { dt = atof(m->argv[++i]); }
      else if (a == "-omega" && i + 1 < m->argc) { omegaSor = atof(m->argv[++i]); }
      else if (a == "-piters" && i + 1 < m->argc) { poissonIters = atoi(m->argv[++i]); }
      else if (a == "-mg" && i + 1 < m->argc) { useMg = atoi(m->argv[++i]); }
      else if (a == "-vcycles" && i + 1 < m->argc) { mgVcycles = std::max(1, atoi(m->argv[++i])); }
      else if (a == "-smooth" && i + 1 < m->argc) { mgSmooth = std::max(1, atoi(m->argv[++i])); }
      else if (a == "-coarse-gather" && i + 1 < m->argc) { coarseGather = atoi(m->argv[++i]); }
      else if (a == "-stats-every" && i + 1 < m->argc) { statsEvery = std::max(1, atoi(m->argv[++i])); }
      else if (a == "-steps" && i + 1 < m->argc) { maxSteps = atoi(m->argv[++i]); }
      else if (a == "-lb" && i + 1 < m->argc) { lbPeriod = atoi(m->argv[++i]); }
      else if (a == "-inlet" && i + 2 < m->argc) {
        inY0 = atof(m->argv[++i]); inY1 = atof(m->argv[++i]);
      } else if (a == "-outlet" && i + 2 < m->argc) {
        outY0 = atof(m->argv[++i]); outY1 = atof(m->argv[++i]);
      } else if (a == "-obs" && i + 3 < m->argc) {
        obsX0 = atof(m->argv[++i]); obsX1 = atof(m->argv[++i]); obsY = atof(m->argv[++i]);
      } else if (a == "-view" && i + 1 < m->argc) {
        std::string v = m->argv[++i];
        if (v == "speed") initialView = VIEW_SPEED;
        else if (v == "pressure") initialView = VIEW_PRESSURE;
        else if (v == "vorticity") initialView = VIEW_VORTICITY;
        else initialView = VIEW_FLOW;
      } else if (a == "-no-hud") { showHud = 0; }
      else if (a == "-show-tiles") { showTiles = 1; }
      else if (a == "-prof") { profFlag = 1; }
    }
    delete m;

    auto finiteOr = [](double v, double def) { return std::isfinite(v) ? v : def; };
    Re = finiteOr(Re, 800.0);
    uIn = std::max(1e-6, finiteOr(uIn, 1.0));
    gammaUp = std::clamp(finiteOr(gammaUp, 0.18), 0.0, 1.0);
    omegaSor = std::clamp(finiteOr(omegaSor, 1.85), 0.1, 1.99);
    if (!std::isfinite(dt)) dt = -1.0;
    inY0  = std::clamp(finiteOr(inY0,  0.08), 0.0, 1.0);
    inY1  = std::clamp(finiteOr(inY1,  0.36), 0.0, 1.0);
    outY0 = std::clamp(finiteOr(outY0, 0.08), 0.0, 1.0);
    outY1 = std::clamp(finiteOr(outY1, 0.34), 0.0, 1.0);
    obsX0 = std::clamp(finiteOr(obsX0, 0.25), 0.0, 1.0);
    obsX1 = std::clamp(finiteOr(obsX1, 0.32), 0.0, 1.0);
    obsY  = std::clamp(finiteOr(obsY,  0.46), 0.0, 1.0);

    if (Nx < 4 || Ny < 4 || Tx <= 0 || Ty <= 0)
      CkAbort("cfd2d: require Nx >= 4 (%d), Ny >= 4 (%d), Tx > 0 (%d), Ty > 0 (%d)", Nx, Ny, Tx, Ty);
    if (Nx % Tx != 0 || Ny % Ty != 0)
      CkAbort("cfd2d: Nx (%d) must divide by Tx (%d) and Ny (%d) by Ty (%d)", Nx, Tx, Ny, Ty);
    Bx = Nx / Tx;
    By = Ny / Ty;
    dh = 1.0 / (double)Ny;
    nu = (uIn * 1.0) / std::max(1.0, Re);

    if (statsEvery <= 0) {
      statsEvery = (maxSteps > 0 && maxSteps < 16) ? 1 : 4;
    }

    // Compute coarsest distributed MG dimensions (identical to FluidTile hierarchy)
    coarseBx = Bx;
    coarseBy = By;
    coarseStride = 1;
    if (useMg) {
      while (coarseBx >= 4 && coarseBy >= 4 && (coarseBx % 2 == 0) && (coarseBy % 2 == 0)) {
        coarseBx /= 2;
        coarseBy /= 2;
        coarseStride *= 2;
      }
    }
    coarseNx = Tx * coarseBx;
    coarseNy = Ty * coarseBy;

    // Conservative CFL + viscous stability timestep if not given
    if (dt <= 0.0) {
      double dtAdv = dh / std::max(0.1, 2.5 * uIn);
      double dtDiff = (dh * dh) / (4.0 * std::max(1e-9, nu));
      dt = 0.45 * std::min(dtAdv, dtDiff);
    }

    inletJ0 = std::clamp((int)std::round(inY0 * Ny), 1, Ny - 3);
    inletJ1 = std::clamp((int)std::round(inY1 * Ny), inletJ0 + 2, Ny - 1);
    outletJ0 = std::clamp((int)std::round(outY0 * Ny), 1, Ny - 3);
    outletJ1 = std::clamp((int)std::round(outY1 * Ny), outletJ0 + 2, Ny - 1);
    obsI0 = std::clamp((int)std::round(obsX0 * Nx), 2, std::max(2, Nx - 4));
    obsI1 = std::clamp((int)std::round(obsX1 * Nx), std::min(obsI0 + 2, Nx - 2), Nx - 2);
    obsH = std::clamp((int)std::round(obsY * Ny), 0, std::max(0, Ny - 4));

    mainProxy = thisProxy;
    stepNo = 0;
    lbCount = 0;
    viewMode = initialView;
    curInJ0 = inletJ0;
    curInJ1 = inletJ1;
    curOutJ0 = activeOutJ0 = outletJ0;
    curOutJ1 = activeOutJ1 = outletJ1;
    coarseSeq = 0;
    lbRequested = false;
    std::memset(&lastStats, 0, sizeof(lastStats));
    t0 = CkWallTimer();
    lastPrint = t0;
    lastHud = "STEP 0 STARTING...";

    if (useMg && coarseGather && coarseStride > 1) {
      coarseMg.init(coarseNx, coarseNy, coarseStride, dh * coarseStride, activeOutJ0, activeOutJ1);
      coarseRhsScratch.assign((size_t)coarseNx * coarseNy, 0.0);
      coarseSolScratch.assign((size_t)coarseNx * coarseNy, 0.0);
    }

    CkPrintf("cfd2d: %dx%d grid (%dx%d tiles of %dx%d), Re=%.0f, nu=%.5f, dt=%.6f, "
             "solver=%s(vc=%d,sm=%d,%s), statsEvery=%d, halos=CkRegion, PEs=%d\n",
             Nx, Ny, Tx, Ty, Bx, By, Re, nu, dt,
             useMg ? "MG-V" : "SOR", mgVcycles, mgSmooth,
             (useMg && coarseGather && coarseStride > 1) ? "gather-MG" : "dist-SOR",
             statsEvery, CkNumPes());
    CkPrintf("cfd2d: left inlet y=[%d,%d), right outlet y=[%d,%d), bottom obstacle x=[%d,%d) h=%d\n",
             inletJ0, inletJ1, outletJ0, outletJ1, obsI0, obsI1, obsH);

    tileRelay = CProxy_TileRelay::ckNew();
    CkArrayOptions opts(Tx, Ty);
    tiles = CProxy_FluidTile::ckNew(opts);
    vizRelay = CProxy_VizRelay::ckNew(Tx, Ty);

    // Use an unbound VizRelay array for liveViz reductions for two reasons:
    // (1) 3-arg liveVizInit on tiles directly would interleave asynchronous
    //     liveViz reductions with FluidTile's coarse-gather and metrics reductions
    //     in different orders on different elements;
    // (2) 4-arg liveVizInit binds LiveVizBoundElement to FluidTile, and because
    //     LiveVizBoundElement does not join blocking AtSync(), CkRegion migration
    //     aborts when a FluidTile migrates.
    liveVizConfig cfg(liveVizConfig::pix_color, true);
    liveVizInit(cfg, vizRelay, CkCallback(CkIndex_FluidTile::requestNextFrame(0), tiles));

    CcsRegisterHandler("pfieldInject", CkCallback(CkIndex_Main::ccsInject(NULL), thisProxy));
    CcsRegisterHandler("cfdInject", CkCallback(CkIndex_Main::ccsInject(NULL), thisProxy));
    CcsRegisterHandler("pfieldBalance", CkCallback(CkIndex_Main::ccsBalance(NULL), thisProxy));
    CcsRegisterHandler("cfdBalance", CkCallback(CkIndex_Main::ccsBalance(NULL), thisProxy));
    CcsRegisterHandler("cfdMetrics", CkCallback(CkIndex_Main::ccsMetrics(NULL), thisProxy));
    CcsRegisterHandler("cfdMode", CkCallback(CkIndex_Main::ccsMode(NULL), thisProxy));
    CcsRegisterHandler("cfdGeom", CkCallback(CkIndex_Main::ccsGeom(NULL), thisProxy));

    CkPrintf("cfd2d: CCS handlers ready (pfieldInject/cfdInject, pfieldBalance/cfdBalance, cfdMetrics, cfdMode, cfdGeom)\n");
    tiles.run();
  }

  void solveCoarse(CkReductionMsg *m) {
    const int cN = coarseNx * coarseNy;
    const int kind = *reinterpret_cast<const int *>(m->getData());
    const double *rhsPtr = nullptr;
    if (kind == 1) {
      const CoarseGridHdr *gh = reinterpret_cast<const CoarseGridHdr *>(m->getData());
      rhsPtr = reinterpret_cast<const double *>(gh + 1);
    } else {
      // Single-tile reduction (nMsg == 1 bypasses custom reducer)
      const CoarseTileHdr *th = reinterpret_cast<const CoarseTileHdr *>(m->getData());
      const double *src = reinterpret_cast<const double *>(th + 1);
      std::fill(coarseRhsScratch.begin(), coarseRhsScratch.end(), 0.0);
      const int x0 = th->tx * coarseBx;
      const int y0 = th->ty * coarseBy;
      for (int j = 0; j < coarseBy; j++)
        std::memcpy(&coarseRhsScratch[(y0 + j) * coarseNx + x0], &src[j * coarseBx],
                    (size_t)coarseBx * sizeof(double));
      rhsPtr = coarseRhsScratch.data();
    }

    coarseMg.updateOutlet(activeOutJ0, activeOutJ1);
    coarseMg.solve(rhsPtr, coarseSolScratch.data());
    coarseSeq = (coarseSeq % 30000) + 1;
    tileRelay.deliverCoarse(coarseSeq, cN, coarseSolScratch.data());
  }

  void stepMetrics(CkReductionMsg *m) {
    lastStats = *reinterpret_cast<const StepStats *>(m->getData());
    stepNo = lastStats.step;

    double now = CkWallTimer();
    double elapsed = std::max(1e-6, now - t0);
    double stepsPerSec = stepNo / elapsed;
    lastHud = formatHud(lastStats, stepsPerSec);

    bool isFinal = (maxSteps > 0 && stepNo >= maxSteps);
    if (isFinal || stepNo == 1 || (now - lastPrint >= 2.0) || (maxSteps > 0 && stepNo % std::max(1, maxSteps / 5) == 0)) {
      double pIn = lastStats.nIn > 0 ? lastStats.pInSum / lastStats.nIn : 0.0;
      double pOut = lastStats.nOut > 0 ? lastStats.pOutSum / lastStats.nOut : 0.0;
      CkPrintf("cfd2d: step %4d  t=%.3f  max|u|=%.4f  max|div|=%.3e  Qin=%.5f  Qout=%.5f  dP=%.4f  KE=%.5f  (%.1f steps/s)\n",
               stepNo, stepNo * dt, lastStats.maxSpeed, lastStats.maxDiv,
               lastStats.qIn, lastStats.qOut, pIn - pOut, lastStats.keSum, stepsPerSec);
      lastPrint = now;
    }

    if (isFinal) {
      CkPrintf("cfd2d: completed %d steps in %.3f s\n", stepNo, elapsed);
      CkExit();
      return;
    }

    int doLB = 0;
    if (lbRequested || (lbPeriod > 0 && stepNo % lbPeriod == 0)) {
      lbRequested = false;
      doLB = 1;
      lbCount++;
      CkPrintf("cfd2d: triggering AtSync load balance #%d at step %d\n", lbCount, stepNo);
    }
    activeOutJ0 = curOutJ0;
    activeOutJ1 = curOutJ1;
    tileRelay.deliverNextStep(stepNo, doLB, viewMode, curInJ0, curInJ1, curOutJ0, curOutJ1, lastHud);
  }

  static void snapAperture(double fyPhys, int &j0, int &j1) {
    if (!std::isfinite(fyPhys)) return;
    int w = std::clamp(j1 - j0, 2, Ny - 2);
    int cy = (int)std::round(std::clamp(fyPhys, 0.0, 1.0) * Ny);
    j0 = std::clamp(cy - w / 2, 1, Ny - 1 - w);
    j1 = j0 + w;
  }

  void ccsInject(CkCcsRequestMsg *m) {
    double fx = 0.25, fy = 0.5, sigma = 0.04;
    int count = 2000;
    if (m->length >= 28) {
      PUP_toNetwork_unpack p(m->data);
      p | fx; p | fy; p | sigma; p | count;
    }
    if (!std::isfinite(fx) || !std::isfinite(fy) || !std::isfinite(sigma)) {
      const char *err = "ignored non-finite inject parameters";
      CcsSendDelayedReply(m->reply, (int)std::strlen(err) + 1, err);
      delete m;
      return;
    }
    fx = std::clamp(fx, 0.0, 1.0);
    double fyPhys = std::clamp(1.0 - fy, 0.0, 1.0);
    sigma = std::clamp(sigma, 0.01, 0.25);

    char reply[180];
    int n = 0;
    if (fx <= 0.045) {
      snapAperture(fyPhys, curInJ0, curInJ1);
      n = snprintf(reply, sizeof(reply),
                   "inlet -> y=[%.2f,%.2f] | step %d div=%.1e Q=%.3f/%.3f",
                   curInJ0 / (double)Ny, curInJ1 / (double)Ny,
                   stepNo, lastStats.maxDiv, lastStats.qIn, lastStats.qOut);
    } else if (fx >= 0.955) {
      snapAperture(fyPhys, curOutJ0, curOutJ1);
      n = snprintf(reply, sizeof(reply),
                   "outlet -> y=[%.2f,%.2f] | step %d div=%.1e Q=%.3f/%.3f",
                   curOutJ0 / (double)Ny, curOutJ1 / (double)Ny,
                   stepNo, lastStats.maxDiv, lastStats.qIn, lastStats.qOut);
    } else {
      tiles.injectDye(fx, fyPhys, sigma, 1.0);
      n = snprintf(reply, sizeof(reply),
                   "dye at (%.2f,%.2f) | step %d div=%.1e Q=%.3f/%.3f",
                   fx, fyPhys, stepNo, lastStats.maxDiv, lastStats.qIn, lastStats.qOut);
    }
    CcsSendDelayedReply(m->reply, n + 1, reply);
    delete m;
  }

  void ccsBalance(CkCcsRequestMsg *m) {
    lbRequested = true;
    char reply[96];
    int n = snprintf(reply, sizeof(reply), "balancing after step %d (count=%d)", stepNo, lbCount + 1);
    CcsSendDelayedReply(m->reply, n + 1, reply);
    delete m;
  }

  void ccsMetrics(CkCcsRequestMsg *m) {
    double elapsed = std::max(1e-6, CkWallTimer() - t0);
    double pIn = lastStats.nIn > 0 ? lastStats.pInSum / lastStats.nIn : 0.0;
    double pOut = lastStats.nOut > 0 ? lastStats.pOutSum / lastStats.nOut : 0.0;
    char reply[384];
    int n = snprintf(reply, sizeof(reply),
                     "{\"step\":%d,\"t\":%.5f,\"maxSpeed\":%.6f,\"maxDiv\":%.6e,"
                     "\"qIn\":%.6f,\"qOut\":%.6f,\"dP\":%.6f,\"ke\":%.6f,"
                     "\"stepsPerSec\":%.2f,\"lbCount\":%d,\"view\":\"%s\","
                     "\"inlet\":[%.3f,%.3f],\"outlet\":[%.3f,%.3f]}\n",
                     stepNo, stepNo * dt, lastStats.maxSpeed, lastStats.maxDiv,
                     lastStats.qIn, lastStats.qOut, pIn - pOut, lastStats.keSum,
                     stepNo / elapsed, lbCount, viewModeName(viewMode),
                     curInJ0 / (double)Ny, curInJ1 / (double)Ny,
                     curOutJ0 / (double)Ny, curOutJ1 / (double)Ny);
    CcsSendDelayedReply(m->reply, n + 1, reply);
    delete m;
  }

  void ccsMode(CkCcsRequestMsg *m) {
    std::string req(m->data, m->length);
    while (!req.empty() && (req.back() == '\0' || req.back() == '\n' || req.back() == ' '))
      req.pop_back();
    if (req == "flow") viewMode = VIEW_FLOW;
    else if (req == "speed") viewMode = VIEW_SPEED;
    else if (req == "pressure") viewMode = VIEW_PRESSURE;
    else if (req == "vorticity") viewMode = VIEW_VORTICITY;
    else viewMode = (viewMode + 1) % 4;
    char reply[64];
    int n = snprintf(reply, sizeof(reply), "view=%s\n", viewModeName(viewMode));
    CcsSendDelayedReply(m->reply, n + 1, reply);
    delete m;
  }

  void ccsGeom(CkCcsRequestMsg *m) {
    std::string req(m->data, m->length);
    while (!req.empty() && (req.back() == '\0' || req.back() == '\n' || req.back() == ' '))
      req.pop_back();
    char which[32] = {0};
    double a = 0.0, b = 0.0;
    int parsed = sscanf(req.c_str(), "%31s %lf %lf", which, &a, &b);
    bool ok2 = (parsed == 2 && std::isfinite(a));
    bool ok3 = (parsed >= 3 && std::isfinite(a) && std::isfinite(b));
    if ((ok2 || ok3) && std::strcmp(which, "inlet") == 0) {
      if (ok2) {
        snapAperture(a, curInJ0, curInJ1);
      } else {
        double lo = std::clamp(a, 0.0, 1.0);
        double hi = std::clamp(b, 0.0, 1.0);
        curInJ0 = std::clamp((int)std::round(lo * Ny), 1, Ny - 3);
        curInJ1 = std::clamp((int)std::round(hi * Ny), curInJ0 + 2, Ny - 1);
      }
    } else if ((ok2 || ok3) && std::strcmp(which, "outlet") == 0) {
      if (ok2) {
        snapAperture(a, curOutJ0, curOutJ1);
      } else {
        double lo = std::clamp(a, 0.0, 1.0);
        double hi = std::clamp(b, 0.0, 1.0);
        curOutJ0 = std::clamp((int)std::round(lo * Ny), 1, Ny - 3);
        curOutJ1 = std::clamp((int)std::round(hi * Ny), curOutJ0 + 2, Ny - 1);
      }
    }
    char reply[128];
    int n = snprintf(reply, sizeof(reply), "inlet=[%.3f,%.3f] outlet=[%.3f,%.3f]\n",
                     curInJ0 / (double)Ny, curInJ1 / (double)Ny,
                     curOutJ0 / (double)Ny, curOutJ1 / (double)Ny);
    CcsSendDelayedReply(m->reply, n + 1, reply);
    delete m;
  }
};

// Coarse level storage for parallel Geometric Multigrid pressure solver
struct MgLevel {
  int bx = 0, by = 0, w = 0, h = 0, stride = 1;
  double dhL = 0.0;
  bool allFluid = false; // true iff zero solid cells in padded (w x h) AND not on east domain wall
  std::vector<uint8_t> solid;
  std::vector<double> u, f;

  void pup(PUP::er &er) {
    er | bx; er | by; er | w; er | h; er | stride; er | dhL; er | allFluid;
    er | solid; er | u; er | f;
  }
};

// ---------------------------------------------------------------------------
// TileRelay: per-PE CkGroup that relays high-frequency coarse-MG and nextStep
// broadcasts to local FluidTiles without retaining history in CkArray BcastQueue.
// ---------------------------------------------------------------------------
class FluidTile;

class TileRelay : public CBase_TileRelay {
  std::vector<FluidTile *> localTiles;
public:
  TileRelay() {}
  void add(FluidTile *t) {
    if (std::find(localTiles.begin(), localTiles.end(), t) == localTiles.end())
      localTiles.push_back(t);
  }
  void remove(FluidTile *t) {
    auto it = std::find(localTiles.begin(), localTiles.end(), t);
    if (it != localTiles.end()) {
      *it = localTiles.back();
      localTiles.pop_back();
    }
  }
  void deliverCoarse(int seq, int n, const double *sol);
  void deliverNextStep(int step, int doLB, int viewMode,
                       int inJ0, int inJ1, int outJ0, int outJ1,
                       const std::string &hudText);
};

// ---------------------------------------------------------------------------
// FluidTile: 2D staggered MAC subgrid driven by a migratable ck::coroutine
// ---------------------------------------------------------------------------
class FluidTile : public CBase_FluidTile {
  FluidTile_CORO_CODE

  int W, H; // (Bx + 2) x (By + 2)
  bool fineAllFluid; // true iff zero solid cells in padded (W x H) AND interior to domain
  std::vector<uint8_t> solid;
  std::vector<double> u, v, uStar, vStar, p, rhs, dye, dyeNext;
  std::vector<MgLevel> mg; // coarse levels 1..mg.size()

  // Double-buffered CkRegion / CkCounter / CkTarget halo transport
  CkRegion haloReg[2];
  CkCounter haloCtr[2];
  CkTarget outTgt[2][4];
  int targetsRecv;
  uint64_t haloRound;
  int haloParity;
  CMK_REFNUM_TYPE haloRef;

  // Non-pupped scratch (rebuilt in initTopology on unpack)
  size_t pieceOff[4];
  size_t pieceBytes[4];
  size_t slotTotalBytes;
  std::vector<double> sendBuf[2][4];
  std::vector<char> coarseLeafBuf;

  // Non-pupped phase profile accumulators (active only on tile (0,0) when -prof)
  double pTent = 0, pStarH = 0, pRhs = 0, pMgFM = 0, pMgCoarse = 0;
  double pPHalo = 0, pProj = 0, pVelH = 0, pDye = 0, pDyeH = 0, pStats = 0;
  double pT0 = 0;
  int pSteps = 0;
  inline bool isProf() const { return profFlag && thisIndex.x == 0 && thisIndex.y == 0 && step > 10; }

  // Coroutine state live across CK_WHEN sites (all pupped)
  int step;
  int piter;
  int mgCycle;
  int mgNumCycles;
  int mgLvl;
  int mgSweep;
  int coarseSeq;
  int doLBFlag;
  int curViewMode;
  int curInJ0, curInJ1, curOutJ0, curOutJ1;
  int nextInJ0, nextInJ1, nextOutJ0, nextOutJ1;
  int inletRampStart;
  int geomChangedStep;
  std::string curHudText;

  // Topology helpers
  bool hasWest, hasEast, hasSouth, hasNorth;
  int numNeighbors;

  inline int idx(int i, int j) const { return j * W + i; }
  inline int globI(int i) const { return thisIndex.x * Bx + (i - 1); }
  inline int globJ(int j) const { return thisIndex.y * By + (j - 1); }

  inline bool isInletRow(int gj) const { return gj >= curInJ0 && gj < curInJ1; }
  inline bool isOutletRow(int gj) const { return gj >= curOutJ0 && gj < curOutJ1; }
  inline bool isOutletRowLvl(int gJ, int stride) const {
    return (gJ + 1) * stride > curOutJ0 && gJ * stride < curOutJ1;
  }

  inline double inletVelocity(int gj, int curStep) const {
    if (!isInletRow(gj)) return 0.0;
    double s = (gj + 0.5 - curInJ0) / (double)std::max(1, curInJ1 - curInJ0);
    double prof = 4.0 * s * (1.0 - s);
    int ds = curStep - inletRampStart;
    double ramp = (ds <= 0) ? 0.0 :
        (inletRampStart == 0
             ? std::min(1.0, std::min(ds / 25.0, (ds * dt) / 0.04))
             : std::min(1.0, ds / 25.0));
    return uIn * ramp * std::max(0.0, prof);
  }

  inline double inletDye(int gj, int curStep) const {
    if (!isInletRow(gj)) return 0.0;
    double s = (gj + 0.5 - curInJ0) / (double)std::max(1, curInJ1 - curInJ0);
    double band = 0.5 + 0.5 * std::sin(2.0 * M_PI * 3.0 * s);
    double pulse = 0.75 + 0.25 * std::sin(30.0 * curStep * dt);
    return std::clamp(band * pulse, 0.0, 1.0);
  }

  void initTopology() {
    W = Bx + 2;
    H = By + 2;
    hasWest  = (thisIndex.x > 0);
    hasEast  = (thisIndex.x < Tx - 1);
    hasSouth = (thisIndex.y > 0);
    hasNorth = (thisIndex.y < Ty - 1);
    numNeighbors = (hasWest ? 1 : 0) + (hasEast ? 1 : 0) + (hasSouth ? 1 : 0) + (hasNorth ? 1 : 0);

    size_t maxWE = (size_t)(2 * By) * sizeof(double);
    size_t maxSN = (size_t)(2 * W) * sizeof(double);
    pieceBytes[DIR_WEST]  = maxWE;
    pieceBytes[DIR_EAST]  = maxWE;
    pieceBytes[DIR_SOUTH] = maxSN;
    pieceBytes[DIR_NORTH] = maxSN;

    size_t off = 0;
    for (int d = 0; d < 4; d++) {
      pieceOff[d] = off;
      off += align64(pieceBytes[d]);
    }
    slotTotalBytes = std::max(size_t(64), off);

    for (int pSlot = 0; pSlot < 2; pSlot++) {
      sendBuf[pSlot][DIR_WEST].resize(2 * By);
      sendBuf[pSlot][DIR_EAST].resize(2 * By);
      sendBuf[pSlot][DIR_SOUTH].resize(2 * W);
      sendBuf[pSlot][DIR_NORTH].resize(2 * W);
    }
    coarseLeafBuf.resize(sizeof(CoarseTileHdr) + (size_t)coarseBx * coarseBy * sizeof(double));
  }

  inline void beginHaloRound() {
    haloRound++;
    haloParity = (int)(haloRound & 1u);
    haloRef = (CMK_REFNUM_TYPE)((haloRound + 1u) >> 1);
  }

  inline const double *recvSlot(int pSlot, int dir) const {
    return reinterpret_cast<const double *>(
        static_cast<const char *>(haloReg[pSlot].data()) + pieceOff[dir]);
  }

  // ---- Boundary conditions on u, v (owned faces + outer domain ghosts) ----
  void applyVelocityBC(std::vector<double> &uf, std::vector<double> &vf) {
    if (!fineAllFluid) {
      for (int j = 1; j <= By; j++) {
        int gj = globJ(j);
        for (int i = 1; i <= Bx; i++) {
          bool isOutFace = (!hasEast && i == Bx && isOutletRow(gj) && !solid[idx(i, j)]);
          if (!isOutFace && (solid[idx(i, j)] || solid[idx(i + 1, j)])) uf[idx(i, j)] = 0.0;
          if (solid[idx(i, j)] || solid[idx(i, j + 1)]) vf[idx(i, j)] = 0.0;
        }
      }
    }
    if (!hasWest) {
      for (int j = 1; j <= By; j++) {
        int gj = globJ(j);
        if (isInletRow(gj) && !solid[idx(1, j)]) {
          uf[idx(0, j)] = inletVelocity(gj, step);
          vf[idx(0, j)] = -vf[idx(1, j)];
        } else {
          uf[idx(0, j)] = 0.0;
          vf[idx(0, j)] = -vf[idx(1, j)];
        }
      }
      uf[idx(0, 0)] = 0.0; uf[idx(0, By + 1)] = 0.0;
      vf[idx(0, 0)] = 0.0; vf[idx(0, By + 1)] = 0.0;
    }
    if (!hasEast) {
      for (int j = 1; j <= By; j++) {
        int gj = globJ(j);
        if (isOutletRow(gj) && !solid[idx(Bx, j)]) {
          uf[idx(Bx + 1, j)] = uf[idx(Bx, j)];
          vf[idx(Bx + 1, j)] = vf[idx(Bx, j)];
        } else {
          uf[idx(Bx, j)] = 0.0;
          uf[idx(Bx + 1, j)] = 0.0;
          vf[idx(Bx + 1, j)] = -vf[idx(Bx, j)];
        }
      }
      uf[idx(Bx + 1, 0)] = 0.0; uf[idx(Bx + 1, By + 1)] = 0.0;
      vf[idx(Bx + 1, 0)] = 0.0; vf[idx(Bx + 1, By + 1)] = 0.0;
    }
    if (!hasSouth) {
      for (int i = 0; i <= Bx + 1; i++) {
        vf[idx(i, 0)] = 0.0;
        uf[idx(i, 0)] = -uf[idx(i, 1)];
      }
    }
    if (!hasNorth) {
      for (int i = 0; i <= Bx + 1; i++) {
        vf[idx(i, By)] = 0.0;
        vf[idx(i, By + 1)] = 0.0;
        uf[idx(i, By + 1)] = -uf[idx(i, By)];
      }
    }
  }

  void applyDyeBC() {
    if (!hasWest) {
      for (int j = 1; j <= By; j++) {
        int gj = globJ(j);
        dye[idx(0, j)] = isInletRow(gj) ? inletDye(gj, step) : dye[idx(1, j)];
      }
    }
    if (!hasEast) {
      for (int j = 1; j <= By; j++) dye[idx(Bx + 1, j)] = dye[idx(Bx, j)];
    }
    if (!hasSouth) {
      for (int i = 1; i <= Bx; i++) dye[idx(i, 0)] = dye[idx(i, 1)];
    }
    if (!hasNorth) {
      for (int i = 1; i <= Bx; i++) dye[idx(i, By + 1)] = dye[idx(i, By)];
    }
  }

  // ---- Zero-scheduler-hop CkRegion / CkCounter halo put & unpack helpers ----
  // Every round is 4-neighbor symmetric (unused directions send 0-byte CkSignal)
  // so the two-buffer parity protocol is unconditionally race-free without barriers.

  void putVelWE(int pSlot) {
    if (hasWest) {
      double *b = sendBuf[pSlot][DIR_WEST].data();
      for (int j = 1; j <= By; j++) {
        b[j - 1] = u[idx(1, j)];
        b[By + j - 1] = v[idx(1, j)];
      }
      CkPut(outTgt[pSlot][DIR_WEST], b, (size_t)(2 * By) * sizeof(double));
    }
    if (hasEast) {
      double *b = sendBuf[pSlot][DIR_EAST].data();
      for (int j = 1; j <= By; j++) {
        b[j - 1] = u[idx(Bx, j)];
        b[By + j - 1] = v[idx(Bx, j)];
      }
      CkPut(outTgt[pSlot][DIR_EAST], b, (size_t)(2 * By) * sizeof(double));
    }
    if (hasSouth) CkSignal(outTgt[pSlot][DIR_SOUTH]);
    if (hasNorth) CkSignal(outTgt[pSlot][DIR_NORTH]);
  }

  void unpackVelWE(int pSlot) {
    if (hasWest) {
      const double *b = recvSlot(pSlot, DIR_WEST);
      for (int j = 1; j <= By; j++) {
        u[idx(0, j)] = b[j - 1];
        v[idx(0, j)] = b[By + j - 1];
      }
    }
    if (hasEast) {
      const double *b = recvSlot(pSlot, DIR_EAST);
      for (int j = 1; j <= By; j++) {
        u[idx(Bx + 1, j)] = b[j - 1];
        v[idx(Bx + 1, j)] = b[By + j - 1];
      }
    }
  }

  void putVelSN(int pSlot) {
    if (hasWest) CkSignal(outTgt[pSlot][DIR_WEST]);
    if (hasEast) CkSignal(outTgt[pSlot][DIR_EAST]);
    if (hasSouth) {
      double *b = sendBuf[pSlot][DIR_SOUTH].data();
      std::memcpy(b, &u[idx(0, 1)], (size_t)W * sizeof(double));
      std::memcpy(b + W, &v[idx(0, 1)], (size_t)W * sizeof(double));
      CkPut(outTgt[pSlot][DIR_SOUTH], b, (size_t)(2 * W) * sizeof(double));
    }
    if (hasNorth) {
      double *b = sendBuf[pSlot][DIR_NORTH].data();
      std::memcpy(b, &u[idx(0, By)], (size_t)W * sizeof(double));
      std::memcpy(b + W, &v[idx(0, By)], (size_t)W * sizeof(double));
      CkPut(outTgt[pSlot][DIR_NORTH], b, (size_t)(2 * W) * sizeof(double));
    }
  }

  void unpackVelSN(int pSlot) {
    if (hasSouth) {
      const double *b = recvSlot(pSlot, DIR_SOUTH);
      std::memcpy(&u[idx(0, 0)], b, (size_t)W * sizeof(double));
      std::memcpy(&v[idx(0, 0)], b + W, (size_t)W * sizeof(double));
    }
    if (hasNorth) {
      const double *b = recvSlot(pSlot, DIR_NORTH);
      std::memcpy(&u[idx(0, By + 1)], b, (size_t)W * sizeof(double));
      std::memcpy(&v[idx(0, By + 1)], b + W, (size_t)W * sizeof(double));
    }
  }

  void putStarEN(int pSlot) {
    if (hasWest) CkSignal(outTgt[pSlot][DIR_WEST]);
    if (hasEast) {
      double *b = sendBuf[pSlot][DIR_EAST].data();
      for (int j = 1; j <= By; j++) b[j - 1] = uStar[idx(Bx, j)];
      CkPut(outTgt[pSlot][DIR_EAST], b, (size_t)By * sizeof(double));
    }
    if (hasSouth) CkSignal(outTgt[pSlot][DIR_SOUTH]);
    if (hasNorth) {
      double *b = sendBuf[pSlot][DIR_NORTH].data();
      std::memcpy(b, &vStar[idx(1, By)], (size_t)Bx * sizeof(double));
      CkPut(outTgt[pSlot][DIR_NORTH], b, (size_t)Bx * sizeof(double));
    }
  }

  void unpackStarWS(int pSlot) {
    if (hasWest) {
      const double *b = recvSlot(pSlot, DIR_WEST);
      for (int j = 1; j <= By; j++) uStar[idx(0, j)] = b[j - 1];
    }
    if (hasSouth) {
      const double *b = recvSlot(pSlot, DIR_SOUTH);
      std::memcpy(&vStar[idx(1, 0)], b, (size_t)Bx * sizeof(double));
    }
  }

  void putScalar4(int pSlot, const double *f, int bx, int by, int w) {
    if (hasWest) {
      double *b = sendBuf[pSlot][DIR_WEST].data();
      for (int j = 1; j <= by; j++) b[j - 1] = f[j * w + 1];
      CkPut(outTgt[pSlot][DIR_WEST], b, (size_t)by * sizeof(double));
    }
    if (hasEast) {
      double *b = sendBuf[pSlot][DIR_EAST].data();
      for (int j = 1; j <= by; j++) b[j - 1] = f[j * w + bx];
      CkPut(outTgt[pSlot][DIR_EAST], b, (size_t)by * sizeof(double));
    }
    if (hasSouth) {
      double *b = sendBuf[pSlot][DIR_SOUTH].data();
      std::memcpy(b, &f[1 * w + 1], (size_t)bx * sizeof(double));
      CkPut(outTgt[pSlot][DIR_SOUTH], b, (size_t)bx * sizeof(double));
    }
    if (hasNorth) {
      double *b = sendBuf[pSlot][DIR_NORTH].data();
      std::memcpy(b, &f[by * w + 1], (size_t)bx * sizeof(double));
      CkPut(outTgt[pSlot][DIR_NORTH], b, (size_t)bx * sizeof(double));
    }
  }

  void unpackScalar4(int pSlot, double *f, int bx, int by, int w) {
    if (hasWest) {
      const double *b = recvSlot(pSlot, DIR_WEST);
      for (int j = 1; j <= by; j++) f[j * w + 0] = b[j - 1];
    }
    if (hasEast) {
      const double *b = recvSlot(pSlot, DIR_EAST);
      for (int j = 1; j <= by; j++) f[j * w + (bx + 1)] = b[j - 1];
    }
    if (hasSouth) {
      const double *b = recvSlot(pSlot, DIR_SOUTH);
      std::memcpy(&f[0 * w + 1], b, (size_t)bx * sizeof(double));
    }
    if (hasNorth) {
      const double *b = recvSlot(pSlot, DIR_NORTH);
      std::memcpy(&f[(by + 1) * w + 1], b, (size_t)bx * sizeof(double));
    }
  }

  // ---- Multigrid level helpers (lvl = 0 is fine grid p/rhs, lvl >= 1 is mg[lvl-1]) ----
  inline void mgLevelMeta(int lvl, int &bx, int &by, int &w, int &stride, double &dhL,
                          bool &allFluid, const std::vector<uint8_t> *&sol,
                          std::vector<double> *&uVec, std::vector<double> *&fVec) {
    if (lvl == 0) {
      bx = Bx; by = By; w = W; stride = 1; dhL = dh; allFluid = fineAllFluid;
      sol = &solid; uVec = &p; fVec = &rhs;
    } else {
      MgLevel &lv = mg[lvl - 1];
      bx = lv.bx; by = lv.by; w = lv.w; stride = lv.stride; dhL = lv.dhL; allFluid = lv.allFluid;
      sol = &lv.solid; uVec = &lv.u; fVec = &lv.f;
    }
  }

  void mgPutHalo(int pSlot, int lvl) {
    int bx, by, w, stride; double dhL; bool allFluid;
    const std::vector<uint8_t> *sol; std::vector<double> *uVec, *fVec;
    mgLevelMeta(lvl, bx, by, w, stride, dhL, allFluid, sol, uVec, fVec);
    putScalar4(pSlot, uVec->data(), bx, by, w);
  }

  void mgUnpackHalo(int pSlot, int lvl) {
    int bx, by, w, stride; double dhL; bool allFluid;
    const std::vector<uint8_t> *sol; std::vector<double> *uVec, *fVec;
    mgLevelMeta(lvl, bx, by, w, stride, dhL, allFluid, sol, uVec, fVec);
    unpackScalar4(pSlot, uVec->data(), bx, by, w);
  }

  // ---- Physics kernels (with branchless pure-fluid fast paths) ----

  void computeTentativeVelocity() {
    const double invH = 1.0 / dh;
    const double invH2 = invH * invH;
    const double gamma = gammaUp;
    const double dtLocal = dt;
    const double nuLocal = nu;

    const double * __restrict__ uP = u.data();
    const double * __restrict__ vP = v.data();
    double * __restrict__ usP = uStar.data();
    double * __restrict__ vsP = vStar.data();

    if (fineAllFluid) {
      // Pure-fluid interior tile: zero branches, SIMD-friendly
      for (int j = 1; j <= By; j++) {
        const int row = j * W;
        const int rowS = (j - 1) * W;
        const int rowN = (j + 1) * W;
        for (int i = 1; i <= Bx; i++) {
          const double uc = uP[row + i];
          const double ue = uP[row + i + 1];
          const double uw = uP[row + i - 1];
          const double un = uP[rowN + i];
          const double us = uP[rowS + i];

          const double uR = 0.5 * (uc + ue), uL = 0.5 * (uw + uc);
          const double du2dx = invH * ((uR * uR - uL * uL) +
              gamma * (std::abs(uR) * 0.5 * (uc - ue) - std::abs(uL) * 0.5 * (uw - uc)));

          const double vN = 0.5 * (vP[row + i] + vP[row + i + 1]);
          const double vS = 0.5 * (vP[rowS + i] + vP[rowS + i + 1]);
          const double uN = 0.5 * (uc + un), uS = 0.5 * (us + uc);
          const double duvdy = invH * ((vN * uN - vS * uS) +
              gamma * (std::abs(vN) * 0.5 * (uc - un) - std::abs(vS) * 0.5 * (us - uc)));

          const double lapU = (ue + uw + un + us - 4.0 * uc) * invH2;
          usP[row + i] = uc + dtLocal * (-du2dx - duvdy + nuLocal * lapU);
        }
      }
      for (int j = 1; j <= By; j++) {
        const int row = j * W;
        const int rowS = (j - 1) * W;
        const int rowN = (j + 1) * W;
        for (int i = 1; i <= Bx; i++) {
          const double vc = vP[row + i];
          const double vn = vP[rowN + i];
          const double vs = vP[rowS + i];
          const double ve = vP[row + i + 1];
          const double vw = vP[row + i - 1];

          const double uE = 0.5 * (uP[row + i] + uP[rowN + i]);
          const double uW = 0.5 * (uP[row + i - 1] + uP[rowN + i - 1]);
          const double vE = 0.5 * (vc + ve), vW = 0.5 * (vw + vc);
          const double duvdx = invH * ((uE * vE - uW * vW) +
              gamma * (std::abs(uE) * 0.5 * (vc - ve) - std::abs(uW) * 0.5 * (vw - vc)));

          const double vN = 0.5 * (vc + vn), vS = 0.5 * (vs + vc);
          const double dv2dy = invH * ((vN * vN - vS * vS) +
              gamma * (std::abs(vN) * 0.5 * (vc - vn) - std::abs(vS) * 0.5 * (vs - vc)));

          const double lapV = (ve + vw + vn + vs - 4.0 * vc) * invH2;
          vsP[row + i] = vc + dtLocal * (-duvdx - dv2dy + nuLocal * lapV);
        }
      }
      return;
    }

    // General path (tiles touching obstacle or outer domain boundary)
    for (int j = 1; j <= By; j++) {
      int gj = globJ(j);
      for (int i = 1; i <= Bx; i++) {
        bool isOutFace = (!hasEast && i == Bx && isOutletRow(gj) && !solid[idx(i, j)]);
        if (!isOutFace && (solid[idx(i, j)] || solid[idx(i + 1, j)])) {
          uStar[idx(i, j)] = 0.0;
          continue;
        }
        if (isOutFace) {
          double uc = u[idx(i, j)];
          double ul = u[idx(i - 1, j)];
          double dudx = (uc - ul) * invH;
          double un = solid[idx(i, j + 1)] ? -uc : u[idx(i, j + 1)];
          double us = solid[idx(i, j - 1)] ? -uc : u[idx(i, j - 1)];
          double d2udy2 = (un - 2.0 * uc + us) * invH2;
          uStar[idx(i, j)] = uc + dtLocal * (-std::max(0.0, uc) * dudx + nuLocal * d2udy2);
          continue;
        }

        double uc = u[idx(i, j)];
        double ue = u[idx(i + 1, j)];
        double uw = u[idx(i - 1, j)];
        double un = (solid[idx(i, j + 1)] || solid[idx(i + 1, j + 1)]) ? -uc : u[idx(i, j + 1)];
        double us = (solid[idx(i, j - 1)] || solid[idx(i + 1, j - 1)]) ? -uc : u[idx(i, j - 1)];

        double uR = 0.5 * (uc + ue), uL = 0.5 * (uw + uc);
        double du2dx = invH * ((uR * uR - uL * uL) +
            gamma * (std::abs(uR) * 0.5 * (uc - ue) - std::abs(uL) * 0.5 * (uw - uc)));

        double vN = 0.5 * (v[idx(i, j)] + v[idx(i + 1, j)]);
        double vS = 0.5 * (v[idx(i, j - 1)] + v[idx(i + 1, j - 1)]);
        double uN = 0.5 * (uc + un), uS = 0.5 * (us + uc);
        double duvdy = invH * ((vN * uN - vS * uS) +
            gamma * (std::abs(vN) * 0.5 * (uc - un) - std::abs(vS) * 0.5 * (us - uc)));

        double lapU = (ue + uw + un + us - 4.0 * uc) * invH2;
        uStar[idx(i, j)] = uc + dtLocal * (-du2dx - duvdy + nuLocal * lapU);
      }
    }

    for (int j = 1; j <= By; j++) {
      for (int i = 1; i <= Bx; i++) {
        if (solid[idx(i, j)] || solid[idx(i, j + 1)]) {
          vStar[idx(i, j)] = 0.0;
          continue;
        }
        double vc = v[idx(i, j)];
        double vn = v[idx(i, j + 1)];
        double vs = v[idx(i, j - 1)];
        double ve = (solid[idx(i + 1, j)] || solid[idx(i + 1, j + 1)]) ? -vc : v[idx(i + 1, j)];
        double vw = (solid[idx(i - 1, j)] || solid[idx(i - 1, j + 1)]) ? -vc : v[idx(i - 1, j)];

        double uE = 0.5 * (u[idx(i, j)] + u[idx(i, j + 1)]);
        double uW = 0.5 * (u[idx(i - 1, j)] + u[idx(i - 1, j + 1)]);
        double vE = 0.5 * (vc + ve), vW = 0.5 * (vw + vc);
        double duvdx = invH * ((uE * vE - uW * vW) +
            gamma * (std::abs(uE) * 0.5 * (vc - ve) - std::abs(uW) * 0.5 * (vw - vc)));

        double vN = 0.5 * (vc + vn), vS = 0.5 * (vs + vc);
        double dv2dy = invH * ((vN * vN - vS * vS) +
            gamma * (std::abs(vN) * 0.5 * (vc - vn) - std::abs(vS) * 0.5 * (vs - vc)));

        double lapV = (ve + vw + vn + vs - 4.0 * vc) * invH2;
        vStar[idx(i, j)] = vc + dtLocal * (-duvdx - dv2dy + nuLocal * lapV);
      }
    }

    applyVelocityBC(uStar, vStar);
  }

  void computePoissonRhs() {
    const double invHdt = 1.0 / (dh * dt);
    const double * __restrict__ usP = uStar.data();
    const double * __restrict__ vsP = vStar.data();
    double * __restrict__ rP = rhs.data();

    if (fineAllFluid) {
      for (int j = 1; j <= By; j++) {
        const int row = j * W;
        const int rowS = (j - 1) * W;
        for (int i = 1; i <= Bx; i++) {
          rP[row + i] = ((usP[row + i] - usP[row + i - 1]) +
                         (vsP[row + i] - vsP[rowS + i])) * invHdt;
        }
      }
      return;
    }

    for (int j = 1; j <= By; j++) {
      for (int i = 1; i <= Bx; i++) {
        if (solid[idx(i, j)]) {
          rhs[idx(i, j)] = 0.0;
          continue;
        }
        rhs[idx(i, j)] = ((uStar[idx(i, j)] - uStar[idx(i - 1, j)]) +
                          (vStar[idx(i, j)] - vStar[idx(i, j - 1)])) * invHdt;
      }
    }
  }

  // Red-Black GS / SOR half-sweep (color = 0 Red, 1 Black) with i += 2 stride & branchless fast path
  void mgSorSweep(int lvl, int color, double omega) {
    int bx, by, w, stride; double dhL; bool allFluid;
    const std::vector<uint8_t> *solP; std::vector<double> *uP, *fP;
    mgLevelMeta(lvl, bx, by, w, stride, dhL, allFluid, solP, uP, fP);
    double * __restrict__ uL = uP->data();
    const double * __restrict__ fL = fP->data();
    const double h2 = dhL * dhL;
    const int baseI = thisIndex.x * bx;
    const int baseJ = thisIndex.y * by;

    if (allFluid) {
      const double qh2 = 0.25 * h2;
      if (omega == 1.0) {
        for (int j = 1; j <= by; j++) {
          double * __restrict__ uRow = &uL[j * w];
          const double * __restrict__ uS = &uL[(j - 1) * w];
          const double * __restrict__ uN = &uL[(j + 1) * w];
          const double * __restrict__ fRow = &fL[j * w];
          int i0 = 1 + ((baseI + baseJ + (j - 1) + color) & 1);
          for (int i = i0; i <= bx; i += 2) {
            uRow[i] = 0.25 * (uRow[i - 1] + uRow[i + 1] + uS[i] + uN[i]) - qh2 * fRow[i];
          }
        }
      } else {
        const double om1 = 1.0 - omega;
        const double qom = 0.25 * omega;
        const double qomh2 = qom * h2;
        for (int j = 1; j <= by; j++) {
          double * __restrict__ uRow = &uL[j * w];
          const double * __restrict__ uS = &uL[(j - 1) * w];
          const double * __restrict__ uN = &uL[(j + 1) * w];
          const double * __restrict__ fRow = &fL[j * w];
          int i0 = 1 + ((baseI + baseJ + (j - 1) + color) & 1);
          for (int i = i0; i <= bx; i += 2) {
            uRow[i] = om1 * uRow[i] + qom * (uRow[i - 1] + uRow[i + 1] + uS[i] + uN[i]) - qomh2 * fRow[i];
          }
        }
      }
      return;
    }

    const uint8_t * __restrict__ sol = solP->data();
    for (int j = 1; j <= by; j++) {
      int gJ = baseJ + (j - 1);
      int row = j * w;
      int i0 = 1 + ((baseI + gJ + color) & 1);
      bool outRow = (!hasEast && isOutletRowLvl(gJ, stride));
      for (int i = i0; i <= bx; i += 2) {
        int k = row + i;
        if (sol[k]) {
          uL[k] = 0.0;
          continue;
        }
        double sum = 0.0, diag = 0.0;
        if (!sol[k - 1]) { sum += uL[k - 1]; diag += 1.0; }
        if (outRow && i == bx) {
          diag += 2.0;
        } else if (!sol[k + 1]) {
          sum += uL[k + 1]; diag += 1.0;
        }
        if (!sol[k - w]) { sum += uL[k - w]; diag += 1.0; }
        if (!sol[k + w]) { sum += uL[k + w]; diag += 1.0; }

        if (diag > 0.0) {
          double uGS = (sum - h2 * fL[k]) / diag;
          uL[k] = (1.0 - omega) * uL[k] + omega * uGS;
        }
      }
    }
  }

  // Fused residual computation + 2x2 conservative restriction (no intermediate res buffer)
  void mgComputeResidualAndRestrict(int fineLvl) {
    int bxF, byF, wF, strideF; double dhF; bool allFluidF;
    const std::vector<uint8_t> *solFP; std::vector<double> *uFP, *fFP;
    mgLevelMeta(fineLvl, bxF, byF, wF, strideF, dhF, allFluidF, solFP, uFP, fFP);
    const double * __restrict__ uF = uFP->data();
    const double * __restrict__ fF = fFP->data();
    const double invH2 = 1.0 / (dhF * dhF);

    MgLevel &lvC = mg[fineLvl];
    std::fill(lvC.u.begin(), lvC.u.end(), 0.0);
    std::fill(lvC.f.begin(), lvC.f.end(), 0.0);
    double * __restrict__ fC = lvC.f.data();

    if (allFluidF) {
      // Exact algebraic cancellation of internal 2x2 edges: half the flops, zero branches
      for (int J = 1; J <= lvC.by; J++) {
        const int fj = 2 * J - 1;
        const int rS = (fj - 1) * wF;
        const int r0 = fj * wF;
        const int r1 = (fj + 1) * wF;
        const int rN = (fj + 2) * wF;
        double * __restrict__ cRow = &fC[J * lvC.w];
        for (int I = 1; I <= lvC.bx; I++) {
          const int fi = 2 * I - 1;
          const double fSum = fF[r0 + fi] + fF[r0 + fi + 1] + fF[r1 + fi] + fF[r1 + fi + 1];
          const double uCtr = uF[r0 + fi] + uF[r0 + fi + 1] + uF[r1 + fi] + uF[r1 + fi + 1];
          const double uBnd = (uF[r0 + fi - 1] + uF[r1 + fi - 1]) +
                              (uF[r0 + fi + 2] + uF[r1 + fi + 2]) +
                              (uF[rS + fi]     + uF[rS + fi + 1]) +
                              (uF[rN + fi]     + uF[rN + fi + 1]);
          cRow[I] = 0.25 * (fSum - (uBnd - 2.0 * uCtr) * invH2);
        }
      }
      return;
    }

    const uint8_t * __restrict__ solF = solFP->data();
    const int baseJ = thisIndex.y * byF;
    auto cellRes = [&](int i, int j) -> double {
      int k = j * wF + i;
      if (solF[k]) return 0.0;
      double sum = 0.0, diag = 0.0;
      if (!solF[k - 1]) { sum += uF[k - 1]; diag += 1.0; }
      if (!hasEast && i == bxF && isOutletRowLvl(baseJ + j - 1, strideF)) {
        diag += 2.0;
      } else if (!solF[k + 1]) {
        sum += uF[k + 1]; diag += 1.0;
      }
      if (!solF[k - wF]) { sum += uF[k - wF]; diag += 1.0; }
      if (!solF[k + wF]) { sum += uF[k + wF]; diag += 1.0; }
      return fF[k] - (sum - diag * uF[k]) * invH2;
    };

    for (int J = 1; J <= lvC.by; J++) {
      int fj = 2 * J - 1;
      for (int I = 1; I <= lvC.bx; I++) {
        int cIdx = J * lvC.w + I;
        if (lvC.solid[cIdx]) continue;
        int fi = 2 * I - 1;
        fC[cIdx] = 0.25 * (cellRes(fi, fj) + cellRes(fi + 1, fj) +
                           cellRes(fi, fj + 1) + cellRes(fi + 1, fj + 1));
      }
    }
  }

  // Piecewise-constant prolongation from coarseLvl -> coarseLvl - 1
  void mgProlongate(int coarseLvl) {
    int bxF, byF, wF, strideF; double dhF; bool allFluidF;
    const std::vector<uint8_t> *solFP; std::vector<double> *uFP, *fFP;
    mgLevelMeta(coarseLvl - 1, bxF, byF, wF, strideF, dhF, allFluidF, solFP, uFP, fFP);
    double * __restrict__ uF = uFP->data();
    const MgLevel &lvC = mg[coarseLvl - 1];
    const double * __restrict__ uC = lvC.u.data();

    if (allFluidF) {
      for (int J = 1; J <= lvC.by; J++) {
        const int r0 = (2 * J - 1) * wF;
        const int r1 = (2 * J) * wF;
        const double * __restrict__ cRow = &uC[J * lvC.w];
        for (int I = 1; I <= lvC.bx; I++) {
          const double e = cRow[I];
          const int fi = 2 * I - 1;
          uF[r0 + fi]     += e;
          uF[r0 + fi + 1] += e;
          uF[r1 + fi]     += e;
          uF[r1 + fi + 1] += e;
        }
      }
      return;
    }

    const uint8_t * __restrict__ solF = solFP->data();
    for (int J = 1; J <= lvC.by; J++) {
      int fj = 2 * J - 1;
      for (int I = 1; I <= lvC.bx; I++) {
        int cIdx = J * lvC.w + I;
        if (lvC.solid[cIdx]) continue;
        double e = uC[cIdx];
        int fi = 2 * I - 1;
        int k0 = fj * wF + fi;
        int k1 = (fj + 1) * wF + fi;
        if (!solF[k0])     uF[k0]     += e;
        if (!solF[k0 + 1]) uF[k0 + 1] += e;
        if (!solF[k1])     uF[k1]     += e;
        if (!solF[k1 + 1]) uF[k1 + 1] += e;
      }
    }
  }

  void sorSweep(int color) { mgSorSweep(0, color, omegaSor); }

  void projectVelocity() {
    const double dtOverH = dt / dh;
    const double * __restrict__ pP = p.data();
    const double * __restrict__ usP = uStar.data();
    const double * __restrict__ vsP = vStar.data();
    double * __restrict__ uP = u.data();
    double * __restrict__ vP = v.data();

    if (fineAllFluid) {
      for (int j = 1; j <= By; j++) {
        const int row = j * W;
        const int rowN = (j + 1) * W;
        for (int i = 1; i <= Bx; i++) {
          const double pc = pP[row + i];
          uP[row + i] = usP[row + i] - dtOverH * (pP[row + i + 1] - pc);
          vP[row + i] = vsP[row + i] - dtOverH * (pP[rowN + i] - pc);
        }
      }
      return;
    }

    for (int j = 1; j <= By; j++) {
      int gj = globJ(j);
      for (int i = 1; i <= Bx; i++) {
        if (!hasEast && i == Bx && isOutletRow(gj) && !solid[idx(i, j)]) {
          u[idx(i, j)] = uStar[idx(i, j)] - dtOverH * (-2.0 * p[idx(i, j)]);
        } else if (!solid[idx(i, j)] && !solid[idx(i + 1, j)]) {
          u[idx(i, j)] = uStar[idx(i, j)] - dtOverH * (p[idx(i + 1, j)] - p[idx(i, j)]);
        } else {
          u[idx(i, j)] = 0.0;
        }

        if (!solid[idx(i, j)] && !solid[idx(i, j + 1)]) {
          v[idx(i, j)] = vStar[idx(i, j)] - dtOverH * (p[idx(i, j + 1)] - p[idx(i, j)]);
        } else {
          v[idx(i, j)] = 0.0;
        }
      }
    }
    applyVelocityBC(u, v);
  }

  void advectDye() {
    const double invH = 1.0 / dh;
    const double invH2 = invH * invH;
    const double kappa = 0.25 * nu;
    const double dtLocal = dt;
    applyDyeBC();

    if (fineAllFluid) {
      const double * __restrict__ dP = dye.data();
      double * __restrict__ dnP = dyeNext.data();
      const double * __restrict__ uP = u.data();
      const double * __restrict__ vP = v.data();
      for (int j = 1; j <= By; j++) {
        const int row = j * W;
        const int rowS = (j - 1) * W;
        const int rowN = (j + 1) * W;
        for (int i = 1; i <= Bx; i++) {
          const double c  = dP[row + i];
          const double cE = dP[row + i + 1];
          const double cW = dP[row + i - 1];
          const double cN = dP[rowN + i];
          const double cS = dP[rowS + i];

          const double uE = uP[row + i];
          const double uW = uP[row + i - 1];
          const double vN = vP[row + i];
          const double vS = vP[rowS + i];

          const double fE = uE >= 0.0 ? uE * c : uE * cE;
          const double fW = uW >= 0.0 ? uW * cW : uW * c;
          const double fN = vN >= 0.0 ? vN * c : vN * cN;
          const double fS = vS >= 0.0 ? vS * cS : vS * c;

          const double lap = (cE + cW + cN + cS - 4.0 * c) * invH2;
          const double cNew = c + dtLocal * (-((fE - fW) + (fN - fS)) * invH + kappa * lap);
          dnP[row + i] = std::clamp(cNew, 0.0, 1.5);
        }
      }
      dye.swap(dyeNext);
      return;
    }

    for (int j = 1; j <= By; j++) {
      for (int i = 1; i <= Bx; i++) {
        if (solid[idx(i, j)]) {
          dyeNext[idx(i, j)] = 0.0;
          continue;
        }
        double c = dye[idx(i, j)];
        double uE = u[idx(i, j)];
        double uW = u[idx(i - 1, j)];
        double vN = v[idx(i, j)];
        double vS = v[idx(i, j - 1)];

        double cE = solid[idx(i + 1, j)] ? c : dye[idx(i + 1, j)];
        double cW = (!hasWest && i == 1 && isInletRow(globJ(j)))
                        ? inletDye(globJ(j), step)
                        : (solid[idx(i - 1, j)] ? c : dye[idx(i - 1, j)]);
        double cN = solid[idx(i, j + 1)] ? c : dye[idx(i, j + 1)];
        double cS = solid[idx(i, j - 1)] ? c : dye[idx(i, j - 1)];

        double fE = uE >= 0.0 ? uE * c : uE * cE;
        double fW = uW >= 0.0 ? uW * cW : uW * c;
        double fN = vN >= 0.0 ? vN * c : vN * cN;
        double fS = vS >= 0.0 ? vS * cS : vS * c;

        double lap = (cE + cW + cN + cS - 4.0 * c) * invH2;
        double cNew = c + dtLocal * (-((fE - fW) + (fN - fS)) * invH + kappa * lap);
        dyeNext[idx(i, j)] = std::clamp(cNew, 0.0, 1.5);
      }
    }
    dye.swap(dyeNext);
    applyDyeBC();
  }

  StepStats computeStats() const {
    StepStats s{};
    s.step = step;
    s.minP = 1e300;
    s.maxP = -1e300;
    const double invH = 1.0 / dh;
    const double dh2 = dh * dh;
    double maxSpeed2 = 0.0;

    for (int j = 1; j <= By; j++) {
      int gj = globJ(j);
      for (int i = 1; i <= Bx; i++) {
        if (solid[idx(i, j)]) continue;
        s.fluidCells += 1.0;
        double uc = 0.5 * (u[idx(i - 1, j)] + u[idx(i, j)]);
        double vc = 0.5 * (v[idx(i, j - 1)] + v[idx(i, j)]);
        double spd2 = uc * uc + vc * vc;
        if (spd2 > maxSpeed2) maxSpeed2 = spd2;
        s.keSum += 0.5 * spd2 * dh2;

        double div = std::abs(((u[idx(i, j)] - u[idx(i - 1, j)]) +
                               (v[idx(i, j)] - v[idx(i, j - 1)])) * invH);
        if (div > s.maxDiv) s.maxDiv = div;

        double pij = p[idx(i, j)];
        if (pij < s.minP) s.minP = pij;
        if (pij > s.maxP) s.maxP = pij;

        if (!hasWest && i == 1 && isInletRow(gj)) {
          s.qIn += u[idx(0, j)] * dh;
          s.pInSum += pij;
          s.nIn += 1.0;
        }
        if (!hasEast && i == Bx && isOutletRow(gj)) {
          s.qOut += u[idx(Bx, j)] * dh;
          s.pOutSum += pij;
          s.nOut += 1.0;
        }
      }
    }
    s.maxSpeed = std::sqrt(maxSpeed2);
    return s;
  }

  void contributeCoarseRhs() {
    const MgLevel &lvC = mg.back();
    CoarseTileHdr *th = reinterpret_cast<CoarseTileHdr *>(coarseLeafBuf.data());
    th->kind = 0;
    th->tx = thisIndex.x;
    th->ty = thisIndex.y;
    th->pad = 0;
    double *dst = reinterpret_cast<double *>(th + 1);
    for (int J = 1; J <= lvC.by; J++) {
      std::memcpy(&dst[(J - 1) * lvC.bx], &lvC.f[J * lvC.w + 1],
                  (size_t)lvC.bx * sizeof(double));
    }
    contribute((int)coarseLeafBuf.size(), coarseLeafBuf.data(), coarseReducerType,
               CkCallback(CkReductionTarget(Main, solveCoarse), mainProxy));
  }

  void unpackCoarseSolution(const double *solFlat) {
    MgLevel &lvC = mg.back();
    const int x0 = thisIndex.x * lvC.bx;
    const int y0 = thisIndex.y * lvC.by;
    for (int J = 1; J <= lvC.by; J++) {
      std::memcpy(&lvC.u[J * lvC.w + 1], &solFlat[(y0 + J - 1) * coarseNx + x0],
                  (size_t)lvC.bx * sizeof(double));
    }
  }

public:
  void applyCoarseFromRelay(const double *solFlat) {
    unpackCoarseSolution(solFlat);
  }

  void applyNextStepFromRelay(int doLB, int viewMode,
                              int inJ0, int inJ1, int outJ0, int outJ1,
                              const std::string &hudText) {
    doLBFlag = doLB;
    curViewMode = viewMode;
    nextInJ0 = inJ0;
    nextInJ1 = inJ1;
    nextOutJ0 = outJ0;
    nextOutJ1 = outJ1;
    curHudText = hudText;
  }

  FluidTile() {
    usesAtSync = true;
    initTopology();
    if (TileRelay *r = tileRelay.ckLocalBranch()) r->add(this);

    solid.assign(W * H, 0);
    bool anySolid = false;
    for (int j = 0; j < H; j++) {
      for (int i = 0; i < W; i++) {
        uint8_t s = isSolidGlobal(globI(i), globJ(j)) ? 1 : 0;
        solid[idx(i, j)] = s;
        if (s) anySolid = true;
      }
    }
    fineAllFluid = (!anySolid && hasWest && hasEast && hasSouth && hasNorth);

    u.assign(W * H, 0.0);
    v.assign(W * H, 0.0);
    uStar.assign(W * H, 0.0);
    vStar.assign(W * H, 0.0);
    p.assign(W * H, 0.0);
    rhs.assign(W * H, 0.0);
    dye.assign(W * H, 0.0);
    dyeNext.assign(W * H, 0.0);

    // Build Multigrid coarse hierarchy while tile dimensions are divisible by 2 (down to >= 2x2)
    mg.clear();
    if (useMg) {
      int cbx = Bx, cby = By, cstride = 1;
      while (cbx >= 4 && cby >= 4 && (cbx % 2 == 0) && (cby % 2 == 0)) {
        cbx /= 2;
        cby /= 2;
        cstride *= 2;
        MgLevel lv;
        lv.bx = cbx;
        lv.by = cby;
        lv.w = cbx + 2;
        lv.h = cby + 2;
        lv.stride = cstride;
        lv.dhL = dh * cstride;
        lv.solid.assign(lv.w * lv.h, 0);
        bool lvAnySolid = false;
        for (int j = 0; j < lv.h; j++) {
          int gJ = thisIndex.y * lv.by + (j - 1);
          for (int i = 0; i < lv.w; i++) {
            int gI = thisIndex.x * lv.bx + (i - 1);
            uint8_t s = isSolidCoarseGlobal(gI, gJ, cstride) ? 1 : 0;
            lv.solid[j * lv.w + i] = s;
            if (s) lvAnySolid = true;
          }
        }
        lv.allFluid = (!lvAnySolid && hasWest && hasEast && hasSouth && hasNorth);
        lv.u.assign(lv.w * lv.h, 0.0);
        lv.f.assign(lv.w * lv.h, 0.0);
        mg.push_back(std::move(lv));
      }
    }

    // Set up double-buffered CkRegion + CkCounter for zero-scheduler-hop halos
    if (numNeighbors > 0) {
      for (int pSlot = 0; pSlot < 2; pSlot++) {
        haloReg[pSlot] = CkRegion::alloc(slotTotalBytes, CkRegion::SkipDeadContents);
        for (int d = 0; d < 4; d++) {
          haloReg[pSlot].addPiece(pieceOff[d], pieceBytes[d]);
        }
      }
      haloCtr[0] = CkCounter(numNeighbors,
                             CkCallback(CkIndex_FluidTile::haloReady0(NULL), thisProxy[thisIndex]));
      haloCtr[1] = CkCounter(numNeighbors,
                             CkCallback(CkIndex_FluidTile::haloReady1(NULL), thisProxy[thisIndex]));
    }
    targetsRecv = 0;
    haloRound = 0;
    haloParity = 0;
    haloRef = 0;

    step = 0;
    piter = 0;
    mgCycle = 0;
    mgNumCycles = 0;
    mgLvl = 0;
    mgSweep = 0;
    coarseSeq = 0;
    doLBFlag = 0;
    curViewMode = initialView;
    curInJ0 = nextInJ0 = inletJ0;
    curInJ1 = nextInJ1 = inletJ1;
    curOutJ0 = nextOutJ0 = outletJ0;
    curOutJ1 = nextOutJ1 = outletJ1;
    inletRampStart = 0;
    geomChangedStep = -100;
    curHudText = "STEP 0 STARTING...";
    applyVelocityBC(u, v);
  }

  FluidTile(CkMigrateMessage *m) : CBase_FluidTile(m) {}
  ~FluidTile() {
    if (TileRelay *r = tileRelay.ckLocalBranch()) r->remove(this);
  }

  void ckAboutToMigrate() override {
    if (TileRelay *r = tileRelay.ckLocalBranch()) r->remove(this);
    CBase_FluidTile::ckAboutToMigrate();
  }

  void ckJustMigrated() override {
    CBase_FluidTile::ckJustMigrated();
    if (TileRelay *r = tileRelay.ckLocalBranch()) r->add(this);
  }

  void pup(PUP::er &er) {
    if (er.isUnpacking()) initTopology();
    er | W; er | H; er | fineAllFluid;
    er | solid;
    er | u; er | v; er | uStar; er | vStar;
    er | p; er | rhs; er | dye; er | dyeNext;
    er | mg;
    if (numNeighbors > 0) {
      er | haloReg[0]; er | haloReg[1];
      er | haloCtr[0]; er | haloCtr[1];
      if (hasWest)  { er | outTgt[0][DIR_WEST];  er | outTgt[1][DIR_WEST];  }
      if (hasEast)  { er | outTgt[0][DIR_EAST];  er | outTgt[1][DIR_EAST];  }
      if (hasSouth) { er | outTgt[0][DIR_SOUTH]; er | outTgt[1][DIR_SOUTH]; }
      if (hasNorth) { er | outTgt[0][DIR_NORTH]; er | outTgt[1][DIR_NORTH]; }
    }
    er | targetsRecv;
    er | haloRound; er | haloParity; er | haloRef;
    er | step; er | piter; er | mgCycle; er | mgNumCycles; er | mgLvl; er | mgSweep;
    er | coarseSeq;
    er | doLBFlag; er | curViewMode;
    er | curInJ0; er | curInJ1; er | curOutJ0; er | curOutJ1;
    er | nextInJ0; er | nextInJ1; er | nextOutJ0; er | nextOutJ1;
    er | inletRampStart; er | geomChangedStep;
    er | curHudText;
  }

  // Receive neighbor's two parity CkTargets once during initialization
  void takeHaloTargets(int dir, CkTarget t0, CkTarget t1) {
    outTgt[0][dir] = t0;
    outTgt[1][dir] = t1;
    if (++targetsRecv == numNeighbors) {
      thisProxy(thisIndex.x, thisIndex.y).targetsReady();
    }
  }

  // Main time-marching loop as a migratable C++20 coroutine (ckcoro.h)
  ck::coroutine run() {
    CK_MIGRATABLE {
      if (TileRelay *r = tileRelay.ckLocalBranch()) r->add(this);
      // 0) Exchange CkTargets with cardinal neighbors once
      if (numNeighbors > 0) {
        if (hasWest) {
          auto nb = thisProxy(thisIndex.x - 1, thisIndex.y);
          nb.takeHaloTargets(DIR_EAST,
                             haloReg[0].target(DIR_WEST, haloCtr[0], nb),
                             haloReg[1].target(DIR_WEST, haloCtr[1], nb));
        }
        if (hasEast) {
          auto nb = thisProxy(thisIndex.x + 1, thisIndex.y);
          nb.takeHaloTargets(DIR_WEST,
                             haloReg[0].target(DIR_EAST, haloCtr[0], nb),
                             haloReg[1].target(DIR_EAST, haloCtr[1], nb));
        }
        if (hasSouth) {
          auto nb = thisProxy(thisIndex.x, thisIndex.y - 1);
          nb.takeHaloTargets(DIR_NORTH,
                             haloReg[0].target(DIR_SOUTH, haloCtr[0], nb),
                             haloReg[1].target(DIR_SOUTH, haloCtr[1], nb));
        }
        if (hasNorth) {
          auto nb = thisProxy(thisIndex.x, thisIndex.y + 1);
          nb.takeHaloTargets(DIR_SOUTH,
                             haloReg[0].target(DIR_NORTH, haloCtr[0], nb),
                             haloReg[1].target(DIR_NORTH, haloCtr[1], nb));
        }
        CK_WHEN(inbox::targetsReady());
      }

      // Initial velocity halo sync (W/E then S/N for exact corners)
      if (numNeighbors > 0) {
        beginHaloRound();
        putVelWE(haloParity);
        CK_WHEN_BLOCK(haloParity == 0 ? inbox::haloReady0(haloRef) : inbox::haloReady1(haloRef), hmsg) {
          delete hmsg;
        }
        unpackVelWE(haloParity);
        haloCtr[haloParity].rearm(numNeighbors);

        beginHaloRound();
        putVelSN(haloParity);
        CK_WHEN_BLOCK(haloParity == 0 ? inbox::haloReady0(haloRef) : inbox::haloReady1(haloRef), hmsg) {
          delete hmsg;
        }
        unpackVelSN(haloParity);
        haloCtr[haloParity].rearm(numNeighbors);
      }
      applyVelocityBC(u, v);

      for (step = 1; ; step++) {
        if (isProf()) { pT0 = CkWallTimer(); }

        // 1) Tentative velocity
        computeTentativeVelocity();
        if (isProf()) { double now = CkWallTimer(); pTent += now - pT0; pT0 = now; }

        // 2) Exchange uStar (W->E) and vStar (S->N) needed for divergence RHS
        if (numNeighbors > 0) {
          beginHaloRound();
          putStarEN(haloParity);
          CK_WHEN_BLOCK(haloParity == 0 ? inbox::haloReady0(haloRef) : inbox::haloReady1(haloRef), hmsg) {
            delete hmsg;
          }
          unpackStarWS(haloParity);
          haloCtr[haloParity].rearm(numNeighbors);
        }
        if (isProf()) { double now = CkWallTimer(); pStarH += now - pT0; pT0 = now; }
        computePoissonRhs();
        if (isProf()) { double now = CkWallTimer(); pRhs += now - pT0; pT0 = now; }

        // 3) Pressure Poisson solve: Geometric Multigrid V-cycle (or RB-SOR fallback)
        if (!mg.empty()) {
          mgNumCycles = (step <= 5 || (step - geomChangedStep) <= 4)
                            ? std::max(mgVcycles, 4) : mgVcycles;
          for (mgCycle = 0; mgCycle < mgNumCycles; mgCycle++) {
            // Descending leg: pre-smooth + fused residual/restrict
            for (mgLvl = 0; mgLvl < (int)mg.size(); mgLvl++) {
              for (mgSweep = 0; mgSweep < mgSmooth; mgSweep++) {
                // Skip halo sync before first Red sweep on coarse levels (lv.u is identically 0)
                if (numNeighbors > 0 && !(mgLvl > 0 && mgSweep == 0)) {
                  beginHaloRound();
                  mgPutHalo(haloParity, mgLvl);
                  CK_WHEN_BLOCK(haloParity == 0 ? inbox::haloReady0(haloRef) : inbox::haloReady1(haloRef), hmsg) {
                    delete hmsg;
                  }
                  mgUnpackHalo(haloParity, mgLvl);
                  haloCtr[haloParity].rearm(numNeighbors);
                }
                mgSorSweep(mgLvl, 0, 1.0);

                if (numNeighbors > 0) {
                  beginHaloRound();
                  mgPutHalo(haloParity, mgLvl);
                  CK_WHEN_BLOCK(haloParity == 0 ? inbox::haloReady0(haloRef) : inbox::haloReady1(haloRef), hmsg) {
                    delete hmsg;
                  }
                  mgUnpackHalo(haloParity, mgLvl);
                  haloCtr[haloParity].rearm(numNeighbors);
                }
                mgSorSweep(mgLvl, 1, 1.0);
              }

              // Sync halos before fused residual + restriction
              if (numNeighbors > 0) {
                beginHaloRound();
                mgPutHalo(haloParity, mgLvl);
                CK_WHEN_BLOCK(haloParity == 0 ? inbox::haloReady0(haloRef) : inbox::haloReady1(haloRef), hmsg) {
                  delete hmsg;
                }
                mgUnpackHalo(haloParity, mgLvl);
                haloCtr[haloParity].rearm(numNeighbors);
              }
              mgComputeResidualAndRestrict(mgLvl);
            }
            if (isProf()) { double now = CkWallTimer(); pMgFM += now - pT0; pT0 = now; }

            // Coarsest-grid solve: PE-0 gather + serial MG solve (default) or distributed SOR
            if (coarseGather) {
              coarseSeq = (coarseSeq % 30000) + 1;
              contributeCoarseRhs();
              CK_WHEN(inbox::coarseReady(coarseSeq), ck::coro::skip);
            } else {
              mgLvl = (int)mg.size();
              for (piter = 0; piter < poissonIters; piter++) {
                if (numNeighbors > 0 && piter > 0) {
                  beginHaloRound();
                  mgPutHalo(haloParity, mgLvl);
                  CK_WHEN_BLOCK(haloParity == 0 ? inbox::haloReady0(haloRef) : inbox::haloReady1(haloRef), hmsg) {
                    delete hmsg;
                  }
                  mgUnpackHalo(haloParity, mgLvl);
                  haloCtr[haloParity].rearm(numNeighbors);
                }
                mgSorSweep(mgLvl, 0, omegaSor);

                if (numNeighbors > 0) {
                  beginHaloRound();
                  mgPutHalo(haloParity, mgLvl);
                  CK_WHEN_BLOCK(haloParity == 0 ? inbox::haloReady0(haloRef) : inbox::haloReady1(haloRef), hmsg) {
                    delete hmsg;
                  }
                  mgUnpackHalo(haloParity, mgLvl);
                  haloCtr[haloParity].rearm(numNeighbors);
                }
                mgSorSweep(mgLvl, 1, omegaSor);
              }
            }
            if (isProf()) { double now = CkWallTimer(); pMgCoarse += now - pT0; pT0 = now; }

            // Ascending leg: prolongate + post-smooth
            for (mgLvl = (int)mg.size() - 1; mgLvl >= 0; mgLvl--) {
              mgProlongate(mgLvl + 1);
              for (mgSweep = 0; mgSweep < mgSmooth; mgSweep++) {
                if (numNeighbors > 0) {
                  beginHaloRound();
                  mgPutHalo(haloParity, mgLvl);
                  CK_WHEN_BLOCK(haloParity == 0 ? inbox::haloReady0(haloRef) : inbox::haloReady1(haloRef), hmsg) {
                    delete hmsg;
                  }
                  mgUnpackHalo(haloParity, mgLvl);
                  haloCtr[haloParity].rearm(numNeighbors);
                }
                mgSorSweep(mgLvl, 0, 1.0);

                if (numNeighbors > 0) {
                  beginHaloRound();
                  mgPutHalo(haloParity, mgLvl);
                  CK_WHEN_BLOCK(haloParity == 0 ? inbox::haloReady0(haloRef) : inbox::haloReady1(haloRef), hmsg) {
                    delete hmsg;
                  }
                  mgUnpackHalo(haloParity, mgLvl);
                  haloCtr[haloParity].rearm(numNeighbors);
                }
                mgSorSweep(mgLvl, 1, 1.0);
              }
            }
            if (isProf()) { double now = CkWallTimer(); pMgFM += now - pT0; pT0 = now; }
          }
        } else {
          for (piter = 0; piter < poissonIters; piter++) {
            if (numNeighbors > 0) {
              beginHaloRound();
              putScalar4(haloParity, p.data(), Bx, By, W);
              CK_WHEN_BLOCK(haloParity == 0 ? inbox::haloReady0(haloRef) : inbox::haloReady1(haloRef), hmsg) {
                delete hmsg;
              }
              unpackScalar4(haloParity, p.data(), Bx, By, W);
              haloCtr[haloParity].rearm(numNeighbors);
            }
            sorSweep(0);

            if (numNeighbors > 0) {
              beginHaloRound();
              putScalar4(haloParity, p.data(), Bx, By, W);
              CK_WHEN_BLOCK(haloParity == 0 ? inbox::haloReady0(haloRef) : inbox::haloReady1(haloRef), hmsg) {
                delete hmsg;
              }
              unpackScalar4(haloParity, p.data(), Bx, By, W);
              haloCtr[haloParity].rearm(numNeighbors);
            }
            sorSweep(1);
          }
        }

        // Final pressure halo exchange before velocity projection
        if (numNeighbors > 0) {
          beginHaloRound();
          putScalar4(haloParity, p.data(), Bx, By, W);
          CK_WHEN_BLOCK(haloParity == 0 ? inbox::haloReady0(haloRef) : inbox::haloReady1(haloRef), hmsg) {
            delete hmsg;
          }
          unpackScalar4(haloParity, p.data(), Bx, By, W);
          haloCtr[haloParity].rearm(numNeighbors);
        }
        if (isProf()) { double now = CkWallTimer(); pPHalo += now - pT0; pT0 = now; }

        // 4) Divergence-free velocity projection
        projectVelocity();
        if (isProf()) { double now = CkWallTimer(); pProj += now - pT0; pT0 = now; }

        // 5) Exchange updated velocity halos (W/E then S/N for exact corners & metrics)
        if (numNeighbors > 0) {
          beginHaloRound();
          putVelWE(haloParity);
          CK_WHEN_BLOCK(haloParity == 0 ? inbox::haloReady0(haloRef) : inbox::haloReady1(haloRef), hmsg) {
            delete hmsg;
          }
          unpackVelWE(haloParity);
          haloCtr[haloParity].rearm(numNeighbors);

          beginHaloRound();
          putVelSN(haloParity);
          CK_WHEN_BLOCK(haloParity == 0 ? inbox::haloReady0(haloRef) : inbox::haloReady1(haloRef), hmsg) {
            delete hmsg;
          }
          unpackVelSN(haloParity);
          haloCtr[haloParity].rearm(numNeighbors);
        }
        applyVelocityBC(u, v);
        if (isProf()) { double now = CkWallTimer(); pVelH += now - pT0; pT0 = now; }

        // 6) Advect passive dye and exchange its halo
        advectDye();
        if (isProf()) { double now = CkWallTimer(); pDye += now - pT0; pT0 = now; }
        if (numNeighbors > 0) {
          beginHaloRound();
          putScalar4(haloParity, dye.data(), Bx, By, W);
          CK_WHEN_BLOCK(haloParity == 0 ? inbox::haloReady0(haloRef) : inbox::haloReady1(haloRef), hmsg) {
            delete hmsg;
          }
          unpackScalar4(haloParity, dye.data(), Bx, By, W);
          haloCtr[haloParity].rearm(numNeighbors);
        }
        if (isProf()) { double now = CkWallTimer(); pDyeH += now - pT0; pT0 = now; }

        // 7) Periodic physics metrics reduction, live steering & optional AtSync LB
        if (step == 1 || (step % statsEvery == 0) ||
            (lbPeriod > 0 && step % lbPeriod == 0) ||
            (maxSteps > 0 && step == maxSteps)) {
          if (isProf() && maxSteps > 0 && step == maxSteps && pSteps > 0) {
            double tot = pTent + pStarH + pRhs + pMgFM + pMgCoarse + pPHalo + pProj + pVelH + pDye + pDyeH + pStats;
            double ms = 1000.0 / pSteps;
            CkPrintf("=== PHASE PROFILE (tile 0,0 over %d steady steps, %.2f ms/step) ===\n"
                     "  tentative_vel : %6.2f ms/step (%5.1f%%)\n"
                     "  star_halo     : %6.2f ms/step (%5.1f%%)\n"
                     "  poisson_rhs   : %6.2f ms/step (%5.1f%%)\n"
                     "  mg_fine+mid   : %6.2f ms/step (%5.1f%%)\n"
                     "  mg_coarse     : %6.2f ms/step (%5.1f%%)\n"
                     "  p_final_halo  : %6.2f ms/step (%5.1f%%)\n"
                     "  project_vel   : %6.2f ms/step (%5.1f%%)\n"
                     "  vel_halos     : %6.2f ms/step (%5.1f%%)\n"
                     "  advect_dye    : %6.2f ms/step (%5.1f%%)\n"
                     "  dye_halo      : %6.2f ms/step (%5.1f%%)\n"
                     "  stats+barrier : %6.2f ms/step (%5.1f%%)\n",
                     pSteps, tot * ms,
                     pTent * ms, 100 * pTent / tot,
                     pStarH * ms, 100 * pStarH / tot,
                     pRhs * ms, 100 * pRhs / tot,
                     pMgFM * ms, 100 * pMgFM / tot,
                     pMgCoarse * ms, 100 * pMgCoarse / tot,
                     pPHalo * ms, 100 * pPHalo / tot,
                     pProj * ms, 100 * pProj / tot,
                     pVelH * ms, 100 * pVelH / tot,
                     pDye * ms, 100 * pDye / tot,
                     pDyeH * ms, 100 * pDyeH / tot,
                     pStats * ms, 100 * pStats / tot);
          }
          {
            StepStats st = computeStats();
            contribute(sizeof(StepStats), &st, metricsReducerType,
                       CkCallback(CkReductionTarget(Main, stepMetrics), mainProxy));
          }
          CK_WHEN(inbox::nextStepReady(step), ck::coro::skip);

          if (nextInJ0 != curInJ0 || nextInJ1 != curInJ1 ||
              nextOutJ0 != curOutJ0 || nextOutJ1 != curOutJ1) {
            if (nextInJ0 != curInJ0 || nextInJ1 != curInJ1) {
              curInJ0 = nextInJ0;
              curInJ1 = nextInJ1;
              inletRampStart = step;
            }
            if (nextOutJ0 != curOutJ0 || nextOutJ1 != curOutJ1) {
              curOutJ0 = nextOutJ0;
              curOutJ1 = nextOutJ1;
            }
            geomChangedStep = step;
            applyVelocityBC(u, v);
            applyDyeBC();
          }

          if (doLBFlag) {
            AtSync();
            CK_WHEN(inbox::ResumeFromSync());
          }
        }
        if (isProf()) { double now = CkWallTimer(); pStats += now - pT0; pSteps++; }
      }
    }
  }

  void injectDye(double fx, double fyPhys, double sigma, double strength) {
    double cx = fx * Nx;
    double cy = fyPhys * Ny;
    double sx = std::max(1.5, sigma * Nx);
    double sy = std::max(1.5, sigma * Ny);
    for (int j = 1; j <= By; j++) {
      double dy = (globJ(j) + 0.5 - cy) / sy;
      for (int i = 1; i <= Bx; i++) {
        if (solid[idx(i, j)]) continue;
        double dx = (globI(i) + 0.5 - cx) / sx;
        double r2 = dx * dx + dy * dy;
        if (r2 < 9.0) {
          dye[idx(i, j)] = std::min(1.5, dye[idx(i, j)] + strength * std::exp(-0.5 * r2));
        }
      }
    }
  }

  void requestNextFrame(liveVizRequestMsg *m) {
    int wid = m->req.wid;
    int ht = m->req.ht;

    int imgCol = thisIndex.x;
    int imgRow = (Ty - 1) - thisIndex.y;

    int baseW = std::max(1, wid / Tx);
    int baseH = std::max(1, ht / Ty);
    int sx = imgCol * baseW;
    int sy = imgRow * baseH;
    int myW = (imgCol == Tx - 1) ? (wid - sx) : baseW;
    int myH = (imgRow == Ty - 1) ? (ht - sy) : baseH;
    if (myW <= 0 || myH <= 0) {
      vizRelay(thisIndex.x, thisIndex.y).depositTile(
          (int)sizeof(liveVizRequest), reinterpret_cast<const char *>(&m->req),
          0, 0, 0, 0, 0, nullptr);
      delete m;
      return;
    }

    std::vector<unsigned char> img(3 * myW * myH, 0);

    for (int pj = 0; pj < myH; pj++) {
      double yf = (1.0 - (pj + 0.5) / (double)myH) * By;
      int j = std::clamp((int)yf + 1, 1, By);
      int gj = globJ(j);

      for (int pi = 0; pi < myW; pi++) {
        double xf = ((pi + 0.5) / (double)myW) * Bx;
        int i = std::clamp((int)xf + 1, 1, Bx);

        unsigned char r = 0, g = 0, b = 0;
        if (solid[idx(i, j)]) {
          bool edge = (!solid[idx(i - 1, j)] || !solid[idx(i + 1, j)] ||
                       !solid[idx(i, j - 1)] || !solid[idx(i, j + 1)]);
          if (edge) { r = 175; g = 185; b = 198; }
          else      { r = 52;  g = 58;  b = 68;  }
        } else {
          double uc = 0.5 * (u[idx(i - 1, j)] + u[idx(i, j)]);
          double vc = 0.5 * (v[idx(i, j - 1)] + v[idx(i, j)]);
          double spd = std::sqrt(uc * uc + vc * vc);

          if (curViewMode == VIEW_SPEED) {
            speedColor(spd / std::max(0.1, 1.35 * uIn), r, g, b);
          } else if (curViewMode == VIEW_PRESSURE) {
            divergingColor(p[idx(i, j)] / std::max(0.05, 0.8 * uIn * uIn), r, g, b);
          } else if (curViewMode == VIEW_VORTICITY) {
            double dvdx = (v[idx(i + 1, j)] - v[idx(i - 1, j)]) / (2.0 * dh);
            double dudy = (u[idx(i, j + 1)] - u[idx(i, j - 1)]) / (2.0 * dh);
            double vort = dvdx - dudy;
            divergingColor(vort / std::max(1.0, 12.0 * uIn), r, g, b);
          } else {
            speedColor(spd / std::max(0.1, 1.5 * uIn), r, g, b);
            double d = std::clamp(dye[idx(i, j)], 0.0, 1.0);
            if (d > 0.01) {
              double dr = 255.0, dg = 160.0 + 95.0 * d, db = 55.0 + 185.0 * d * d;
              double a = std::clamp(0.85 * d, 0.0, 0.92);
              r = (unsigned char)((1.0 - a) * r + a * dr);
              g = (unsigned char)((1.0 - a) * g + a * dg);
              b = (unsigned char)((1.0 - a) * b + a * db);
            }
          }
        }

        if (!hasWest && pi < 6) {
          if (isInletRow(gj)) { r = 60; g = 235; b = 110; }
          else                { r = 115; g = 122; b = 135; }
        } else if (!hasEast && pi >= myW - 6) {
          if (isOutletRow(gj)) { r = 250; g = 140; b = 50; }
          else                 { r = 115; g = 122; b = 135; }
        }
        if ((!hasSouth && pj >= myH - 3) || (!hasNorth && pj < 3 && !showHud)) {
          r = 100; g = 105; b = 115;
        }
        if (showTiles && (pi == 0 || pj == 0)) {
          r = (unsigned char)((r + 90) / 2);
          g = (unsigned char)((g + 90) / 2);
          b = (unsigned char)((b + 90) / 2);
        }

        unsigned char *px = &img[3 * (pj * myW + pi)];
        px[0] = r; px[1] = g; px[2] = b;
      }
    }

    if (curViewMode == VIEW_FLOW || curViewMode == VIEW_SPEED) {
      int stride = std::max(6, Ny / 18);
      auto putPx = [&](int px, int py, unsigned char cr, unsigned char cg, unsigned char cb) {
        if (px < 0 || px >= myW || py < 0 || py >= myH) return;
        unsigned char *q = &img[3 * (py * myW + px)];
        q[0] = cr; q[1] = cg; q[2] = cb;
      };
      for (int j = 1; j <= By; j++) {
        int gj = globJ(j);
        if ((gj % stride) != stride / 2) continue;
        for (int i = 1; i <= Bx; i++) {
          int gi = globI(i);
          if ((gi % stride) != stride / 2) continue;
          if (solid[idx(i, j)]) continue;
          double uc = 0.5 * (u[idx(i - 1, j)] + u[idx(i, j)]);
          double vc = 0.5 * (v[idx(i, j - 1)] + v[idx(i, j)]);
          double spd = std::sqrt(uc * uc + vc * vc);
          if (spd < 0.008 * uIn) continue;

          int cx = (int)(((i - 0.5) / (double)Bx) * myW);
          int cy = (int)((1.0 - (j - 0.5) / (double)By) * myH);
          double maxLen = std::max(6.0, 0.80 * stride * (double)myW / (double)Bx);
          double len = std::min(maxLen, std::sqrt(spd / std::max(0.1, uIn)) * maxLen * 0.72);
          double dx = (uc / spd) * len;
          double dy = -(vc / spd) * len;
          int stepsLine = std::max(2, (int)std::ceil(len));
          for (int k = 0; k <= stepsLine; k++) {
            double f = (double)k / stepsLine;
            int px = (int)std::round(cx + f * dx);
            int py = (int)std::round(cy + f * dy);
            putPx(px, py, 240, 248, 255);
          }
          int txp = (int)std::round(cx + dx);
          int typ = (int)std::round(cy + dy);
          putPx(txp, typ, 255, 230, 90);
          putPx(txp + 1, typ, 255, 230, 90);
        }
      }
    }

    const int scale = (wid >= 720) ? 2 : 1;
    const int hudH = (scale == 2) ? 24 : 15;
    if (showHud && sy < hudH) {
      int pjEnd = std::min(myH, hudH - sy);
      for (int pj = 0; pj < pjEnd; pj++) {
        int gy = sy + pj;
        unsigned char br = (gy == hudH - 1) ? 70 : 14;
        unsigned char bg = (gy == hudH - 1) ? 85 : 18;
        unsigned char bb = (gy == hudH - 1) ? 105 : 28;
        for (int pi = 0; pi < myW; pi++) {
          unsigned char *px = &img[3 * (pj * myW + pi)];
          px[0] = br; px[1] = bg; px[2] = bb;
        }
      }
      const int xStart = 8;
      const int yStart = (scale == 2) ? 5 : 4;
      const int charAdv = 6 * scale;
      for (size_t ci = 0; ci < curHudText.size(); ci++) {
        int gx0 = xStart + (int)ci * charAdv;
        if (gx0 + 5 * scale < sx || gx0 >= sx + myW) continue;
        const uint8_t *rows = glyph5x7(curHudText[ci]);
        for (int r7 = 0; r7 < 7; r7++) {
          uint8_t bits = rows[r7];
          for (int c5 = 0; c5 < 5; c5++) {
            if (bits & (1u << (4 - c5))) {
              for (int dy = 0; dy < scale; dy++) {
                int pj = (yStart + r7 * scale + dy) - sy;
                if (pj < 0 || pj >= myH || sy + pj >= hudH - 1) continue;
                for (int dx = 0; dx < scale; dx++) {
                  int pi = (gx0 + c5 * scale + dx) - sx;
                  if (pi >= 0 && pi < myW) {
                    unsigned char *px = &img[3 * (pj * myW + pi)];
                    px[0] = 240; px[1] = 248; px[2] = 255;
                  }
                }
              }
            }
          }
        }
      }
    }

    vizRelay(thisIndex.x, thisIndex.y).depositTile(
        (int)sizeof(liveVizRequest), reinterpret_cast<const char *>(&m->req),
        sx, sy, myW, myH, (int)img.size(), img.data());
    delete m;
  }
};

void TileRelay::deliverCoarse(int seq, int n, const double *sol) {
  (void)n;
  std::vector<FluidTile *> snap = localTiles;
  for (FluidTile *t : snap) {
    t->applyCoarseFromRelay(sol);
    tiles(t->thisIndex.x, t->thisIndex.y).coarseReady(seq);
  }
}

void TileRelay::deliverNextStep(int step, int doLB, int viewMode,
                                int inJ0, int inJ1, int outJ0, int outJ1,
                                const std::string &hudText) {
  std::vector<FluidTile *> snap = localTiles;
  for (FluidTile *t : snap) {
    t->applyNextStepFromRelay(doLB, viewMode, inJ0, inJ1, outJ0, outJ1, hudText);
    tiles(t->thisIndex.x, t->thisIndex.y).nextStepReady(step);
  }
}

class VizRelay : public CBase_VizRelay {
public:
  VizRelay() { setMigratable(false); }
  VizRelay(CkMigrateMessage *m) : CBase_VizRelay(m) {}
  void depositTile(int reqLen, const char *reqBytes,
                   int sx, int sy, int myW, int myH,
                   int imgLen, const unsigned char *img) {
    (void)reqLen;
    liveVizRequest req;
    std::memcpy(&req, reqBytes, sizeof(req));
    liveVizDeposit(req, sx, sy, myW, myH, imgLen > 0 ? img : nullptr, this);
  }
};

#include "cfd2d.def.h"
