"""Graphics memory and GPU load of one process, from the Windows performance counters
that Task Manager shows (no admin rights): dedicated and shared GPU memory, and the
utilization of each engine type (3D, Copy, VideoDecode, ...) since the previous sample.

    python gpu.py --pid 1234 --seconds 5
"""
import argparse
import collections
import ctypes
import sys
import time
from ctypes import wintypes

pdh = ctypes.WinDLL("pdh")
PDH_FMT_DOUBLE = 0x200
PDH_MORE_DATA = 0x800007D2


class PDH_FMT_COUNTERVALUE_ITEM_W(ctypes.Structure):
    _fields_ = [("szName", wintypes.LPWSTR), ("CStatus", wintypes.DWORD), ("doubleValue", ctypes.c_double)]


pdh.PdhOpenQueryW.argtypes = [wintypes.LPCWSTR, ctypes.c_size_t, ctypes.POINTER(ctypes.c_void_p)]
pdh.PdhAddEnglishCounterW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR, ctypes.c_size_t,
                                      ctypes.POINTER(ctypes.c_void_p)]
pdh.PdhCollectQueryData.argtypes = [ctypes.c_void_p]
pdh.PdhGetFormattedCounterArrayW.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                                             ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
pdh.PdhCloseQuery.argtypes = [ctypes.c_void_p]
for f in (pdh.PdhOpenQueryW, pdh.PdhAddEnglishCounterW, pdh.PdhCollectQueryData,
          pdh.PdhGetFormattedCounterArrayW, pdh.PdhCloseQuery):
    f.restype = wintypes.DWORD


class GpuCounters:
    """Call sample() now and then; engine utilization covers the time since the previous call."""

    def __init__(self, pid):
        self.query = ctypes.c_void_p()
        if pdh.PdhOpenQueryW(None, 0, ctypes.byref(self.query)):
            raise OSError("PdhOpenQuery failed")
        self.counters = {}
        for key, path in (("dedicated", rf"\GPU Process Memory(pid_{pid}_*)\Dedicated Usage"),
                          ("shared", rf"\GPU Process Memory(pid_{pid}_*)\Shared Usage"),
                          ("engine", rf"\GPU Engine(pid_{pid}_*)\Utilization Percentage")):
            counter = ctypes.c_void_p()
            if pdh.PdhAddEnglishCounterW(self.query, path, 0, ctypes.byref(counter)) == 0:
                self.counters[key] = counter
        pdh.PdhCollectQueryData(self.query)

    def _values(self, counter):
        size, count = wintypes.DWORD(0), wintypes.DWORD(0)
        status = pdh.PdhGetFormattedCounterArrayW(counter, PDH_FMT_DOUBLE, ctypes.byref(size), ctypes.byref(count), None)
        if status != PDH_MORE_DATA:
            return []
        buffer = ctypes.create_string_buffer(size.value)
        if pdh.PdhGetFormattedCounterArrayW(counter, PDH_FMT_DOUBLE, ctypes.byref(size), ctypes.byref(count), buffer):
            return []
        items = ctypes.cast(buffer, ctypes.POINTER(PDH_FMT_COUNTERVALUE_ITEM_W))
        return [(items[i].szName, items[i].doubleValue) for i in range(count.value) if items[i].CStatus in (0, 1)]

    def sample(self):
        """{"gpu_dedicated_mb", "gpu_shared_mb", "gpu_engine_pct": {engine type: % of the busiest engine}};
        values are None when the counters are missing (old driver, or no GPU work yet)."""
        if not self.counters or pdh.PdhCollectQueryData(self.query):
            return {"gpu_dedicated_mb": None, "gpu_shared_mb": None, "gpu_engine_pct": {}}
        result = {}
        for key in ("dedicated", "shared"):
            values = self._values(self.counters[key]) if key in self.counters else []
            result[f"gpu_{key}_mb"] = round(sum(v for _, v in values) / 2**20, 1) if values else None
        engines = collections.defaultdict(float)
        for name, value in self._values(self.counters["engine"]) if "engine" in self.counters else []:
            kind = name.rsplit("engtype_", 1)[-1] if "engtype_" in name else "?"
            engines[kind] = max(engines[kind], value)  # as Task Manager: the busiest engine of the type
        result["gpu_engine_pct"] = {k: round(v, 1) for k, v in sorted(engines.items()) if v >= 0.05}
        return result

    def close(self):
        pdh.PdhCloseQuery(self.query)


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--pid", type=int, required=True)
    parser.add_argument("--seconds", type=float, default=5)
    args = parser.parse_args(argv)
    gpu = GpuCounters(args.pid)
    time.sleep(args.seconds)
    print(gpu.sample())
    gpu.close()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
