# cfd2d: 2D incompressible Navier-Stokes demonstration program for appSpector.
# Point CHARM_HOME at a Charm++ 9.0 (reconverse) build with liveViz
# (TARGET=LIBS), CommonLBs, and tracing (--enable-tracing).
UNAME := $(shell uname -s)-$(shell uname -m)
ifeq ($(UNAME),Darwin-arm64)
  ARCH ?= reconverse-darwin-arm8
else ifeq ($(UNAME),Linux-x86_64)
  ARCH ?= reconverse-linux-x86_64
else
  ARCH ?= reconverse-linux-arm8
endif
REPO := $(abspath $(dir $(lastword $(MAKEFILE_LIST)))/../..)
CHARM_HOME ?= $(REPO)/charm-wt/$(ARCH)
CHARMC = $(CHARM_HOME)/bin/charmc $(OPTS)
# Keep default flags portable across login/compute CPUs; opt into -march=native
# or -mcpu=native via ARCH_FLAGS when login and compute microarchitectures match.
ARCH_FLAGS ?=
OPT_FLAGS ?= -O3 $(ARCH_FLAGS) -fno-math-errno -fno-trapping-math
# libmoduleliveViz.dep asks for -ljpeg; MacPorts keeps it in /opt/local/lib
EXTRA_LDFLAGS ?= $(shell [ -d /opt/local/lib ] && echo -L/opt/local/lib)

all: cfd2d

cfd2d: cfd2d.o
	$(CHARMC) -language charm++ -module liveViz -module CommonLBs -tracemode utilization -balancer GreedyRefineLB $(EXTRA_LDFLAGS) -o $@ cfd2d.o

cfd2d.o: cfd2d.C cfd2d.decl.h cfd2d.def.h
	$(CHARMC) -std=c++20 $(OPT_FLAGS) -c cfd2d.C

cfd2d.decl.h cfd2d.def.h: cfd2d.ci
	$(CHARMC) cfd2d.ci

clean:
	rm -f cfd2d cfd2d.o cfd2d.decl.h cfd2d.def.h charmrun *.log *.util.sts

.PHONY: all clean
