#!/usr/bin/env python3
"""
GB10 AI Metrics Exporter — for NVIDIA GB10 Grace Blackwell + Ollama
Exposes Prometheus metrics on :9835/metrics
Sources:
  - nvidia-smi (GPU: temperature, power, utilization, clocks, P-state)
  - nvidia-smi pmon (per-process GPU utilization while inference runs)
  - Ollama API /api/tags (model inventory)
  - Ollama API /api/ps (loaded/running models)
  - journald GIN logs (request counters by endpoint)

Why it is built this way (2026-10-08): the first version served one request at
a time from a plain HTTPServer with no socket timeout, and ran nvidia-smi and
the Ollama calls INSIDE the scrape. One client that connected and sent nothing
held the only handler forever; the 5-connection backlog filled and every
scrape timed out while systemd still reported the unit active (gb10-1,
2026-10-07). Now:
  - the server is threaded, every connection has a socket timeout, the
    backlog is 64 and concurrent handlers are capped;
  - nvidia-smi and Ollama are polled by ONE background thread on a fixed
    interval with a hard per-call deadline (the child's process group is
    killed; a child that cannot die - D state - is abandoned and that source
    is skipped until it exits, so hung children never pile up);
  - a scrape only formats the cached snapshot, so it never waits on a source;
  - staleness is visible: gb10_exporter_last_collect_timestamp_seconds and
    gb10_exporter_collect_errors_total{source=...};
  - under systemd Type=notify, a watchdog thread pings WATCHDOG=1 only after a
    real GET of /health over the listening socket succeeds and the collector
    is fresh, so a wedged accept loop or collector gets the unit restarted.
The original metric families, labels and values are unchanged; the
gb10_exporter_* families are new.

The exporter only ever calls /api/tags and /api/ps, which never load a model.

Generalised for GPU tool hosts (for example 2x NVIDIA L4 + Ollama).
The SAME file runs on every GPU host; the metric names keep their
gb10_ prefix (a family name now, not a hardware claim) and every series carries
host=<hostname>, so the existing Telegraf / Prometheus / Grafana / Home
Assistant consumers of the GB10s see byte-identical output. Opt-in, per host:
  - GPU memory: nvidia-smi memory.used / memory.total are queried at the END of
    the field list; the GB10 answers [N/A] (unified memory), so the two
    gb10_gpu_memory_*_bytes families appear only on a GPU that reports them.
  - EXPORTER_OLLAMA_UNIT (default "ollama"): the systemd unit whose journal is
    tailed for the GIN request lines.
  - EXPORTER_OPENWEBUI_DB (unset = off): Open WebUI's SQLite database, opened
    READ-ONLY (URI mode=ro, query_only, 2 s busy timeout, closed after every
    cycle) at most once per EXPORTER_OPENWEBUI_REFRESH_SECONDS (>= 60). Only
    AGGREGATES leave this process: assistant replies (queries) and prompt /
    completion tokens, total and per model; avg / last response tokens/s per
    model; replies + tokens per local day for the last 7 days; and the NUMBER of
    distinct users active in the last 24 h. No message content, chat title,
    user id, name or email is ever selected, exported or logged.
"""

import os
import re
import json
import time
import signal
import socket
import subprocess
import threading
import urllib.request
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from collections import defaultdict

HOSTNAME = socket.gethostname()
PORT = int(os.environ.get("EXPORTER_PORT", "9835"))
OLLAMA_URL = os.environ.get("EXPORTER_OLLAMA_URL", "http://localhost:11434")
REFRESH_SECONDS = float(os.environ.get("EXPORTER_REFRESH_SECONDS", "15"))
CMD_TIMEOUT = float(os.environ.get("EXPORTER_CMD_TIMEOUT", "5"))
STALE_SECONDS = float(os.environ.get("EXPORTER_STALE_SECONDS", "120"))
CONN_TIMEOUT = float(os.environ.get("EXPORTER_CONN_TIMEOUT", "10"))
MAX_CONNECTIONS = int(os.environ.get("EXPORTER_MAX_CONNECTIONS", "32"))

OLLAMA_UNIT = os.environ.get("EXPORTER_OLLAMA_UNIT", "ollama")
OPENWEBUI_DB = os.environ.get("EXPORTER_OPENWEBUI_DB", "").strip()
OPENWEBUI_REFRESH = max(60.0, float(os.environ.get("EXPORTER_OPENWEBUI_REFRESH_SECONDS", "60")))
OPENWEBUI_TZ = os.environ.get("EXPORTER_OPENWEBUI_TZ", "").strip()   # the "day" of the daily series; empty = the host's zone
OPENWEBUI_DAYS = 7

COLLECT_SOURCES = ("nvidia_smi", "nvidia_smi_pmon", "ollama_tags", "ollama_ps", "journal") + (("openwebui",) if OPENWEBUI_DB else ())

# ─── Counters updated by background journal reader ──────────────────────────
_lock = threading.Lock()
request_counts  = defaultdict(int)   # (path, status) -> count
generate_counts = 0
error_counts    = 0
last_req_durations = {}              # path -> last duration seconds

# ─── Collector state ─────────────────────────────────────────────────────────
_snapshot = None                     # dict published by the collector thread
_last_collect_ts = 0.0               # wall clock, end of the last full cycle
_last_collect_mono = 0.0             # monotonic, for the staleness check
_last_collect_duration = 0.0
collect_errors = {s: 0 for s in COLLECT_SOURCES}
_first_collect = threading.Event()

_GIN_RE = re.compile(
    r'\[GIN\].*\|\s*(\d+)\s*\|\s*([^\|]+)\|\s*[^\|]+\|\s*\w+\s+"([^"]+)"'
)

def _parse_duration(s):
    s = s.strip()
    if "\xb5s" in s or "us" in s:
        return float(re.sub(r"[^\d.]", "", s)) / 1_000_000
    elif s.endswith("ms"):
        return float(re.sub(r"[^\d.]", "", s)) / 1_000
    elif s.endswith("s"):
        return float(re.sub(r"[^\d.]", "", s))
    return 0.0

def _count_error(source):
    with _lock:
        collect_errors[source] = collect_errors.get(source, 0) + 1

def _journal_reader():
    """Background: tail Ollama journald GIN logs and accumulate counters.
    journalctl is restarted if it ever exits; restarts start at the tail
    (-n 0) so lines already counted are not counted twice."""
    global generate_counts, error_counts
    first = True
    while True:
        argv = ["journalctl", "-u", OLLAMA_UNIT, "-f", "--no-pager", "-o", "cat"]
        if not first:
            argv[1:1] = ["-n", "0"]
        first = False
        try:
            proc = subprocess.Popen(
                argv, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True
            )
            for line in proc.stdout:
                m = _GIN_RE.search(line)
                if not m:
                    continue
                status, duration_str, path = m.group(1), m.group(2), m.group(3).split("?")[0]
                with _lock:
                    request_counts[(path, status)] += 1
                    last_req_durations[path] = _parse_duration(duration_str)
                    if int(status) >= 400:
                        error_counts += 1
                    if path in ("/api/generate", "/api/chat"):
                        generate_counts += 1
            proc.wait()
        except Exception:
            pass
        _count_error("journal")
        time.sleep(10)

# ─── Hard-deadline subprocess runner ─────────────────────────────────────────

class CollectError(Exception):
    pass

_abandoned = {}                      # binary key -> Popen that would not die

def _run(key, argv, timeout=None):
    """Run argv with a hard deadline. Returns stdout text; raises on timeout,
    non-zero exit or a previous call of the same binary still hanging."""
    timeout = CMD_TIMEOUT if timeout is None else timeout
    prev = _abandoned.get(key)
    if prev is not None:
        if prev.poll() is None:
            raise CollectError(f"previous {key} call still hung (pid {prev.pid})")
        _abandoned.pop(key, None)
    proc = subprocess.Popen(
        argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, text=True, start_new_session=True
    )
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            proc.communicate(timeout=1)
        except subprocess.TimeoutExpired:
            _abandoned[key] = proc   # unkillable for now; skip this binary until it exits
        raise CollectError(f"{key} timed out after {timeout}s")
    if proc.returncode != 0:
        raise CollectError(f"{key} exited {proc.returncode}")
    return out

# ─── nvidia-smi ──────────────────────────────────────────────────────────────

def get_gpu_metrics():
    # memory.used / memory.total LAST, so the first nine columns (and their parsing) are what they always were;
    # the GB10 reports both as [N/A] (unified memory) and they stay None there
    fields = "name,uuid,temperature.gpu,power.draw,utilization.gpu,utilization.memory,clocks.current.graphics,clocks.current.sm,pstate,memory.used,memory.total,index"
    try:
        stdout = _run("nvidia-smi",
                      ["nvidia-smi", f"--query-gpu={fields}", "--format=csv,noheader,nounits"])
        out = []
        for line in stdout.strip().splitlines():
            p = [x.strip() for x in line.split(",")]
            if len(p) < 9:
                continue
            def _f(v, default=0.0):
                try: return float(v)
                except: return default
            pstate = int(p[8].replace("P", "")) if re.match(r"P\d", p[8]) else -1
            def _mib(i):   # MiB -> bytes; None when absent or [N/A]
                try: return float(p[i]) * 1048576 if len(p) > i else None
                except ValueError: return None
            out.append({
                "name": p[0], "uuid": p[1],
                "temp": _f(p[2]), "power": _f(p[3]),
                "util_gpu": _f(p[4]), "util_mem": _f(p[5]),
                "clk_gfx": _f(p[6]), "clk_sm": _f(p[7]),
                "pstate": pstate,
                "mem_used": _mib(9), "mem_total": _mib(10),
                "index": p[11] if len(p) > 11 and p[11].isdigit() else "",
            })
        return out
    except Exception:
        _count_error("nvidia_smi")
        return []

def get_gpu_pmon():
    """Per-process GPU utilization — shows Ollama SM% during inference."""
    try:
        stdout = _run("nvidia-smi", ["nvidia-smi", "pmon", "-c", "1"])
        procs = []
        for line in stdout.splitlines():
            if line.startswith("#") or not line.strip():
                continue
            parts = line.split()
            if len(parts) >= 9:
                def _safe(v): return float(v) if v not in ("-", "") else 0.0
                procs.append({
                    "gpu": parts[0], "pid": parts[1], "type": parts[2],
                    "sm": _safe(parts[3]), "mem": _safe(parts[4]),
                    "enc": _safe(parts[5]), "dec": _safe(parts[6]),
                    "name": parts[-1],   # command is the LAST column (newer nvidia-smi adds jpg/ofa/fb/ccpm)
                })
        return procs
    except Exception:
        _count_error("nvidia_smi_pmon")
        return []

# ─── Ollama API (read-only, never loads a model) ─────────────────────────────

def _ollama(path, source):
    try:
        out = _run("curl", ["curl", "-sf", "--max-time", str(max(1, CMD_TIMEOUT - 1)),
                            f"{OLLAMA_URL}{path}"])
        return json.loads(out)
    except Exception:
        _count_error(source)
        return None

def get_ollama_models():
    d = _ollama("/api/tags", "ollama_tags")
    return d.get("models", []) if d else []

def get_ollama_running():
    d = _ollama("/api/ps", "ollama_ps")
    return d.get("models", []) if d else []

# ─── Open WebUI usage (opt-in, READ-ONLY, aggregates only) ───────────────────
#
# PRIVACY: the queries below select only role, model_id, created_at, the token /
# speed numbers inside `usage`, and COUNT(DISTINCT user_id). They never select
# content, output, files, chat titles or any user field, and nothing from a row
# is ever logged. Results are cached; the database is read at most once per
# OPENWEBUI_REFRESH seconds, through a fresh mode=ro connection that is closed
# straight after (a WAL reader never blocks Open WebUI's writer).

_owui = None                         # last good aggregate dict
_owui_ok = False                     # the last read succeeded
_owui_ts = 0.0                       # wall clock of the last good read

_U_IN = ("COALESCE(json_extract(usage,'$.prompt_tokens'), json_extract(usage,'$.prompt_eval_count'), "
         "json_extract(usage,'$.input_tokens'), 0)")
_U_OUT = ("COALESCE(json_extract(usage,'$.completion_tokens'), json_extract(usage,'$.eval_count'), "
          "json_extract(usage,'$.output_tokens'), 0)")
_U_TPS = "json_extract(usage,'$.\"response_token/s\"')"
_U_OK = "(usage IS NOT NULL AND json_valid(usage))"

def _owui_zone():
    if OPENWEBUI_TZ:
        try:
            from zoneinfo import ZoneInfo
            return ZoneInfo(OPENWEBUI_TZ)
        except Exception:
            pass
    return None                      # the host's local zone

def read_openwebui(db_path=None, now=None):
    """One read of the Open WebUI database -> the aggregate dict. Raises on any error."""
    import sqlite3, datetime
    db_path = db_path or OPENWEBUI_DB
    now = time.time() if now is None else now
    uri = "file:" + urllib.request.pathname2url(db_path) + "?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=2.0, isolation_level=None, check_same_thread=False)
    try:
        con.execute("PRAGMA query_only = 1")
        con.execute("PRAGMA busy_timeout = 2000")
        # created_at is epoch SECONDS in v0.12; tolerate ms / ns if a later schema changes it
        mx = con.execute("SELECT MAX(created_at) FROM chat_message").fetchone()[0] or 0
        scale = 1e9 if mx > 1e17 else 1e6 if mx > 1e14 else 1e3 if mx > 1e11 else 1.0
        per_model = {}
        for model, n, tin, tout, tps_avg in con.execute(
                "SELECT COALESCE(model_id,''), COUNT(*), "
                "SUM(CASE WHEN %s THEN %s ELSE 0 END), SUM(CASE WHEN %s THEN %s ELSE 0 END), "
                "AVG(CASE WHEN %s AND %s > 0 THEN %s END) "
                "FROM chat_message WHERE role = 'assistant' GROUP BY COALESCE(model_id,'')"
                % (_U_OK, _U_IN, _U_OK, _U_OUT, _U_OK, _U_TPS, _U_TPS)):
            per_model[model or "unknown"] = {"queries": int(n or 0), "tokens_in": float(tin or 0),
                                             "tokens_out": float(tout or 0), "tps_avg": tps_avg, "tps_last": None}
        for model, tps in con.execute(
                "SELECT m, t FROM (SELECT COALESCE(model_id,'') AS m, %s AS t, "
                "ROW_NUMBER() OVER (PARTITION BY COALESCE(model_id,'') ORDER BY created_at DESC) AS rn "
                "FROM chat_message WHERE role = 'assistant' AND %s AND %s > 0) WHERE rn = 1"
                % (_U_TPS, _U_OK, _U_TPS)):
            if (model or "unknown") in per_model:
                per_model[model or "unknown"]["tps_last"] = tps
        users_24h = con.execute(
            "SELECT COUNT(DISTINCT user_id) FROM chat_message WHERE role = 'user' AND created_at >= ?",
            ((now - 86400) * scale,)).fetchone()[0] or 0
        # the last OPENWEBUI_DAYS local days, today = days_ago 0
        tz = _owui_zone()
        today = datetime.datetime.fromtimestamp(now, tz).date()
        def _midnight(d):
            if tz is not None:
                return datetime.datetime(d.year, d.month, d.day, tzinfo=tz).timestamp()
            return time.mktime((d.year, d.month, d.day, 0, 0, 0, 0, 0, -1))
        bounds = [_midnight(today - datetime.timedelta(days=k)) for k in range(OPENWEBUI_DAYS)]
        days = [{"queries": 0, "tokens_in": 0.0, "tokens_out": 0.0} for _ in range(OPENWEBUI_DAYS)]
        for ts, tin, tout in con.execute(
                "SELECT created_at, CASE WHEN %s THEN %s ELSE 0 END, CASE WHEN %s THEN %s ELSE 0 END "
                "FROM chat_message WHERE role = 'assistant' AND created_at >= ?" % (_U_OK, _U_IN, _U_OK, _U_OUT),
                (bounds[-1] * scale,)):
            t = (ts or 0) / scale
            for k, b in enumerate(bounds):
                if t >= b:
                    days[k]["queries"] += 1
                    days[k]["tokens_in"] += float(tin or 0)
                    days[k]["tokens_out"] += float(tout or 0)
                    break
    finally:
        con.close()
    return {"models": per_model, "users_24h": int(users_24h), "days": days}

def _openwebui_reader():
    global _owui, _owui_ok, _owui_ts
    while True:
        t0 = time.monotonic()
        try:
            agg = read_openwebui()
            with _lock:
                _owui, _owui_ok, _owui_ts = agg, True, time.time()
        except Exception:
            with _lock:
                _owui_ok = False
            _count_error("openwebui")
        time.sleep(max(5.0, OPENWEBUI_REFRESH - (time.monotonic() - t0)))

# ─── Background collector ────────────────────────────────────────────────────

def collect_once():
    global _snapshot, _last_collect_ts, _last_collect_mono, _last_collect_duration
    t0 = time.monotonic()
    snap = {
        "gpus": get_gpu_metrics(),
        "pmon": get_gpu_pmon(),
        "models": get_ollama_models(),
        "running": get_ollama_running(),
    }
    with _lock:
        _snapshot = snap
        _last_collect_ts = time.time()
        _last_collect_mono = time.monotonic()
        _last_collect_duration = _last_collect_mono - t0
    _first_collect.set()

def _collector():
    while True:
        t0 = time.monotonic()
        try:
            collect_once()
        except Exception:
            pass
        time.sleep(max(1.0, REFRESH_SECONDS - (time.monotonic() - t0)))

def collector_age():
    with _lock:
        last = _last_collect_mono
    return float("inf") if last == 0.0 else time.monotonic() - last

# ─── Metric rendering ────────────────────────────────────────────────────────

def _esc(v):
    return str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")

def _lbl(**kw):
    kw["host"] = HOSTNAME
    return "{" + ",".join(f'{k}="{_esc(v)}"' for k, v in kw.items()) + "}"

def render_metrics():
    lines = []

    def h(name, help_, type_="gauge"):
        lines.append(f"# HELP {name} {help_}")
        lines.append(f"# TYPE {name} {type_}")

    with _lock:
        snap = _snapshot

    if snap is not None:
        # ── GPU ──
        gpus = snap["gpus"]
        if gpus:
            h("gb10_gpu_temperature_celsius",       "GPU die temperature in Celsius")
            for g in gpus:
                lines.append(f'gb10_gpu_temperature_celsius{_lbl(gpu=g["uuid"][:8],name=g["name"])} {g["temp"]}')

            h("gb10_gpu_power_draw_watts",           "GPU power draw in Watts")
            for g in gpus:
                lines.append(f'gb10_gpu_power_draw_watts{_lbl(gpu=g["uuid"][:8],name=g["name"])} {g["power"]}')

            h("gb10_gpu_sm_utilization_percent",     "GPU streaming multiprocessor utilization %")
            for g in gpus:
                lines.append(f'gb10_gpu_sm_utilization_percent{_lbl(gpu=g["uuid"][:8],name=g["name"])} {g["util_gpu"]}')

            h("gb10_gpu_memory_bandwidth_percent",   "GPU memory bandwidth utilization %")
            for g in gpus:
                lines.append(f'gb10_gpu_memory_bandwidth_percent{_lbl(gpu=g["uuid"][:8],name=g["name"])} {g["util_mem"]}')

            h("gb10_gpu_clock_graphics_mhz",         "GPU graphics/compute clock in MHz")
            for g in gpus:
                lines.append(f'gb10_gpu_clock_graphics_mhz{_lbl(gpu=g["uuid"][:8],name=g["name"])} {g["clk_gfx"]}')

            h("gb10_gpu_clock_sm_mhz",               "GPU SM clock in MHz")
            for g in gpus:
                lines.append(f'gb10_gpu_clock_sm_mhz{_lbl(gpu=g["uuid"][:8],name=g["name"])} {g["clk_sm"]}')

            h("gb10_gpu_pstate",                     "GPU performance state (0=max perf, 8=idle)")
            for g in gpus:
                lines.append(f'gb10_gpu_pstate{_lbl(gpu=g["uuid"][:8],name=g["name"])} {g["pstate"]}')

            # 2026-10-15: only GPUs with their own memory report it (the GB10's unified memory is [N/A] -> absent there)
            mem = [g for g in gpus if g.get("mem_total") is not None]
            if mem:
                h("gb10_gpu_memory_used_bytes",      "GPU framebuffer memory in use, bytes (nvidia-smi memory.used)")
                for g in mem:
                    if g.get("mem_used") is not None:
                        lines.append(f'gb10_gpu_memory_used_bytes{_lbl(gpu=g["uuid"][:8],name=g["name"],index=g.get("index",""))} {g["mem_used"]:.0f}')
                h("gb10_gpu_memory_total_bytes",     "GPU framebuffer memory size, bytes (nvidia-smi memory.total)")
                for g in mem:
                    lines.append(f'gb10_gpu_memory_total_bytes{_lbl(gpu=g["uuid"][:8],name=g["name"],index=g.get("index",""))} {g["mem_total"]:.0f}')

        # ── GPU per-process ──
        pmon = snap["pmon"]
        if pmon:
            h("gb10_gpu_process_sm_percent",         "Per-process GPU SM utilization")
            for p in pmon:
                lines.append(f'gb10_gpu_process_sm_percent{_lbl(gpu=p["gpu"],pid=p["pid"],process=p["name"],type=p["type"])} {p["sm"]}')

            h("gb10_gpu_process_memory_percent",     "Per-process GPU memory bandwidth utilization")
            for p in pmon:
                lines.append(f'gb10_gpu_process_memory_percent{_lbl(gpu=p["gpu"],pid=p["pid"],process=p["name"],type=p["type"])} {p["mem"]}')

        # ── Ollama model inventory ──
        models  = snap["models"]
        running = snap["running"]
        running_set = {m["name"] for m in running}

        h("gb10_ollama_up",                          "1 if Ollama API is reachable")
        lines.append(f'gb10_ollama_up{_lbl()} {1 if models is not None else 0}')

        h("gb10_ollama_model_count",                 "Total installed Ollama models")
        lines.append(f'gb10_ollama_model_count{_lbl()} {len(models)}')

        h("gb10_ollama_loaded_model_count",          "Number of models currently loaded in memory")
        lines.append(f'gb10_ollama_loaded_model_count{_lbl()} {len(running)}')

        h("gb10_ollama_model_size_bytes",            "Disk size of installed model in bytes")
        for m in models:
            d = m.get("details", {})
            lines.append(
                f'gb10_ollama_model_size_bytes{_lbl(model=m["name"],family=d.get("family",""),params=d.get("parameter_size",""),quant=d.get("quantization_level",""))} {m.get("size",0)}'
            )

        h("gb10_ollama_model_running",               "1 if model is currently loaded into GPU/unified memory")
        for m in models:
            is_run = 1 if m["name"] in running_set else 0
            lines.append(f'gb10_ollama_model_running{_lbl(model=m["name"])} {is_run}')

        if running:
            h("gb10_ollama_running_model_size_bytes","Size of currently loaded model in bytes")
            for m in running:
                lines.append(f'gb10_ollama_running_model_size_bytes{_lbl(model=m["name"])} {m.get("size",0)}')

            h("gb10_ollama_running_model_expires_seconds", "Seconds until model is unloaded from memory (0=keep_alive default)")
            for m in running:
                expires = m.get("expires_at", "")
                if expires and expires != "0001-01-01T00:00:00Z":
                    try:
                        import datetime
                        exp = datetime.datetime.fromisoformat(expires.replace("Z", "+00:00"))
                        ttl = max(0, (exp - datetime.datetime.now(datetime.timezone.utc)).total_seconds())
                    except Exception:
                        ttl = 0
                else:
                    ttl = 0
                lines.append(f'gb10_ollama_running_model_expires_seconds{_lbl(model=m["name"])} {ttl}')

        # ── Request counters (from journald) ──
        with _lock:
            rc = dict(request_counts)
            gc = generate_counts
            ec = error_counts
            lrd = dict(last_req_durations)

        h("gb10_ollama_requests_total",              "Total Ollama API requests since exporter start", "counter")
        for (path, status), count in rc.items():
            lines.append(f'gb10_ollama_requests_total{_lbl(path=path,status=status)} {count}')

        h("gb10_ollama_generate_requests_total",     "Total /api/generate + /api/chat calls since start", "counter")
        lines.append(f'gb10_ollama_generate_requests_total{_lbl()} {gc}')

        h("gb10_ollama_request_errors_total",        "Total HTTP 4xx/5xx Ollama responses since start", "counter")
        lines.append(f'gb10_ollama_request_errors_total{_lbl()} {ec}')

        h("gb10_ollama_last_request_duration_seconds","Duration of the most recent request to each endpoint")
        for path, dur in lrd.items():
            lines.append(f'gb10_ollama_last_request_duration_seconds{_lbl(path=path)} {dur}')

    # ── Open WebUI usage aggregates (opt-in, 2026-10-15) ──
    if OPENWEBUI_DB:
        with _lock:
            ow, ok, owts = _owui, _owui_ok, _owui_ts
        h("openwebui_up",                            "1 if the last read-only read of the Open WebUI database succeeded")
        lines.append(f'openwebui_up{_lbl()} {1 if ok else 0}')
        h("openwebui_last_read_timestamp_seconds",   "Unix time of the last successful Open WebUI database read (0 = none yet)")
        lines.append(f'openwebui_last_read_timestamp_seconds{_lbl()} {owts:.3f}')
        if ow is not None:
            ms = ow["models"]
            h("openwebui_queries_total",             "Open WebUI assistant replies (one per query answered), all models", "counter")
            lines.append(f'openwebui_queries_total{_lbl()} {sum(m["queries"] for m in ms.values())}')
            h("openwebui_tokens_total",              "Open WebUI tokens, all models; direction=in (prompt) | out (completion)", "counter")
            lines.append(f'openwebui_tokens_total{_lbl(direction="in")} {sum(m["tokens_in"] for m in ms.values()):.0f}')
            lines.append(f'openwebui_tokens_total{_lbl(direction="out")} {sum(m["tokens_out"] for m in ms.values()):.0f}')
            h("openwebui_model_queries_total",       "Open WebUI assistant replies per model", "counter")
            for name, m in sorted(ms.items()):
                lines.append(f'openwebui_model_queries_total{_lbl(model=name)} {m["queries"]}')
            h("openwebui_model_tokens_total",        "Open WebUI tokens per model; direction=in | out", "counter")
            for name, m in sorted(ms.items()):
                lines.append(f'openwebui_model_tokens_total{_lbl(model=name,direction="in")} {m["tokens_in"]:.0f}')
                lines.append(f'openwebui_model_tokens_total{_lbl(model=name,direction="out")} {m["tokens_out"]:.0f}')
            h("openwebui_model_response_tokens_per_second_avg", "Mean response tokens/s per model over every reply that reports it")
            for name, m in sorted(ms.items()):
                if m["tps_avg"] is not None:
                    lines.append(f'openwebui_model_response_tokens_per_second_avg{_lbl(model=name)} {m["tps_avg"]:.2f}')
            h("openwebui_model_response_tokens_per_second_last", "Response tokens/s of the most recent reply per model")
            for name, m in sorted(ms.items()):
                if m["tps_last"] is not None:
                    lines.append(f'openwebui_model_response_tokens_per_second_last{_lbl(model=name)} {m["tps_last"]:.2f}')
            h("openwebui_active_users_24h",          "Number of distinct users who sent a message in the last 24 h (a count only)")
            lines.append(f'openwebui_active_users_24h{_lbl()} {ow["users_24h"]}')
            h("openwebui_day_queries",               "Assistant replies per local day; days_ago=0 is today")
            for k, d in enumerate(ow["days"]):
                lines.append(f'openwebui_day_queries{_lbl(days_ago=k)} {d["queries"]}')
            h("openwebui_day_tokens",                "Tokens per local day; days_ago=0 is today, direction=in | out")
            for k, d in enumerate(ow["days"]):
                lines.append(f'openwebui_day_tokens{_lbl(days_ago=k,direction="in")} {d["tokens_in"]:.0f}')
                lines.append(f'openwebui_day_tokens{_lbl(days_ago=k,direction="out")} {d["tokens_out"]:.0f}')

    # ── Exporter self-health (new 2026-10-08) ──
    with _lock:
        ts = _last_collect_ts
        dur = _last_collect_duration
        errs = dict(collect_errors)

    h("gb10_exporter_last_collect_timestamp_seconds", "Unix time the last background collection cycle finished (0 = none yet)")
    lines.append(f'gb10_exporter_last_collect_timestamp_seconds{_lbl()} {ts:.3f}')

    h("gb10_exporter_collect_duration_seconds",  "Wall time of the last background collection cycle")
    lines.append(f'gb10_exporter_collect_duration_seconds{_lbl()} {dur:.3f}')

    h("gb10_exporter_collect_errors_total",      "Failed or timed-out collection calls by source since exporter start", "counter")
    for source in COLLECT_SOURCES:
        lines.append(f'gb10_exporter_collect_errors_total{_lbl(source=source)} {errs.get(source, 0)}')

    return "\n".join(lines) + "\n"


class Handler(BaseHTTPRequestHandler):
    timeout = CONN_TIMEOUT   # applied to the socket in setup(): a silent client is dropped

    def do_GET(self):
        if self.path == "/metrics":
            body = render_metrics().encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path in ("/", "/health"):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"OK")
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *_):
        pass


class Server(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    request_queue_size = 64

    def __init__(self, *a, **kw):
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        super().__init__(*a, **kw)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)   # over the cap: drop, never queue
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

# ─── systemd notify / watchdog ───────────────────────────────────────────────

def _sd_notify(msg):
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.connect(addr)
            s.sendall(msg.encode())
    except OSError:
        pass

def _healthy():
    """True only if a real request through the listening socket succeeds AND
    the collector finished a cycle recently."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health", timeout=3) as r:
            if r.status != 200:
                return False
    except Exception:
        return False
    return collector_age() < STALE_SECONDS

def _watchdog():
    usec = int(os.environ.get("WATCHDOG_USEC", "0") or 0)
    if not usec:
        return
    interval = max(1.0, usec / 1_000_000 / 3)
    while True:
        if _healthy():
            _sd_notify("WATCHDOG=1")
        time.sleep(interval)


if __name__ == "__main__":
    threading.Thread(target=_journal_reader, daemon=True, name="journal").start()
    threading.Thread(target=_collector, daemon=True, name="collector").start()
    if OPENWEBUI_DB:
        threading.Thread(target=_openwebui_reader, daemon=True, name="openwebui").start()
    # Serve the first scrape from real data, but never wait on a hung source for long.
    _first_collect.wait(timeout=4 * CMD_TIMEOUT + 10)
    server = Server(("0.0.0.0", PORT), Handler)
    print(f"GB10 AI Exporter on :{PORT}/metrics  host={HOSTNAME}  refresh={REFRESH_SECONDS}s"
          f"  ollama_unit={OLLAMA_UNIT}  openwebui={'on' if OPENWEBUI_DB else 'off'}", flush=True)
    _sd_notify("READY=1")
    threading.Thread(target=_watchdog, daemon=True, name="watchdog").start()
    server.serve_forever()
