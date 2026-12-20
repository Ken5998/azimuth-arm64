#!/usr/bin/env python3
# Measures what holds Azimuth back on an x86_64 handheld (ROG Ally, Steam
# Deck, Legion Go) running SteamOS or another Linux with amdgpu: CPU per core
# and per Azimuth thread, CPU and GPU clocks, GPU load, APU power, RAM, swap
# and page faults, plus the audio server's settings and Azimuth's log.
#
# Start a race first, then run it over SSH while you keep playing:
#   python3 ally-sample.py [seconds] [interval]
# or straight from GitHub:
#   curl -fsSL <raw url of this file> | python3 - 120
#
# It writes ~/azimuth-sample-<time>/ and a .tar.gz of it, and prints a short
# summary you can paste as text.
import glob, os, shutil, statistics, subprocess, sys, tarfile, time

DURATION = float(sys.argv[1]) if len(sys.argv) > 1 else 120
INTERVAL = float(sys.argv[2]) if len(sys.argv) > 2 else 0.5
HOME = os.path.expanduser("~")
TICK = os.sysconf("SC_CLK_TCK")
STAMP = time.strftime("%Y%m%d-%H%M%S")
OUT = os.path.join(HOME, f"azimuth-sample-{STAMP}")
ENV_KEYS = ("PULSE_LATENCY_MSEC", "WINEDLLOVERRIDES", "SteamAppId", "SteamGameId",
            "STEAM_COMPAT_TOOL_PATHS", "STEAM_COMPAT_DATA_PATH", "MANGOHUD", "ENABLE_GAMESCOPE_WSI",
            "WINE_CPU_TOPOLOGY", "WINEESYNC", "WINEFSYNC", "WINE_LARGE_ADDRESS_AWARE")
ENV_PREFIXES = ("PROTON_", "DXVK_", "VKD3D_", "RADV_", "AMD_", "MESA_", "VK_", "PIPEWIRE_", "PULSE_")


def read(path, limit=None):
    try:
        with open(path, errors="replace") as f:
            return f.read(limit) if limit else f.read()
    except OSError:
        return ""


def run(cmd, timeout=5):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return (p.stdout + p.stderr).strip()
    except (OSError, subprocess.SubprocessError) as e:
        return f"({cmd[0]}: {e.__class__.__name__})"


def to_int(text, default=None):
    try:
        return int(text.strip())
    except (ValueError, AttributeError):
        return default


# ---------------------------------------------------------------- hardware

def hwmon(name):
    for d in glob.glob("/sys/class/hwmon/hwmon*"):
        if read(d + "/name").strip() == name:
            return d
    return None


def amdgpu_device():
    for card in sorted(glob.glob("/sys/class/drm/card[0-9]")):
        dev = card + "/device"
        if os.path.exists(dev + "/gpu_busy_percent"):
            return dev
    return None


GPU = amdgpu_device()
GPU_HW = hwmon("amdgpu")
CPU_HW = hwmon("k10temp")


def gpu_power_w():
    if not GPU_HW:
        return None
    for f in ("power1_average", "power1_input"):
        v = to_int(read(f"{GPU_HW}/{f}"))
        if v is not None:
            return v / 1e6
    return None


def gpu_mhz():
    if GPU_HW:
        v = to_int(read(GPU_HW + "/freq1_input"))
        if v:
            return v / 1e6
    if GPU:
        for line in read(GPU + "/pp_dpm_sclk").splitlines():
            if line.strip().endswith("*"):
                return to_int(line.split(":")[1].lower().replace("mhz", "").replace("*", ""))
    return None


def power_cap_w():
    """Sustained APU power limit: amdgpu's cap, else the ASUS PPT (what SteamOS's TDP slider sets on the Ally)."""
    if GPU_HW:
        v = to_int(read(GPU_HW + "/power1_cap"))
        if v:
            return v / 1e6, "amdgpu power1_cap"
    for f in glob.glob("/sys/class/firmware-attributes/*/attributes/ppt_pl1_spl/current_value"):
        v = to_int(read(f))
        if v:
            return float(v), "asus ppt_pl1_spl"
    return None, None


def sclk_levels():
    out = []
    for line in read(GPU + "/pp_dpm_sclk").splitlines() if GPU else []:
        v = to_int(line.split(":")[1].lower().replace("mhz", "").replace("*", "")) if ":" in line else None
        if v:
            out.append(v)
    return out


def azimuth_settings(adir):
    log = os.path.join(adir or "", "data", "logs", "azimuth.log")
    last = ""
    for line in read(log).splitlines():
        if " settings: " in line:
            last = line.split(" settings: ", 1)[1]
    return last


def temp(hw, f="temp1_input"):
    v = to_int(read(f"{hw}/{f}")) if hw else None
    return v / 1000 if v is not None else None


def cpu_mhz():
    vals = [to_int(read(f)) for f in glob.glob("/sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_cur_freq")]
    vals = [v / 1000 for v in vals if v]
    return (statistics.mean(vals), max(vals)) if vals else (None, None)


def cpu_times():
    rows = {}
    for line in read("/proc/stat").splitlines():
        if line.startswith("cpu") and line[3:4].isdigit():
            p = line.split()
            vals = list(map(int, p[1:]))
            rows[p[0]] = (sum(vals), vals[3] + vals[4])
    return rows


def meminfo():
    out = {}
    for line in read("/proc/meminfo").splitlines():
        k, _, v = line.partition(":")
        out[k] = to_int(v.split()[0], 0) if v.split() else 0
    return out


def vmstat():
    out = {}
    for line in read("/proc/vmstat").splitlines():
        k, _, v = line.partition(" ")
        out[k] = to_int(v, 0)
    return out


def vram_mb(kind):
    v = to_int(read(f"{GPU}/mem_info_{kind}")) if GPU else None
    return v // (1024 * 1024) if v is not None else None


# ---------------------------------------------------------------- Azimuth

def azimuth_pids():
    pids = []
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        comm = read(f"/proc/{pid}/comm").strip().lower()
        cmd = read(f"/proc/{pid}/cmdline").lower()
        if comm.endswith(".exe") and ("azimuth" in cmd or "forza" in cmd or "azimuth" in comm):
            pids.append(pid)
    return pids


def threads(pids):
    out = {}
    for pid in pids:
        for task in glob.glob(f"/proc/{pid}/task/*"):
            stat = read(task + "/stat")
            if not stat:
                continue
            rest = stat.rsplit(")", 1)[1].split()
            out[task] = (read(task + "/comm").strip(), int(rest[11]) + int(rest[12]))
    return out


def proc_faults(pids):
    maj = rss = 0
    for pid in pids:
        stat = read(f"/proc/{pid}/stat")
        if stat:
            rest = stat.rsplit(")", 1)[1].split()
            maj += int(rest[9])
            rss += int(rest[21]) * os.sysconf("SC_PAGE_SIZE")
    return maj, rss // (1024 * 1024)


def azimuth_dir(pids):
    seen = []
    for pid in pids + [p for p in os.listdir("/proc") if p.isdigit()]:
        args = read(f"/proc/{pid}/cmdline").split("\0")
        if not any("azimuth" in a.lower() for a in args):
            continue
        for a in args:
            if a.lower().endswith("azimuth.exe"):
                path = a
                if len(a) > 2 and a[1] == ":":
                    path = a[2:].replace("\\", "/") if a[0].lower() == "z" else ""
                if path and os.path.isfile(path):
                    return os.path.dirname(os.path.abspath(path))
        try:
            cwd = os.readlink(f"/proc/{pid}/cwd")
            if os.path.isfile(os.path.join(cwd, "azimuth.exe")):
                return cwd
            seen.append(cwd)
        except OSError:
            pass
    return None


def environ(pid):
    raw = read(f"/proc/{pid}/environ")
    env = dict(e.split("=", 1) for e in raw.split("\0") if "=" in e)
    keep = {k: v for k, v in env.items() if k in ENV_KEYS or k.startswith(ENV_PREFIXES)}
    return keep


# ---------------------------------------------------------------- info

def first_line(path):
    return read(path).strip().splitlines()[0] if read(path).strip() else ""


def static_info(pids, adir):
    lines = []
    w = lines.append
    osr = dict(l.split("=", 1) for l in read("/etc/os-release").splitlines() if "=" in l)
    w(f"os: {osr.get('PRETTY_NAME', '?').strip(chr(34))} {osr.get('VERSION_ID', '')} build {osr.get('BUILD_ID', '')}")
    w(f"kernel: {os.uname().release}")
    w(f"board: {first_line('/sys/class/dmi/id/board_vendor')} {first_line('/sys/class/dmi/id/product_name')} "
      f"bios {first_line('/sys/class/dmi/id/bios_version')}")
    model = next((l.split(":", 1)[1].strip() for l in read("/proc/cpuinfo").splitlines()
                  if l.startswith("model name")), "?")
    w(f"cpu: {model}, {os.cpu_count()} threads, smt {first_line('/sys/devices/system/cpu/smt/control')}")
    cf = "/sys/devices/system/cpu/cpu0/cpufreq/"
    w(f"cpufreq: driver {first_line(cf + 'scaling_driver')}, governor {first_line(cf + 'scaling_governor')}, "
      f"epp {first_line(cf + 'energy_performance_preference')}, max {to_int(read(cf + 'scaling_max_freq'), 0) // 1000} MHz, "
      f"boost {first_line('/sys/devices/system/cpu/cpufreq/boost') or '?'}")
    online = sorted(glob.glob("/sys/devices/system/cpu/cpu[0-9]*/online"))
    off = [p.split("/")[5] for p in online if read(p).strip() == "0"]
    if off:
        w(f"cpus offline: {' '.join(off)}")
    m = meminfo()
    w(f"ram: total {m.get('MemTotal', 0) // 1024} MB, available now {m.get('MemAvailable', 0) // 1024} MB, "
      f"swap total {m.get('SwapTotal', 0) // 1024} MB, used {(m.get('SwapTotal', 0) - m.get('SwapFree', 0)) // 1024} MB, "
      f"swappiness {first_line('/proc/sys/vm/swappiness')}")
    w("swaps:\n  " + "\n  ".join(read("/proc/swaps").strip().splitlines()))
    if GPU:
        w(f"gpu: vram (UMA carve-out) {vram_mb('vram_total')} MB, gtt {vram_mb('gtt_total')} MB, "
          f"perf level {first_line(GPU + '/power_dpm_force_performance_level')}")
        prof = [l for l in read(GPU + "/pp_power_profile_mode").splitlines() if "*" in l]
        if prof:
            w(f"gpu power profile: {prof[0].strip()}")
        w("gpu sclk levels: " + " | ".join(l.strip() for l in read(GPU + "/pp_dpm_sclk").splitlines()))
    cap, src = power_cap_w()
    w(f"apu power cap: {cap if cap else '?'} W ({src or 'not exposed'})")
    for f in sorted(glob.glob("/sys/devices/platform/asus-nb-wmi/ppt_*") +
                    glob.glob("/sys/class/firmware-attributes/*/attributes/ppt_*/current_value") +
                    glob.glob("/sys/devices/platform/asus-nb-wmi/throttle_thermal_policy")):
        w(f"asus {f.replace('/sys/', '')}: {first_line(f)}")
    tdp = glob.glob("/sys/class/firmware-attributes/*/attributes/ppt_pl1_spl")
    if not tdp and not glob.glob("/sys/devices/platform/asus-nb-wmi/ppt_*"):
        w("asus ppt: not exposed")
    w(f"azimuth pids: {' '.join(pids) or 'NONE FOUND - is the game running?'}")
    for pid in pids:
        w(f"  {pid} {read(f'/proc/{pid}/comm').strip()}: {read(f'/proc/{pid}/cmdline').replace(chr(0), ' ')[:300]}")
    if pids:
        env = environ(pids[0])
        w("azimuth environment:")
        for k in sorted(env):
            w(f"  {k}={env[k][:300]}")
        # Proton build: look for the compat tool's version file
        for tool in env.get("STEAM_COMPAT_TOOL_PATHS", "").split(":"):
            v = read(os.path.join(tool, "version")).strip()
            if v:
                w(f"  proton version file ({tool}): {v}")
    w(f"azimuth dir: {adir or 'not found'}")
    return "\n".join(lines) + "\n"


def audio_info():
    parts = []
    for cmd in (["pw-metadata", "-n", "settings", "0"], ["pactl", "info"], ["pactl", "list", "short", "sinks"],
                ["wpctl", "status"]):
        parts.append(f"$ {' '.join(cmd)}\n{run(cmd)}\n")
    return "\n".join(parts)


def pw_top():
    out = run(["pw-top", "-b", "-n", "2"], timeout=12)
    return out


def copy_azimuth_files(adir):
    if not adir:
        return
    log = os.path.join(adir, "data", "logs", "azimuth.log")
    if os.path.isfile(log):
        text = read(log)
        lines = text.splitlines()
        with open(os.path.join(OUT, "azimuth.log"), "w") as f:
            f.write("\n".join(lines[-5000:]) + "\n")
    n = 0
    for pat in ("*.ini", "*.json", "*.toml", "*.cfg", "data/*.ini", "data/*.json", "data/*.toml", "data/*.cfg",
                "data/settings/*", "data/config/*", "settings/*"):
        for f in glob.glob(os.path.join(adir, pat)):
            if n >= 30 or not os.path.isfile(f) or os.path.getsize(f) > 256 * 1024:
                continue
            rel = os.path.relpath(f, adir).replace("/", "__")
            shutil.copy(f, os.path.join(OUT, "azimuth-" + rel))
            n += 1


# ---------------------------------------------------------------- main

def fmt(v, nd=0):
    return "" if v is None else f"{v:.{nd}f}"


def main():
    pids = azimuth_pids()
    if not pids:
        print("Azimuth is not running: start a race first, then run this again.")
        sys.exit(1)
    os.makedirs(OUT, exist_ok=True)
    adir = azimuth_dir(pids)
    with open(os.path.join(OUT, "info.txt"), "w") as f:
        f.write(static_info(pids, adir))
    with open(os.path.join(OUT, "audio.txt"), "w") as f:
        f.write(audio_info())
        f.write("\n$ pw-top -b -n 2 (start)\n" + pw_top() + "\n")

    cores = sorted(cpu_times(), key=lambda c: int(c[3:]))
    csv = open(os.path.join(OUT, "samples.csv"), "w")
    csv.write("t,cpu_total_pct,cpu_mhz_avg,cpu_mhz_max,cpu_temp_c,gpu_busy_pct,gpu_mhz,gpu_temp_c,apu_power_w,"
              "vram_used_mb,gtt_used_mb,mem_avail_mb,swap_used_mb,swap_in_pages_s,swap_out_pages_s,"
              "major_faults_s,azimuth_major_faults_s,azimuth_rss_mb,azimuth_cpu_pct,busiest_thread,busiest_thread_pct,"
              + ",".join(f"{c}_pct" for c in cores) + "\n")

    prev_cpu, prev_vm = cpu_times(), vmstat()
    prev_thr = threads(pids)
    first_thr = dict(prev_thr)
    prev_maj, _ = proc_faults(pids)
    peak = {}      # task -> max pct over one sample
    pegged = {}    # task -> samples above 90 %
    rows = []
    start = prev_t = time.monotonic()
    print(f"Sampling for {DURATION:.0f} s, keep driving...", flush=True)
    while time.monotonic() - start < DURATION:
        time.sleep(INTERVAL)
        now = time.monotonic()
        dt = now - prev_t
        pids_now = azimuth_pids()
        if not pids_now:
            print("Azimuth closed, stopping early.")
            break
        cpu, vm, thr = cpu_times(), vmstat(), threads(pids_now)
        maj, rss = proc_faults(pids_now)
        mem = meminfo()

        per_core, tot_all, idle_all = [], 0, 0
        for c in cores:
            tot = cpu[c][0] - prev_cpu[c][0]
            idle = cpu[c][1] - prev_cpu[c][1]
            tot_all += tot
            idle_all += idle
            per_core.append(f"{(1 - idle / tot) * 100:.0f}" if tot else "")
        cpu_total = (1 - idle_all / tot_all) * 100 if tot_all else 0

        az_ticks, busiest = 0, ("", 0.0)
        for k, (name, t) in thr.items():
            if k not in prev_thr:
                continue
            d = t - prev_thr[k][1]
            az_ticks += d
            pct = d / TICK / dt * 100
            peak[k] = max(peak.get(k, 0), pct)
            if pct > 90:
                pegged[k] = pegged.get(k, 0) + 1
            if pct > busiest[1]:
                busiest = (name, pct)
        az_pct = az_ticks / TICK / dt * 100

        swin = (vm.get("pswpin", 0) - prev_vm.get("pswpin", 0)) / dt
        swout = (vm.get("pswpout", 0) - prev_vm.get("pswpout", 0)) / dt
        majf = (vm.get("pgmajfault", 0) - prev_vm.get("pgmajfault", 0)) / dt
        az_majf = (maj - prev_maj) / dt
        mhz_avg, mhz_max = cpu_mhz()
        busy = to_int(read(GPU + "/gpu_busy_percent")) if GPU else None
        row = dict(t=now - start, cpu=cpu_total, mhz=mhz_avg, mhzmax=mhz_max, ctemp=temp(CPU_HW),
                   gbusy=busy, gmhz=gpu_mhz(), gtemp=temp(GPU_HW), power=gpu_power_w(),
                   vram=vram_mb("vram_used"), gtt=vram_mb("gtt_used"),
                   avail=mem.get("MemAvailable", 0) // 1024,
                   swap=(mem.get("SwapTotal", 0) - mem.get("SwapFree", 0)) // 1024,
                   swin=swin, swout=swout, majf=majf, azmajf=az_majf, rss=rss, az=az_pct,
                   bname=busiest[0], bpct=busiest[1])
        rows.append(row)
        csv.write(",".join([fmt(row["t"], 1), fmt(row["cpu"]), fmt(row["mhz"]), fmt(row["mhzmax"]), fmt(row["ctemp"]),
                            fmt(row["gbusy"]), fmt(row["gmhz"]), fmt(row["gtemp"]), fmt(row["power"], 1),
                            fmt(row["vram"]), fmt(row["gtt"]), fmt(row["avail"]), fmt(row["swap"]),
                            fmt(swin), fmt(swout), fmt(majf), fmt(az_majf), fmt(rss), fmt(az_pct),
                            busiest[0].replace(",", " "), fmt(busiest[1])] + per_core) + "\n")
        csv.flush()
        prev_cpu, prev_vm, prev_thr, prev_maj, prev_t = cpu, vm, thr, maj, now

    total = max(prev_t - start, 1e-6)
    usage = []
    for k, (name, t) in prev_thr.items():
        if k in first_thr:
            usage.append(((t - first_thr[k][1]) / TICK / total * 100, name, k))
    usage.sort(reverse=True)
    with open(os.path.join(OUT, "threads.txt"), "w") as f:
        f.write("avg%   peak%  >90%samples  name                     task\n")
        for pct, name, k in usage[:40]:
            f.write(f"{pct:5.1f}  {peak.get(k, 0):5.0f}  {pegged.get(k, 0):6d}       {name:<24} {k}\n")
    with open(os.path.join(OUT, "audio.txt"), "a") as f:
        f.write("\n$ pw-top -b -n 2 (end)\n" + pw_top() + "\n")
    copy_azimuth_files(adir)

    summary = summarize(rows, usage, peak, pegged, azimuth_settings(adir))
    with open(os.path.join(OUT, "summary.txt"), "w") as f:
        f.write(summary)
    tar = OUT + ".tar.gz"
    with tarfile.open(tar, "w:gz") as t:
        t.add(OUT, arcname=os.path.basename(OUT))
    print(summary)
    print(f"Files: {OUT}/ and {tar}")


def stats(rows, key):
    vals = [r[key] for r in rows if r[key] is not None]
    if not vals:
        return None
    vals.sort()
    return dict(avg=statistics.mean(vals), min=vals[0], max=vals[-1], p95=vals[int(0.95 * (len(vals) - 1))])


def summarize(rows, usage, peak, pegged, settings=""):
    L = []
    w = L.append
    m = meminfo()
    w("==== Azimuth sample summary ====")
    w(f"samples {len(rows)} over {rows[-1]['t'] if rows else 0:.0f} s")
    w(f"ram {m.get('MemTotal', 0) // 1024} MB, vram carve-out {vram_mb('vram_total')} MB, swap total {m.get('SwapTotal', 0) // 1024} MB")
    cap, src = power_cap_w()
    w(f"apu power cap {cap if cap else '?'} W ({src or 'not exposed'})")
    if settings:
        w(f"azimuth: {settings[:400]}")
    if not rows:
        return "\n".join(L) + "\n"

    def line(label, key, unit="", nd=0):
        s = stats(rows, key)
        if s:
            w(f"{label:<22} avg {s['avg']:.{nd}f}{unit}  p95 {s['p95']:.{nd}f}{unit}  min {s['min']:.{nd}f}{unit}  max {s['max']:.{nd}f}{unit}")

    line("cpu total", "cpu", "%")
    line("cpu clock avg", "mhz", " MHz")
    line("cpu clock max core", "mhzmax", " MHz")
    line("cpu temp", "ctemp", " C")
    line("gpu busy", "gbusy", "%")
    line("gpu clock", "gmhz", " MHz")
    line("gpu temp", "gtemp", " C")
    line("apu power", "power", " W", 1)
    line("vram used", "vram", " MB")
    line("gtt used", "gtt", " MB")
    line("mem available", "avail", " MB")
    line("swap used", "swap", " MB")
    line("swap in", "swin", " pg/s")
    line("swap out", "swout", " pg/s")
    line("major faults (all)", "majf", "/s")
    line("major faults azimuth", "azmajf", "/s")
    line("azimuth rss", "rss", " MB")
    line("azimuth cpu", "az", "% of 1 core")
    w("busiest azimuth threads (avg% / peak% / samples >90%):")
    for pct, name, k in usage[:8]:
        w(f"  {pct:5.1f}  {peak.get(k, 0):5.0f}  {pegged.get(k, 0):4d}  {name}")

    hints = []
    n = len(rows)
    swin = stats(rows, "swin")
    avail = stats(rows, "avail")
    if (swin and swin["p95"] > 1000) or (avail and avail["min"] < 700):
        hints.append("MEMORY: the game swaps hard or RAM runs out -> stutter and audio drops. "
                     "Lower the UMA/VRAM carve-out in BIOS, close other apps, check swap.")
    azmaj = stats(rows, "azmajf")
    if azmaj and azmaj["p95"] > 1000:
        hints.append("PAGE FAULTS: Azimuth keeps reading from disk/swap (major faults).")
    for pct, name, k in usage[:6]:
        if pegged.get(k, 0) > 0.3 * n:
            hints.append(f"CPU: thread '{name}' is above 90% of a core in {pegged[k] * 100 // n}% of samples "
                         f"-> single-thread bound, more CPU clock (TDP) helps.")
    g = stats(rows, "gbusy")
    if g and g["avg"] > 90:
        hints.append("GPU: busy above 90% on average -> GPU bound, lower resolution/settings or raise TDP.")
    mh = stats(rows, "mhz")
    pw = stats(rows, "power")
    if cap and pw and pw["avg"] > 0.9 * cap:
        hints.append(f"POWER: APU at its {cap:.0f} W limit the whole time -> raise the TDP limit "
                     f"(Steam quick menu > Performance).")
    gm = stats(rows, "gmhz")
    levels = sclk_levels()
    if gm and levels and gm["p95"] <= levels[0] and g and g["avg"] > 60:
        hints.append(f"GPU CLOCK: stuck at its lowest level ({levels[0]} MHz of {levels[-1]}) while busy -> power limit.")
    if "anti-aliasing 4x" in settings or "anti-aliasing 2x" in settings:
        hints.append("MSAA is on (Azimuth > Antialiasing); Off saves a lot of GPU at 720p.")
    if mh and mh["avg"] < 2200:
        hints.append(f"CPU CLOCK: average {mh['avg']:.0f} MHz is low for a Zen 4 -> TDP or power profile limits it.")
    w("hints:" if hints else "hints: nothing obvious; send the .tar.gz")
    for h in hints:
        w("  - " + h)
    return "\n".join(L) + "\n"


if __name__ == "__main__":
    main()
