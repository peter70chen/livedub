"""Coexistence guard (REVIEW-OPUS B1). Strictly read-only towards other processes:
it reads kernel accounting for llama-server and never calls, signals or configures it."""
from __future__ import annotations

import ctypes
import os
import re
import subprocess
import time
from collections import deque
from dataclasses import dataclass

from .memory import CAP, GIB

FOOTPRINT_UNLOAD = CAP - GIB    # drop the voice model and caches; memory.py enforces the cap itself


class _Rusage(ctypes.Structure):  # struct rusage_info_v4, <sys/resource.h>
    _fields_ = [("uuid", ctypes.c_uint8 * 16)] + [(n, ctypes.c_uint64) for n in (
        "user", "system", "pkg_idle", "interrupt", "pageins", "wired", "resident", "footprint",
        "start_abs", "exit_abs", "child_user", "child_system", "child_pkg_idle", "child_interrupt",
        "child_pageins", "child_elapsed", "disk_read", "disk_written", "qos_default", "qos_maintenance",
        "qos_background", "qos_utility", "qos_legacy", "qos_initiated", "qos_interactive", "billed_system",
        "serviced_system", "logical_writes", "lifetime_max_footprint", "instructions", "cycles",
        "billed_energy", "serviced_energy", "interval_max_footprint", "runnable")]


class _Timebase(ctypes.Structure):
    _fields_ = [("numer", ctypes.c_uint32), ("denom", ctypes.c_uint32)]


class Mac:
    """Raw readings. Replaced by a fake in tests."""

    def __init__(self):
        self.lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        tb = _Timebase()
        self.lib.mach_timebase_info(ctypes.byref(tb))
        self.scale = tb.numer / tb.denom / 1e9
        self._qwen = (0, -1e9)

    def _rusage(self, pid: int) -> _Rusage | None:
        r = _Rusage()
        return r if self.lib.proc_pid_rusage(pid, 4, ctypes.byref(r)) == 0 else None

    def footprint(self, pid: int) -> int:
        r = self._rusage(pid)
        return r.footprint if r else 0

    def peak(self, pid: int) -> int:
        """Highest footprint the kernel ever saw, however short."""
        r = self._rusage(pid)
        return r.lifetime_max_footprint if r else 0

    def tart_vms(self) -> int:
        out = subprocess.run(["/bin/ps", "-axo", "args="], capture_output=True, text=True).stdout
        return count_tart_vms(out)

    def qwen_cpu(self) -> float | None:
        """Cumulative CPU seconds of llama-server, None when it is not running."""
        pid, looked = self._qwen
        r = self._rusage(pid) if pid else None
        if r is None and time.monotonic() - looked > 15:
            out = subprocess.run(["/usr/bin/pgrep", "-x", "llama-server"], capture_output=True, text=True).stdout.split()
            pid = int(out[0]) if out else 0
            self._qwen = (pid, time.monotonic())
            r = self._rusage(pid) if pid else None
        return (r.user + r.system) * self.scale if r else None

    def pageins(self) -> int:
        out = subprocess.run(["/usr/bin/vm_stat"], capture_output=True, text=True).stdout
        m = re.search(r"Pageins:\s+(\d+)", out)
        return int(m.group(1)) if m else 0

    def pressure(self) -> int:
        """1 normal, 2 warning, 4 critical"""
        v, n = ctypes.c_int(0), ctypes.c_size_t(4)
        ok = self.lib.sysctlbyname(b"kern.memorystatus_vm_pressure_level", ctypes.byref(v), ctypes.byref(n), None, 0)
        return v.value if ok == 0 else 1


def count_tart_vms(ps: str) -> int:
    """Running VMs in the output of `ps -axo args=`. One is fine; a second is not."""
    return sum(1 for line in ps.splitlines()
               if re.match(r"(?:/\S*/)?tart\s+run\s", line.strip() + " "))


@dataclass(frozen=True, slots=True)
class Reading:
    reason: str | None       # why voice must stay off, None when it may run
    unload: bool             # free the voice model now
    refuse: bool             # accept no new sessions
    fatal: bool              # over the cap: restart the worker at once
    footprint: int
    pageins_per_s: float
    qwen_cpu: float
    pressure: int
    peak: int = 0            # highest footprint since the worker started
    heavy: str | None = None # same as `reason`, for the 3.4 GiB voice; it has to wait longer


class Guard:
    QWEN_BUSY = 0.05         # CPU cores: idle <= 0.003, generating 0.08-0.37 (docs/P0.md)
    PAGEINS = 4000           # 16 KiB pages per second = 62 MiB/s re-read from disk
    CLEAR_AFTER = 10.0
    # Reloading the heavy voice is what raises the pressure again, so it waits longer after each
    # memory suspension in a row. QUIET seconds without one start over.
    MEMORY_WAIT = (60.0, 180.0, 600.0)
    QUIET = 1200.0
    VM_EVERY = 30.0          # seconds between looks for a second Tart VM

    def __init__(self, source=None, pids=None, clock=time.monotonic):
        self.source = source or Mac()
        self.pids = pids or (lambda: [os.getpid(), os.getppid()])
        self.clock = clock
        self._last: tuple[float, float | None, int] | None = None
        self._busy: deque[bool] = deque(maxlen=2)
        self._paging: deque[bool] = deque(maxlen=3)
        self._reason: str | None = None
        self._clear_since: float | None = None
        self._peak = CAP         # peaks above this have not been acted on yet
        self._vms, self._vms_at = 0, -1e9
        self._memory_trips = 0
        self._memory_at = -1e9
        self._hold_until = -1e9

    def poll(self) -> Reading:
        s, now = self.source, self.clock()
        cpu, pageins, pressure = s.qwen_cpu(), s.pageins(), s.pressure()
        footprint, peak = self.footprint(), sum(s.peak(p) for p in self.pids())
        if now - self._vms_at >= self.VM_EVERY:
            self._vms, self._vms_at = s.tart_vms(), now
        load = rate = 0.0
        if self._last and now > self._last[0]:
            dt = now - self._last[0]
            if cpu is not None and self._last[1] is not None:
                load = max(0.0, cpu - self._last[1]) / dt
            rate = max(0, pageins - self._last[2]) / dt
        self._last = (now, cpu, pageins)
        self._busy.append(load > self.QWEN_BUSY)
        self._paging.append(rate > self.PAGEINS)

        reason = None
        spike, self._peak = peak > self._peak, max(peak, self._peak)
        if self._vms >= 2:
            reason = "second_vm"
        elif pressure >= 2 or footprint > FOOTPRINT_UNLOAD or spike:
            reason = "memory"
        elif all(self._paging) and len(self._paging) == 3:
            reason = "paging"
        elif all(self._busy) and len(self._busy) == 2:
            reason = "qwen_busy"
        if reason == "memory":
            if now - self._memory_at > self.QUIET:
                self._memory_trips = 0
            if self._reason != "memory" and now >= self._hold_until:
                self._memory_trips += 1
            self.hold()
        if reason:
            self._reason, self._clear_since = reason, None
        elif self._reason and not (self._busy[-1] or self._paging[-1]):
            self._clear_since = self._clear_since or now
            if now - self._clear_since >= self.CLEAR_AFTER:
                self._reason = None
        else:
            self._clear_since = None
        heavy = self._reason or ("memory" if now < self._hold_until else None)
        return Reading(self._reason, self._reason in ("memory", "second_vm"), footprint > FOOTPRINT_UNLOAD or pressure >= 4,
                       footprint > CAP, footprint, rate, load, pressure, peak, heavy)

    def footprint(self) -> int:
        return sum(self.source.footprint(p) for p in self.pids())

    def hold(self) -> None:
        """The heavy voice did not fit: do not try again right away."""
        now = self.clock()
        self._memory_at = now
        self._hold_until = now + self.MEMORY_WAIT[min(max(self._memory_trips, 1), len(self.MEMORY_WAIT)) - 1]
