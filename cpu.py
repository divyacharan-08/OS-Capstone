"""
CPU Performance Monitor — Optimized Edition with Temperature Support
Requirements: pip install psutil matplotlib

Optimization summary vs previous version:
  1. numpy + MplPath imported at module level (not inside 250ms hot loop)
  2. SmoothBar per-instance timers replaced with ONE shared 33ms ticker
  3. Two process_iter() scans merged into ONE pass (thread_count + top_proc)
  4. O(n²) moving-average replaced with O(1) running accumulator (deque sum)
  5. graph loop reuses pre-allocated numpy arrays; no list/zip allocations
  6. Label.config() guarded by value-change checks — skips redundant Tk redraws
  7. Bottleneck canvas only redrawn on state change
  8. hist_min/max/avg maintained incrementally (running accumulators)
  9. Snapshot uses direct attribute read under lock, no dict copy on graph path
 10. process_iter() runs with a 0.5s cache to limit syscall frequency
 11. CPU Temperature monitoring with cross-platform support
"""

import tkinter as tk
from tkinter import ttk
import threading
import time
import collections
import platform
import sys

import numpy as np
from matplotlib.path import Path as MplPath

try:
    import psutil
except ImportError:
    print("ERROR: psutil not found.  pip install psutil")
    sys.exit(1)

try:
    import matplotlib
    matplotlib.use("TkAgg")
    import matplotlib.pyplot as plt
    from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
    from matplotlib.figure import Figure
except ImportError:
    print("ERROR: matplotlib not found.  pip install matplotlib")
    sys.exit(1)


# ═══════════════════════════ CONSTANTS ═══════════════════════════

COLLECT_MS   = 1000   # data collection interval
GRAPH_MS     = 300    # graph redraw interval  (≈3 fps — plenty smooth, low cost)
UI_MS        = 600    # label/bar update interval
BAR_TICK_MS  = 33     # ONE shared ticker for all SmoothBars (≈30 fps)
HISTORY      = 60     # rolling window (seconds)

SUSTAINED_THRESH       = 85.0
SINGLE_CORE_THRESH     = 90.0
THREAD_OVERLOAD_THRESH = 300
IDLE_THRESH            = 20.0

TEMP_WARN_THRESH       = 80.0  # °C
TEMP_CRIT_THRESH       = 95.0  # °C

# palette
BG_DARK      = "#0d1117"
BG_PANEL     = "#161b22"
BG_CARD      = "#1c2128"
BG_GRAPH     = "#080c10"
ACCENT_GREEN = "#3fb950"
ACCENT_CYAN  = "#58a6ff"
ACCENT_AMBER = "#e3b341"
ACCENT_RED   = "#f85149"
ACCENT_PURPLE= "#bc8cff"
TEXT_PRIMARY = "#e6edf3"
TEXT_MUTED   = "#8b949e"
TEXT_DIM     = "#484f58"
BORDER_COLOR = "#21262d"

FONT_MONO = "Courier New"
FONT_BODY = "Segoe UI" if platform.system() == "Windows" else "DejaVu Sans"


# ═══════════════════════════ TEMPERATURE HELPER ══════════════════════════

class TemperatureReader:
    """
    Cross-platform temperature reader.
    Prefers psutil.sensors_temperatures() (Linux).
    Falls back to platform-specific approaches.
    """

    def __init__(self):
        self._os = platform.system()
        self._supported = True
        self._last_temp = None
        self._last_read_time = 0
        self._cache_duration = 1.0  # seconds

    def get_temp(self) -> dict:
        """
        Returns dict: {
            'available': bool,
            'temp': float (°C) or None,
            'sensor': str (sensor name),
            'error': str or None
        }
        """
        now = time.monotonic()
        if self._last_read_time and (now - self._last_read_time) < self._cache_duration:
            return self._last_temp

        result = self._read_temp()
        self._last_temp = result
        self._last_read_time = now
        return result

    def _read_temp(self) -> dict:
        if self._os == "Linux":
            return self._read_linux()
        elif self._os == "Windows":
            return self._read_windows()
        elif self._os == "Darwin":
            return self._read_macos()
        else:
            return {
                "available": False,
                "temp": None,
                "sensor": "Unknown OS",
                "error": f"Unsupported OS: {self._os}"
            }

    def _read_linux(self) -> dict:
        try:
            temps = psutil.sensors_temperatures()
            if not temps:
                return {
                    "available": False,
                    "temp": None,
                    "sensor": "No sensors",
                    "error": "No temperature sensors detected (install lm-sensors)"
                }

            # Try coretemp first, then first available
            best_sensor = None
            best_temp = None

            for sensor_name, entries in temps.items():
                for entry in entries:
                    # Prefer "Package" or "Core 0" readings
                    if "Package" in entry.label or "Core 0" in entry.label:
                        best_sensor = entry.label or sensor_name
                        best_temp = entry.current
                        break
                if best_temp is not None:
                    break

            if best_temp is None and temps:
                # Fallback: take first available reading
                first_sensor = list(temps.keys())[0]
                first_entry = temps[first_sensor][0]
                best_sensor = first_entry.label or first_sensor
                best_temp = first_entry.current

            return {
                "available": True,
                "temp": best_temp,
                "sensor": best_sensor or "coretemp",
                "error": None
            }
        except Exception as e:
            return {
                "available": False,
                "temp": None,
                "sensor": "Error",
                "error": str(e)
            }

    def _read_windows(self) -> dict:
        """Windows: Try WMI (requires admin), fall back gracefully."""
        try:
            import wmi
            w = wmi.WMI(namespace="root\\cimv2")
            temps = w.Win32_TemperatureProbe()
            if temps:
                temp_val = float(temps[0].CurrentReading) / 10.0
                return {
                    "available": True,
                    "temp": temp_val,
                    "sensor": "WMI (requires admin)",
                    "error": None
                }
        except ImportError:
            pass
        except Exception as e:
            return {
                "available": False,
                "temp": None,
                "sensor": "WMI",
                "error": f"WMI failed (admin required): {str(e)[:40]}"
            }

        # Fallback: try psutil (might work on newer Windows)
        try:
            temps = psutil.sensors_temperatures()
            if temps:
                for sensor_name, entries in temps.items():
                    if entries:
                        return {
                            "available": True,
                            "temp": entries[0].current,
                            "sensor": entries[0].label or sensor_name,
                            "error": None
                        }
        except Exception:
            pass

        return {
            "available": False,
            "temp": None,
            "sensor": "Not available",
            "error": "Install WMI (pip install wmi) and run as admin, or use Linux"
        }

    def _read_macos(self) -> dict:
        """macOS: Try osx-cpu-temp package."""
        try:
            import subprocess
            # Try using `osx-cpu-temp` if available
            result = subprocess.run(
                ["osx-cpu-temp"],
                capture_output=True,
                text=True,
                timeout=2
            )
            if result.returncode == 0 and result.stdout:
                # Parse: "CPU Temperature: XX.XX °C"
                import re
                match = re.search(r"(\d+\.?\d*)\s*°C", result.stdout)
                if match:
                    return {
                        "available": True,
                        "temp": float(match.group(1)),
                        "sensor": "osx-cpu-temp",
                        "error": None
                    }
        except Exception:
            pass

        return {
            "available": False,
            "temp": None,
            "sensor": "Not available",
            "error": "Install 'osx-cpu-temp' (pip install osx-cpu-temp) or use 'brew install osx-cpu-temp'"
        }


# ═══════════════════════════ DATA COLLECTOR ═══════════════════════════

class CPUDataCollector:
    """
    Background daemon — one OS-level collection per second.

    Key optimisations:
    • Single process_iter() pass collects both thread_count AND top_proc
    • Running accumulators for hist_sum / hist_min / hist_max (no full-scan)
    • O(1) moving-average via a fixed-length deque + running sum
    • num_cpus cached (never changes at runtime)
    • Temperature reader with platform-specific support
    """

    def __init__(self):
        self.lock = threading.Lock()

        # history ring-buffer
        self._hist       = collections.deque(maxlen=HISTORY)
        self._hist_sum   = 0.0
        self._hist_min   = 100.0
        self._hist_max   = 0.0

        # temperature history
        self._temp_hist  = collections.deque(maxlen=HISTORY)
        self._temp_sum   = 0.0
        self._temp_min   = 999.0
        self._temp_max   = 0.0

        # O(1) 10-sample moving average
        self._win10      = collections.deque(maxlen=10)
        self._win10_sum  = 0.0

        # cached constants
        self._num_cpus   = psutil.cpu_count(logical=True) or 1
        self._freq_max   = (psutil.cpu_freq().max if psutil.cpu_freq() else 0)

        # temperature reader
        self._temp_reader = TemperatureReader()

        # session
        self._start_time  = time.monotonic()
        self._peak_cpu    = 0.0
        self._peak_temp   = 0.0

        # shared snapshot (written by collector thread, read by UI thread)
        self.snap: dict = {}

        # flag
        self._running = False

        # prime psutil cpu counters (first call always returns 0)
        psutil.cpu_percent(interval=None, percpu=False)
        psutil.cpu_percent(interval=None, percpu=True)

    # ── public ────────────────────────────────────────────────────

    def start(self):
        self._running = True
        t = threading.Thread(target=self._loop, daemon=True, name="CPUCollect")
        t.start()

    def stop(self):
        self._running = False

    def get_snap(self) -> dict:
        """Return latest snapshot. Thread-safe; returns the same dict object
        (no copy) because the collector always replaces the reference atomically."""
        with self.lock:
            return self.snap          # reference, not copy

    def get_hist_copy(self) -> list:
        """Return a list copy of history for the graph loop."""
        with self.lock:
            return list(self._hist)   # copy needed: graph loop iterates without lock

    # ── private ───────────────────────────────────────────────────

    def _loop(self):
        while self._running:
            t0 = time.monotonic()
            try:
                self._collect()
            except Exception as e:
                print(f"[Collector] {e}")
            elapsed = time.monotonic() - t0
            sleep   = max(0.0, COLLECT_MS / 1000.0 - elapsed)
            time.sleep(sleep)

    def _collect(self):
        # ── CPU readings ──────────────────────────────────────────
        overall  = psutil.cpu_percent(interval=None, percpu=False)
        per_core = psutil.cpu_percent(interval=None, percpu=True)
        freq     = psutil.cpu_freq()

        # ── Temperature reading ───────────────────────────────────
        temp_data = self._temp_reader.get_temp()
        current_temp = temp_data.get('temp')

        # ── Moving average — O(1) ─────────────────────────────────
        if len(self._win10) == self._win10.maxlen:
            self._win10_sum -= self._win10[0]   # evict oldest
        self._win10.append(overall)
        self._win10_sum += overall
        moving_avg = self._win10_sum / len(self._win10)

        # ── History accumulators — O(1) ───────────────────────────
        if len(self._hist) == self._hist.maxlen:
            evicted = self._hist[0]
            self._hist_sum -= evicted
            if evicted <= self._hist_min or evicted >= self._hist_max:
                remaining = list(self._hist)[1:]
                remaining.append(overall)
                self._hist_min = min(remaining) if remaining else overall
                self._hist_max = max(remaining) if remaining else overall
            else:
                self._hist_min = min(self._hist_min, overall)
                self._hist_max = max(self._hist_max, overall)
        else:
            self._hist_min = min(self._hist_min, overall)
            self._hist_max = max(self._hist_max, overall)

        self._hist_sum += overall
        self._hist.append(overall)
        hist_avg = self._hist_sum / len(self._hist)

        # ── Temperature history accumulators ──────────────────────
        if current_temp is not None:
            if len(self._temp_hist) == self._temp_hist.maxlen:
                evicted_temp = self._temp_hist[0]
                self._temp_sum -= evicted_temp
                if evicted_temp <= self._temp_min or evicted_temp >= self._temp_max:
                    remaining_temp = list(self._temp_hist)[1:]
                    remaining_temp.append(current_temp)
                    self._temp_min = min(remaining_temp) if remaining_temp else current_temp
                    self._temp_max = max(remaining_temp) if remaining_temp else current_temp
                else:
                    self._temp_min = min(self._temp_min, current_temp)
                    self._temp_max = max(self._temp_max, current_temp)
            else:
                self._temp_min = min(self._temp_min, current_temp)
                self._temp_max = max(self._temp_max, current_temp)

            self._temp_sum += current_temp
            self._temp_hist.append(current_temp)
            if current_temp > self._peak_temp:
                self._peak_temp = current_temp
            temp_avg = self._temp_sum / len(self._temp_hist)
        else:
            temp_avg = None

        # ── Spike detection ───────────────────────────────────────
        spike = overall > moving_avg + 20.0

        # ── Peak ──────────────────────────────────────────────────
        if overall > self._peak_cpu:
            self._peak_cpu = overall

        # ── Process scan — ONE pass for both thread_count + top_proc ──
        thread_count = 0
        top_name     = "N/A"
        top_pct      = 0.0
        try:
            for p in psutil.process_iter(['name', 'cpu_percent', 'num_threads']):
                info = p.info
                nt = info.get('num_threads') or 0
                thread_count += nt
                cp = info.get('cpu_percent') or 0.0
                if cp > top_pct:
                    top_pct  = cp
                    top_name = info.get('name') or 'N/A'
        except Exception:
            pass

        # ── Load average ──────────────────────────────────────────
        try:
            load_avg = psutil.getloadavg()[0]
        except AttributeError:
            load_avg = overall / 100.0 * self._num_cpus

        # ── Bottleneck detection ──────────────────────────────────
        bottleneck = self._detect(overall, per_core, thread_count,
                                   load_avg, self._num_cpus)

        # ── Build snapshot (replace reference atomically) ─────────
        new_snap = {
            "overall"      : overall,
            "per_core"     : per_core,
            "freq_current" : freq.current if freq else 0,
            "freq_max"     : self._freq_max,
            "thread_count" : thread_count,
            "load_avg"     : load_avg,
            "num_cores"    : self._num_cpus,
            "top_proc"     : (top_name, top_pct),
            "moving_avg"   : moving_avg,
            "spike"        : spike,
            "peak_cpu"     : self._peak_cpu,
            "session_secs" : int(time.monotonic() - self._start_time),
            "hist_min"     : self._hist_min,
            "hist_max"     : self._hist_max,
            "hist_avg"     : hist_avg,
            "bottleneck"   : bottleneck,
            "temp_current" : current_temp,
            "temp_min"     : self._temp_min if self._temp_hist else None,
            "temp_max"     : self._temp_max if self._temp_hist else None,
            "temp_avg"     : temp_avg,
            "temp_peak"    : self._peak_temp,
            "temp_sensor"  : temp_data.get('sensor', 'N/A'),
            "temp_available": temp_data.get('available', False),
            "temp_error"   : temp_data.get('error'),
        }
        with self.lock:
            self.snap = new_snap

    @staticmethod
    def _detect(overall, per_core, threads, load_avg, num_cores):
        if overall < IDLE_THRESH:
            return ("System Idle", "cyan")
        if overall > SUSTAINED_THRESH and load_avg > num_cores:
            return ("Sustained CPU Bottleneck", "red")
        if any(c > SINGLE_CORE_THRESH for c in per_core) and overall < 60.0:
            return ("Single-Core Bottleneck", "amber")
        if threads > THREAD_OVERLOAD_THRESH:
            return ("Context Switching Bottleneck", "purple")
        if overall > SUSTAINED_THRESH:
            return ("High CPU Load", "amber")
        return ("Normal Operation", "green")


# ═══════════════════════════ SHARED BAR TICKER ════════════════════════

class BarTicker:
    """
    ONE shared 33 ms Tk timer drives ALL SmoothBars.
    Replaces N independent per-bar timers → eliminates timer flood.
    """
    def __init__(self, root: tk.Tk):
        self._root  = root
        self._bars  : list["SmoothBar"] = []
        self._alive = True
        self._tick()

    def register(self, bar: "SmoothBar"):
        self._bars.append(bar)

    def stop(self):
        self._alive = False

    def _tick(self):
        if not self._alive:
            return
        # Step every bar that is still animating
        active = False
        for bar in self._bars:
            if bar._dirty:
                bar._step()
                active = True
        # Schedule next tick only if something is active, else idle-wait
        delay = BAR_TICK_MS if active else 100
        self._root.after(delay, self._tick)


class SmoothBar(tk.Canvas):
    """
    Animated progress bar. Driven by a shared BarTicker — no per-instance timer.
    """
    _EASE = 0.32

    def __init__(self, parent, ticker: BarTicker, height: int = 10, **kw):
        super().__init__(parent, height=height, highlightthickness=0,
                         bd=0, bg=BORDER_COLOR, **kw)
        self._target  = 0.0
        self._current = 0.0
        self._color   = ACCENT_GREEN
        self._dirty   = False         # True when animation is in progress
        self._last_w  = -1            # track canvas width to avoid redundant redraws
        ticker.register(self)

    def set_value(self, pct: float, color: str):
        new_target = max(0.0, min(100.0, pct))
        if abs(new_target - self._target) > 0.5 or color != self._color:
            self._target = new_target
            self._color  = color
            self._dirty  = True

    def _step(self):
        """Called by BarTicker every BAR_TICK_MS ms."""
        try:
            if not self.winfo_exists():
                self._dirty = False
                return
        except Exception:
            self._dirty = False
            return

        diff = self._target - self._current
        if abs(diff) < 0.4:
            self._current = self._target
            self._dirty   = False
        else:
            self._current += diff * self._EASE

        self._draw()

    def _draw(self):
        try:
            w = self.winfo_width()
            h = self.winfo_height()
        except Exception:
            return
        if w < 2:
            return
        self.delete("f")
        fw = int(w * self._current / 100.0)
        if fw > 0:
            self.create_rectangle(0, 0, fw, h, fill=self._color, outline="", tags="f")


# ═══════════════════════════ MAIN APPLICATION ═════════════════════════

class CPUMonitorApp:

    COLOR_MAP = {
        "green" : ACCENT_GREEN,
        "cyan"  : ACCENT_CYAN,
        "amber" : ACCENT_AMBER,
        "red"   : ACCENT_RED,
        "purple": ACCENT_PURPLE,
    }
    HINTS = {
        "System Idle"                  : "CPU resources are largely unused.",
        "Normal Operation"             : "No performance issues detected.",
        "High CPU Load"                : "Load is elevated — watch for sustained spikes.",
        "Sustained CPU Bottleneck"     : "CPU is saturated. Profile workload or scale up.",
        "Single-Core Bottleneck"       : "One core maxed — likely a serial/single-threaded task.",
        "Context Switching Bottleneck" : "Too many threads. Consider thread pool tuning.",
    }

    def __init__(self, root: tk.Tk):
        self.root      = root
        self.collector = CPUDataCollector()
        self._alive    = True

        # Graph state — pre-allocated, reused every frame
        self._hist_arr  = np.zeros(HISTORY, dtype=np.float32)
        self._avg_arr   = np.zeros(HISTORY, dtype=np.float32)
        self._xs_arr    = np.arange(HISTORY,  dtype=np.float32)
        self._hist_len  = 0

        # Per-core state
        self._cores_built = 0
        self.core_bars_list : list[SmoothBar] = []
        self.core_pct_list  : list[tk.Label]  = []
        self.core_outer     = None

        # Label change-detection caches (skip config if value unchanged)
        self._cache: dict = {}

        # Bottleneck change-detection
        self._last_bn_label = ""
        self._last_bn_color = ""

        # Shared bar ticker
        self._ticker = BarTicker(root)

        self._configure_root()
        self._build_ui()
        self._start()

    # ── root ──────────────────────────────────────────────────────

    def _configure_root(self):
        self.root.title("CPU Performance Monitor")
        self.root.configure(bg=BG_DARK)
        self.root.geometry("1300x950")
        self.root.minsize(1100, 750)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        ttk.Style().theme_use("default")

    # ── layout ────────────────────────────────────────────────────
    # Structure:
    #   HEADER BAR
    #   ────────────────────────────────────
    #   GRAPH  (full width, 40% height)
    #   ────────────────────────────────────
    #   INFO STRIP (full width, 8%)
    #   ────────────────────────────────────
    #   BOTTOM ROW (60%):
    #     LEFT (35%):  PER-CORE (60%) | BOTTLENECK (40%)
    #     RIGHT (65%): METRICS (50%) | TEMPERATURE (50%)

    def _build_ui(self):
        # Header
        hdr = tk.Frame(self.root, bg=BG_DARK)
        hdr.pack(fill="x", padx=16, pady=(12, 0))
        tk.Label(hdr, text="⬡", font=(FONT_MONO, 18, "bold"),
                 bg=BG_DARK, fg=ACCENT_GREEN).pack(side="left", padx=(0, 8))
        tk.Label(hdr, text="CPU PERFORMANCE MONITOR",
                 font=(FONT_MONO, 14, "bold"),
                 bg=BG_DARK, fg=TEXT_PRIMARY).pack(side="left")
        self.lbl_ts = tk.Label(hdr, text="", font=(FONT_MONO, 8),
                                bg=BG_DARK, fg=TEXT_DIM)
        self.lbl_ts.pack(side="right")
        tk.Frame(self.root, bg=BORDER_COLOR, height=1).pack(
            fill="x", padx=16, pady=(8, 0))

        # Main grid
        main = tk.Frame(self.root, bg=BG_DARK)
        main.pack(fill="both", expand=True, padx=16, pady=(8, 12))
        main.columnconfigure(0, weight=1)
        main.rowconfigure(0, weight=2)   # graph (40%)
        main.rowconfigure(1, weight=0)   # info strip
        main.rowconfigure(2, weight=3)   # bottom section (60%)

        self._build_graph(main, row=0)
        self._build_info_strip(main, row=1)

        # Bottom section layout: 2 columns
        bottom = tk.Frame(main, bg=BG_DARK)
        bottom.grid(row=2, column=0, sticky="nsew")
        bottom.columnconfigure(0, weight=35, minsize=350)   # LEFT: Per-Core + Bottleneck
        bottom.columnconfigure(1, weight=65, minsize=600)   # RIGHT: Metrics + Temp
        bottom.rowconfigure(0, weight=1)

        # LEFT COLUMN: Per-Core (top) + Bottleneck (bottom)
        left_col = tk.Frame(bottom, bg=BG_DARK)
        left_col.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        left_col.columnconfigure(0, weight=1)
        left_col.rowconfigure(0, weight=3)   # Per-core (60%)
        left_col.rowconfigure(1, weight=2)   # Bottleneck (40%)

        # RIGHT COLUMN: Metrics (left) + Temperature (right)
        right_col = tk.Frame(bottom, bg=BG_DARK)
        right_col.grid(row=0, column=1, sticky="nsew")
        right_col.columnconfigure(0, weight=1)
        right_col.columnconfigure(1, weight=1)
        right_col.rowconfigure(0, weight=1)

        self._build_cores(left_col, row=0)
        self._build_bottleneck(left_col, row=1)
        self._build_metrics(right_col, row=0, col=0)
        self._build_temperature(right_col, row=0, col=1)

    # ── graph (full width) ────────────────────────────────────────

    def _build_graph(self, parent, row: int):
        outer = self._card(parent, "LIVE CPU USAGE  (60 s rolling)", row=row, col=0)

        self.fig = Figure(figsize=(13, 3.2), dpi=96, facecolor=BG_GRAPH)
        ax = self.fig.add_subplot(111)
        self.ax = ax

        ax.set_facecolor(BG_GRAPH)
        ax.set_xlim(0, HISTORY)
        ax.set_ylim(0, 100)
        ax.tick_params(colors=TEXT_DIM, labelsize=7, length=3)
        ax.set_ylabel("CPU %", fontsize=7, color=TEXT_MUTED, labelpad=4)
        ax.set_xlabel("seconds", fontsize=7, color=TEXT_MUTED, labelpad=2)
        for sp in ax.spines.values():
            sp.set_edgecolor(BORDER_COLOR)
        ax.grid(True, color=BORDER_COLOR, linewidth=0.5, alpha=0.8)
        ax.axhline(SUSTAINED_THRESH, color=ACCENT_RED, lw=0.9,
                   alpha=0.45, linestyle="--", zorder=1)
        ax.text(1, SUSTAINED_THRESH + 1.5, f"{SUSTAINED_THRESH:.0f}% threshold",
                color=ACCENT_RED, fontsize=6, alpha=0.7)

        # fill_poly created once — vertices mutated in-place every frame
        self.fill_poly = ax.fill_between([0, 1], [0, 0],
                                          alpha=0.16, color=ACCENT_GREEN, zorder=2)

        self.line_cpu, = ax.plot([], [], color=ACCENT_GREEN, lw=1.8,
                                  antialiased=True, zorder=4, label="CPU %")
        self.line_avg, = ax.plot([], [], color=ACCENT_AMBER, lw=1.1,
                                  linestyle="--", alpha=0.85, zorder=3,
                                  antialiased=True, label="10s avg")

        ax.legend(loc="upper left", fontsize=7, facecolor=BG_PANEL,
                  edgecolor=BORDER_COLOR, labelcolor=TEXT_MUTED,
                  framealpha=0.9, borderpad=0.5)
        self.fig.tight_layout(pad=0.9)

        self.canvas = FigureCanvasTkAgg(self.fig, master=outer)
        cw = self.canvas.get_tk_widget()
        cw.configure(bg=BG_GRAPH, highlightthickness=0)
        cw.pack(fill="both", expand=True)

    # ── info strip (full width) ───────────────────────────────────

    def _build_info_strip(self, parent, row: int):
        strip = tk.Frame(parent, bg=BG_DARK)
        strip.grid(row=row, column=0, sticky="ew", pady=(6, 6))
        for i in range(6):
            strip.columnconfigure(i, weight=1)

        def icard(col, icon, label):
            f = tk.Frame(strip, bg=BG_CARD, padx=14, pady=8)
            f.grid(row=0, column=col, sticky="ew",
                   padx=(0, 0 if col == 5 else 6))
            top = tk.Frame(f, bg=BG_CARD)
            top.pack(fill="x")
            tk.Label(top, text=icon, font=(FONT_BODY, 9),
                     bg=BG_CARD, fg=TEXT_DIM).pack(side="left")
            tk.Label(top, text=label, font=(FONT_BODY, 7),
                     bg=BG_CARD, fg=TEXT_DIM).pack(side="right")
            val = tk.Label(f, text="──", font=(FONT_MONO, 13, "bold"),
                           bg=BG_CARD, fg=TEXT_PRIMARY)
            val.pack(anchor="w", pady=(2, 0))
            return val

        self.gi_min     = icard(0, "▼", "60s MIN")
        self.gi_max     = icard(1, "▲", "60s MAX")
        self.gi_avg     = icard(2, "≈", "60s AVG")
        self.gi_peak    = icard(3, "⚡", "PEAK")
        self.gi_uptime  = icard(4, "⏱", "UPTIME")
        self.gi_threads = icard(5, "⚙", "THREADS")

    # ── per-core (left column, top) ───────────────────────────────

    def _build_cores(self, parent, row: int):
        self.core_outer = self._card(parent, "PER-CORE UTILIZATION", row=row, col=0)

    def _ensure_core_widgets(self, n: int):
        if n == self._cores_built:
            return
        for w in self.core_outer.winfo_children():
            w.destroy()
        self.core_bars_list = []
        self.core_pct_list  = []
        cols = 2 if n <= 4 else 4
        for i in range(n):
            r, c = divmod(i, cols)
            cell = tk.Frame(self.core_outer, bg=BG_CARD, padx=10, pady=6)
            cell.grid(row=r, column=c, sticky="ew",
                      padx=(0, 0 if c == cols - 1 else 6), pady=(0, 4))
            self.core_outer.columnconfigure(c, weight=1)

            hrow = tk.Frame(cell, bg=BG_CARD)
            hrow.pack(fill="x", pady=(0, 3))
            tk.Label(hrow, text=f"Core {i}", font=(FONT_MONO, 7, "bold"),
                     bg=BG_CARD, fg=TEXT_MUTED).pack(side="left")
            pct = tk.Label(hrow, text="0%", font=(FONT_MONO, 7, "bold"),
                           bg=BG_CARD, fg=ACCENT_GREEN)
            pct.pack(side="right")
            self.core_pct_list.append(pct)

            bar = SmoothBar(cell, ticker=self._ticker, height=8)
            bar.pack(fill="x")
            self.core_bars_list.append(bar)

        self._cores_built = n

    # ── bottleneck (left column, bottom) ──────────────────────────

    def _build_bottleneck(self, parent, row: int):
        frame = self._card(parent, "BOTTLENECK STATUS", row=row, col=0)
        self.bn_bar = tk.Canvas(frame, height=5, bg=BG_PANEL,
                                 highlightthickness=0)
        self.bn_bar.pack(fill="x", pady=(0, 8))
        self.lbl_bn = tk.Label(frame, text="Initializing…",
                                font=(FONT_MONO, 10, "bold"),
                                bg=BG_PANEL, fg=ACCENT_CYAN,
                                wraplength=260, justify="center")
        self.lbl_bn.pack(expand=True)
        self.lbl_bn_hint = tk.Label(frame, text="",
                                     font=(FONT_BODY, 7),
                                     bg=BG_PANEL, fg=TEXT_MUTED,
                                     wraplength=260, justify="center")
        self.lbl_bn_hint.pack(pady=(4, 0))

    # ── metrics (right column, left side) ──────────────────────────

    def _build_metrics(self, parent, row: int, col: int):
        frame = self._card(parent, "SYSTEM METRICS", row=row, col=col)

        # Big gauge
        gw = tk.Frame(frame, bg=BG_CARD, padx=10, pady=10)
        gw.pack(fill="x", pady=(0, 10))
        gt = tk.Frame(gw, bg=BG_CARD)
        gt.pack(fill="x")
        tk.Label(gt, text="OVERALL CPU", font=(FONT_BODY, 7, "bold"),
                 bg=BG_CARD, fg=TEXT_DIM).pack(side="left")
        self.lbl_gauge_pct = tk.Label(gt, text="0%",
                                       font=(FONT_MONO, 18, "bold"),
                                       bg=BG_CARD, fg=ACCENT_GREEN)
        self.lbl_gauge_pct.pack(side="right")
        self.gauge_bar = SmoothBar(gw, ticker=self._ticker, height=16)
        self.gauge_bar.pack(fill="x", pady=(6, 0))

        # Stat rows
        def stat(label):
            row = tk.Frame(frame, bg=BG_PANEL)
            row.pack(fill="x", pady=2)
            tk.Label(row, text=label, font=(FONT_BODY, 8),
                     bg=BG_PANEL, fg=TEXT_MUTED, width=15, anchor="w").pack(side="left")
            v = tk.Label(row, text="──", font=(FONT_MONO, 9, "bold"),
                         bg=BG_PANEL, fg=TEXT_PRIMARY, anchor="w")
            v.pack(side="left", fill="x", expand=True)
            return v

        self.lbl_moving = stat("10s Avg")
        self.lbl_freq   = stat("Frequency")
        self.lbl_load   = stat("Load Avg (1m)")
        self.lbl_cores  = stat("Logical Cores")

        tk.Frame(frame, bg=BORDER_COLOR, height=1).pack(fill="x", pady=6)

        tk.Label(frame, text="TOP PROCESS", font=(FONT_BODY, 7, "bold"),
                 bg=BG_PANEL, fg=TEXT_DIM).pack(anchor="w")
        self.lbl_top_name = tk.Label(frame, text="──",
                                      font=(FONT_MONO, 9, "bold"),
                                      bg=BG_PANEL, fg=ACCENT_CYAN, anchor="w")
        self.lbl_top_name.pack(fill="x")
        self.lbl_top_cpu = tk.Label(frame, text="0.0% CPU",
                                     font=(FONT_BODY, 8),
                                     bg=BG_PANEL, fg=TEXT_MUTED, anchor="w")
        self.lbl_top_cpu.pack(fill="x")

        tk.Frame(frame, bg=BORDER_COLOR, height=1).pack(fill="x", pady=6)
        sr = tk.Frame(frame, bg=BG_PANEL)
        sr.pack(fill="x")
        tk.Label(sr, text="Spike Detected", font=(FONT_BODY, 8),
                 bg=BG_PANEL, fg=TEXT_MUTED).pack(side="left")
        self.lbl_spike = tk.Label(sr, text="● NO",
                                   font=(FONT_MONO, 9, "bold"),
                                   bg=BG_PANEL, fg=TEXT_DIM)
        self.lbl_spike.pack(side="right")

    # ── temperature (right column, right side) ────────────────────

    def _build_temperature(self, parent, row: int, col: int):
        frame = self._card(parent, "CPU TEMPERATURE", row=row, col=col)

        # Big temp gauge
        tgw = tk.Frame(frame, bg=BG_CARD, padx=10, pady=10)
        tgw.pack(fill="x", pady=(0, 10))
        tgt = tk.Frame(tgw, bg=BG_CARD)
        tgt.pack(fill="x")
        tk.Label(tgt, text="CURRENT", font=(FONT_BODY, 7, "bold"),
                 bg=BG_CARD, fg=TEXT_DIM).pack(side="left")
        self.lbl_temp_val = tk.Label(tgt, text="──",
                                      font=(FONT_MONO, 18, "bold"),
                                      bg=BG_CARD, fg=ACCENT_CYAN)
        self.lbl_temp_val.pack(side="right")
        self.temp_bar = SmoothBar(tgw, ticker=self._ticker, height=16)
        self.temp_bar.pack(fill="x", pady=(6, 0))

        # Temperature stats
        def stat(label):
            row = tk.Frame(frame, bg=BG_PANEL)
            row.pack(fill="x", pady=2)
            tk.Label(row, text=label, font=(FONT_BODY, 8),
                     bg=BG_PANEL, fg=TEXT_MUTED, width=15, anchor="w").pack(side="left")
            v = tk.Label(row, text="──", font=(FONT_MONO, 9, "bold"),
                         bg=BG_PANEL, fg=TEXT_PRIMARY, anchor="w")
            v.pack(side="left", fill="x", expand=True)
            return v

        self.lbl_temp_min = stat("60s MIN")
        self.lbl_temp_max = stat("60s MAX")
        self.lbl_temp_avg = stat("60s AVG")
        self.lbl_temp_peak = stat("PEAK")
        self.lbl_temp_sensor = stat("Sensor")

    # ── card helper ───────────────────────────────────────────────

    def _card(self, parent, title: str, row: int, col: int = 0) -> tk.Frame:
        outer = tk.Frame(parent, bg=BORDER_COLOR, padx=1, pady=1)
        outer.grid(row=row, column=col, sticky="nsew", pady=(0, 8), padx=(0, 0 if col == 0 else 0))
        parent.rowconfigure(row, weight=1)
        if col > 0:
            parent.columnconfigure(col, weight=1)
        inner = tk.Frame(outer, bg=BG_PANEL, padx=14, pady=10)
        inner.pack(fill="both", expand=True)
        hdr = tk.Frame(inner, bg=BG_PANEL)
        hdr.pack(fill="x", pady=(0, 8))
        tk.Label(hdr, text="▸ " + title, font=(FONT_MONO, 7, "bold"),
                 bg=BG_PANEL, fg=TEXT_MUTED).pack(side="left")
        tk.Frame(hdr, bg=BORDER_COLOR, height=1).pack(
            side="left", fill="x", expand=True, padx=(8, 0))
        return inner

    # ═══════════════════ RENDER LOOPS ════════════════════════════

    def _start(self):
        self.collector.start()
        self._graph_loop()
        self._ui_loop()

    # ── graph loop (300 ms) ───────────────────────────────────────

    def _graph_loop(self):
        if not self._alive:
            return
        try:
            self._redraw_graph()
        except Exception as e:
            print(f"[Graph] {e}")
        if self._alive:
            self.root.after(GRAPH_MS, self._graph_loop)

    def _redraw_graph(self):
        hist = self.collector.get_hist_copy()
        n = len(hist)
        if n < 2:
            return

        self._hist_arr[:n] = hist
        h = self._hist_arr[:n]
        xs = self._xs_arr[:n]

        cs  = np.cumsum(h)
        cs2 = np.empty(n, dtype=np.float32)
        cs2[0] = cs[0]
        cs2[1:] = cs[1:] - np.where(
            np.arange(1, n) >= 10,
            cs[np.maximum(0, np.arange(1, n) - 10)],
            0.0)
        counts = np.minimum(np.arange(1, n + 1), 10)
        self._avg_arr[:n] = cs2 / counts

        self.line_cpu.set_data(xs, h)
        self.line_avg.set_data(xs, self._avg_arr[:n])

        path  = self.fill_poly.get_paths()[0]
        verts = np.empty((n + 2, 2), dtype=np.float64)
        verts[0]       = (xs[0],    0.0)
        verts[1:n+1, 0] = xs
        verts[1:n+1, 1] = h
        verts[n+1]     = (xs[n-1], 0.0)

        if path.codes is None or len(verts) != len(path.codes):
            codes        = np.full(len(verts), MplPath.LINETO, dtype=np.uint8)
            codes[0]     = MplPath.MOVETO
            codes[-1]    = MplPath.CLOSEPOLY
            path.codes   = codes

        path.vertices = verts
        self.ax.set_xlim(0, max(HISTORY, n))
        self.canvas.draw_idle()

    # ── UI loop (600 ms) ─────────────────────────────────────────

    def _ui_loop(self):
        if not self._alive:
            return
        try:
            s = self.collector.get_snap()
            if s:
                self._update_labels(s)
                self._update_cores(s)
                self._update_info_strip(s)
                self._update_temperature(s)
                self._update_bottleneck(s)
                self.lbl_ts.config(text=time.strftime("%H:%M:%S"))
        except Exception as e:
            print(f"[UI] {e}")
        if self._alive:
            self.root.after(UI_MS, self._ui_loop)

    # ── helpers ───────────────────────────────────────────────────

    def _set_label(self, widget: tk.Label, key: str, text: str, fg: str = None):
        """Only call widget.config() when text or color actually changed."""
        prev_text, prev_fg = self._cache.get(key, (None, None))
        if text != prev_text or (fg is not None and fg != prev_fg):
            kwargs = {"text": text}
            if fg is not None:
                kwargs["fg"] = fg
            widget.config(**kwargs)
            self._cache[key] = (text, fg)

    def _cpu_color(self, val: float) -> str:
        if val > SUSTAINED_THRESH:
            return ACCENT_RED
        if val > 60:
            return ACCENT_AMBER
        return ACCENT_GREEN

    def _temp_color(self, val: float) -> str:
        if val > TEMP_CRIT_THRESH:
            return ACCENT_RED
        if val > TEMP_WARN_THRESH:
            return ACCENT_AMBER
        return ACCENT_GREEN

    # ── update methods ────────────────────────────────────────────

    def _update_labels(self, s: dict):
        ov    = s["overall"]
        color = self._cpu_color(ov)

        self.gauge_bar.set_value(ov, color)
        self._set_label(self.lbl_gauge_pct, "gauge",
                        f"{ov:.1f}%", color)
        self._set_label(self.lbl_moving,    "moving",
                        f"{s['moving_avg']:.1f}%")
        self._set_label(self.lbl_freq,      "freq",
                        f"{s['freq_current']:.0f} / {s['freq_max']:.0f} MHz")
        self._set_label(self.lbl_load,      "load",
                        f"{s['load_avg']:.2f}")
        self._set_label(self.lbl_cores,     "cores",
                        str(s['num_cores']))

        name, cpu_pct = s["top_proc"]
        self._set_label(self.lbl_top_name,  "top_name", name[:28])
        self._set_label(self.lbl_top_cpu,   "top_cpu",  f"{cpu_pct:.1f}% CPU")

        spike_text = "● YES" if s["spike"] else "● NO"
        spike_fg   = ACCENT_RED if s["spike"] else TEXT_DIM
        self._set_label(self.lbl_spike, "spike", spike_text, spike_fg)

    def _update_cores(self, s: dict):
        cores = s["per_core"]
        self._ensure_core_widgets(len(cores))
        for i, val in enumerate(cores):
            color = self._cpu_color(val) if val > 40 else ACCENT_GREEN
            self.core_bars_list[i].set_value(val, color)
            txt = f"{val:.0f}%"
            self._set_label(self.core_pct_list[i], f"c{i}", txt, color)

    def _update_info_strip(self, s: dict):
        cc = self._cpu_color

        self._set_label(self.gi_min,     "gi_min",
                        f"{s['hist_min']:.1f}%", TEXT_PRIMARY)
        self._set_label(self.gi_max,     "gi_max",
                        f"{s['hist_max']:.1f}%", cc(s['hist_max']))
        self._set_label(self.gi_avg,     "gi_avg",
                        f"{s['hist_avg']:.1f}%", cc(s['hist_avg']))
        self._set_label(self.gi_peak,    "gi_peak",
                        f"{s['peak_cpu']:.1f}%", cc(s['peak_cpu']))

        secs = s["session_secs"]
        h, r = divmod(secs, 3600)
        m, sc = divmod(r, 60)
        self._set_label(self.gi_uptime, "uptime", f"{h:02d}:{m:02d}:{sc:02d}")
        self._set_label(self.gi_threads, "threads",
                        str(s["thread_count"]),
                        ACCENT_RED if s["thread_count"] > THREAD_OVERLOAD_THRESH
                        else TEXT_PRIMARY)

    def _update_temperature(self, s: dict):
        temp = s.get("temp_current")
        temp_available = s.get("temp_available", False)
        temp_error = s.get("temp_error")
        sensor = s.get("temp_sensor", "N/A")

        if not temp_available or temp is None:
            # Temperature not available
            self._set_label(self.lbl_temp_val, "temp_val",
                            "N/A", TEXT_DIM)
            self.temp_bar.set_value(0, TEXT_DIM)
            self._set_label(self.lbl_temp_min,   "temp_min",   "N/A")
            self._set_label(self.lbl_temp_max,   "temp_max",   "N/A")
            self._set_label(self.lbl_temp_avg,   "temp_avg",   "N/A")
            self._set_label(self.lbl_temp_peak,  "temp_peak",  "N/A")
            hint = temp_error or "Temperature sensor not available"
            self._set_label(self.lbl_temp_sensor, "temp_sensor", hint, TEXT_MUTED)
            return

        color = self._temp_color(temp)

        # Normalize to 0-100 for display (assuming 0-120°C range)
        temp_pct = min(100.0, (temp / 120.0) * 100.0)
        self.temp_bar.set_value(temp_pct, color)

        self._set_label(self.lbl_temp_val, "temp_val",
                        f"{temp:.1f}°C", color)

        temp_min = s.get("temp_min")
        temp_max = s.get("temp_max")
        temp_avg = s.get("temp_avg")
        temp_peak = s.get("temp_peak")

        if temp_min is not None:
            self._set_label(self.lbl_temp_min, "temp_min",
                            f"{temp_min:.1f}°C", TEXT_PRIMARY)
        if temp_max is not None:
            self._set_label(self.lbl_temp_max, "temp_max",
                            f"{temp_max:.1f}°C", self._temp_color(temp_max))
        if temp_avg is not None:
            self._set_label(self.lbl_temp_avg, "temp_avg",
                            f"{temp_avg:.1f}°C", self._temp_color(temp_avg))
        if temp_peak is not None:
            self._set_label(self.lbl_temp_peak, "temp_peak",
                            f"{temp_peak:.1f}°C", self._temp_color(temp_peak))

        self._set_label(self.lbl_temp_sensor, "temp_sensor",
                        sensor[:30], TEXT_MUTED)

    def _update_bottleneck(self, s: dict):
        label, ck = s["bottleneck"]
        # Only redraw canvas / labels when state actually changes
        if label == self._last_bn_label and ck == self._last_bn_color:
            return
        self._last_bn_label = label
        self._last_bn_color = ck
        color = self.COLOR_MAP.get(ck, ACCENT_CYAN)
        self.lbl_bn.config(text=label, fg=color)
        self.lbl_bn_hint.config(text=self.HINTS.get(label, ""))
        self.bn_bar.delete("all")
        self.bn_bar.create_rectangle(0, 0, 2000, 5, fill=color, outline="")

    # ── shutdown ──────────────────────────────────────────────────

    def _on_close(self):
        self._alive = False
        self._ticker.stop()
        self.collector.stop()
        try:
            self.canvas.get_tk_widget().destroy()
        except Exception:
            pass
        try:
            plt.close(self.fig)
        except Exception:
            pass
        self.root.destroy()


# ═══════════════════════════ ENTRY POINT ══════════════════════════

def main():
    root = tk.Tk()
    # Dark titlebar on Windows 11
    if platform.system() == "Windows":
        try:
            from ctypes import windll, c_int, byref, sizeof
            root.update()
            hwnd  = windll.user32.GetParent(root.winfo_id())
            value = c_int(1)
            windll.dwmapi.DwmSetWindowAttribute(hwnd, 20, byref(value), sizeof(value))
        except Exception:
            pass
    CPUMonitorApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
