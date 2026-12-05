"""
Advanced analysis: a second, independent pass over an ArduPilot dataflash (.bin) log that adds what
analyzer.py / rca.py / investigator.py don't cover -- without changing anything they report.

    analyse(path) -> JSON-safe dict, or None for unsupported logs
        log-only checks; safe to run at the same time as the other engines
    combine(adv, report, investigation) -> adv
        adds the crash second opinion, which needs the other engines' results
    run_advanced(path, report, investigation)
        both, in one call

Checks are {"id", "title", "sev", "text", "t", "value"}, sev being ok / info / warn / crit -- the same
scale investigator.py's health checks use:
  - thrust loss by motor: ArduPilot's own "Potential Thrust Loss (n)" messages, with the motor's place
  - yaw balance: ArduPilot's own yaw-imbalance measure (the yaw rate-controller I-term as a share of
    ATC_RAT_YAW_IMAX; ArduPilot raises "Yaw Imbalance" above 50%), explained through the motor outputs
  - motor load: in hover, which side of the frame the motors push harder on (centre of gravity)
  - compass health: total field strength and how much it moves with battery current (motor
    interference, the idea behind ArduPilot's compassmot). analyzer.py's "COMPASS INTERFERENCE" alert
    looks at the swing of MagX alone, which changes every time the drone turns.
  - battery health: ArduPilot's own internal-resistance estimate (BAT.Res), per cell
  - flight-controller load: CPU load and slow ("long") main loops
  - log quality: dropped log messages, gaps in the recording, several flights in one file
  - crash second opinion (combine()): one verdict reconciling rca.py's crash confidence with how
    investigator.py says the flight actually ended

Only .bin dataflash logs are supported, like investigator.py.
"""
import re

import numpy as np

from investigator import _ok, fmt_t, read_dataflash, series

VERSION = 1

WANT = {"PARM", "MSG", "ARM", "MAG", "RCOU", "BAT", "PM", "DSF", "PIDY", "GPS", "CTUN", "VIBE"}

# AP_MotorsMatrix.cpp, per (FRAME_CLASS, FRAME_TYPE): each motor's angle from the nose (degrees,
# clockwise) and propeller spin direction, in motor-number order. Quad V uses the X layout's spin
# directions with weighted yaw factors.
FRAMES = {
    (1, 0): ("Quad +", [(90, "CCW"), (-90, "CCW"), (0, "CW"), (180, "CW")]),
    (1, 1): ("Quad X", [(45, "CCW"), (-135, "CCW"), (-45, "CW"), (135, "CW")]),
    (1, 2): ("Quad V", [(45, "CCW"), (-135, "CCW"), (-45, "CW"), (135, "CW")]),
    (1, 3): ("Quad H", [(45, "CW"), (-135, "CW"), (-45, "CCW"), (135, "CCW")]),
    (2, 0): ("Hexa +", [(0, "CW"), (180, "CCW"), (-120, "CW"), (60, "CCW"), (-60, "CCW"), (120, "CW")]),
    (2, 1): ("Hexa X", [(90, "CW"), (-90, "CCW"), (-30, "CW"), (150, "CCW"), (30, "CCW"), (-150, "CW")]),
    (3, 0): ("Octa +", [(0, "CW"), (180, "CW"), (45, "CCW"), (135, "CCW"), (-45, "CCW"), (-135, "CCW"), (-90, "CW"), (90, "CW")]),
    (3, 1): ("Octa X", [(22.5, "CW"), (-157.5, "CW"), (67.5, "CCW"), (157.5, "CCW"), (-22.5, "CCW"), (-112.5, "CCW"), (-67.5, "CW"), (112.5, "CW")]),
}

AIRBORNE_PCT = 25          # mean motor output above this (% of range) counts as flying
HOVER_SPEED = 1.5          # m/s ground speed
HOVER_CLIMB = 0.5          # m/s vertical speed
SPIN = {"CW": "clockwise", "CCW": "counter-clockwise"}
LEVEL_LABELS = {
    "CONFIRMED_CRASH": "confirmed crash", "PROBABLE_CRASH": "probable crash",
    "POSSIBLE_LOSS_OF_CONTROL": "possible loss of control", "WARNING": "warning", "NORMAL": "normal",
}


def position(angle):
    names = ["front", "front-right", "right", "back-right", "back", "back-left", "left", "front-left"]
    return names[int(((angle % 360) + 22.5) % 360 // 45)]


def _r(x, n=1):
    return None if x is None or not np.isfinite(x) else round(float(x), n)


def _params(M):
    m = M.get("PARM")
    if not m:
        return {}
    ni, vi = m.idx["Name"], m.idx["Value"]
    return {r[ni]: r[vi] for r in m.rows}


def _num(P, name, default=None):
    v = P.get(name)
    return v if _ok(v) else default


def _check(checks, cid, sev, title, text, t=None, value=None):
    checks.append({"id": cid, "sev": sev, "title": title, "text": text, "t": t, "value": value})


# ----------------------------------------------------------------------------------------------- flight state
def _motor_outputs(M, P):
    """RCOU motor outputs as % of the MOT_PWM range, the frame layout, and an airborne mask."""
    rc = M.get("RCOU")
    if rc is None or not rc.rows:
        return None
    frame = FRAMES.get((int(_num(P, "FRAME_CLASS", -1)), int(_num(P, "FRAME_TYPE", -1))))
    n = len(frame[1]) if frame else 4
    # Motor k is on whichever output SERVOn_FUNCTION = 32 + k says, defaulting to output k.
    chans = {}
    for name, val in P.items():
        mm = re.fullmatch(r"SERVO(\d+)_FUNCTION", name)
        if mm and _ok(val) and 33 <= int(val) <= 40:
            chans[int(val) - 32] = int(mm.group(1))
    cols = [rc.idx.get(f"C{chans.get(k, k)}") for k in range(1, n + 1)]
    if any(c is None for c in cols):
        return None
    lo, hi = _num(P, "MOT_PWM_MIN", 0) or 1000, _num(P, "MOT_PWM_MAX", 0) or 2000
    if hi <= lo:
        lo, hi = 1000, 2000
    ti = rc.idx["TimeUS"]
    t = np.array([r[ti] for r in rc.rows], float) / 1e6
    out = (np.array([[r[c] for c in cols] for r in rc.rows], float) - lo) / (hi - lo) * 100
    air = out.mean(axis=1) > AIRBORNE_PCT
    return {"t": t, "out": out, "air": air, "frame": frame}


def _at(times, src_t, src_v):
    """src (t, v) sampled at `times` (nearest-previous via linear interpolation)."""
    return np.interp(times, src_t, src_v) if len(src_t) else np.full(len(times), np.nan)


def _airborne_at(mo, times):
    return _at(times, mo["t"], mo["air"].astype(float)) > 0.5


def _arm_time(M, fallback):
    m = M.get("ARM")
    if m and m.rows and m.has("ArmState"):
        ti, si = m.idx["TimeUS"], m.idx["ArmState"]
        armed = [r[ti] / 1e6 for r in m.rows if r[si] == 1]
        if armed:
            return armed[0]
    return fallback


# ----------------------------------------------------------------------------------------------- checks
def _thrust_loss(M, mo, T, end_t, checks, metrics):
    m = M.get("MSG")
    if m is None:
        return
    ti, xi = m.idx["TimeUS"], m.idx["Message"]
    hits = {}
    for r in m.rows:
        mm = re.search(r"Potential Thrust Loss \((\d+)\)", r[xi])
        if mm:
            hits.setdefault(int(mm.group(1)), []).append(r[ti] / 1e6)
    metrics["thrust_loss_events"] = sum(len(v) for v in hits.values())
    for motor, times in sorted(hits.items()):
        where = ""
        if mo and mo["frame"] and motor <= len(mo["frame"][1]):
            angle, spin = mo["frame"][1][motor - 1]
            where = f" ({position(angle)}, spins {SPIN[spin]})"
        _check(checks, "thrust_loss", "crit", f"Thrust loss on motor {motor}",
               f"ArduPilot reported possible thrust loss on motor {motor}{where} {len(times)} time{'s' if len(times) > 1 else ''}, "
               f"first at {T(times[0])}. It was driving that motor at full power and still couldn't hold attitude. "
               f"Check that motor, its ESC, the propeller and the prop nut.", T(times[0]), motor)
        checks[-1]["before_end_s"] = round(end_t - times[-1], 1)


def _yaw_balance(M, P, mo, checks, metrics, motors):
    """ArduPilot's own yaw-imbalance measure, explained through the motor outputs."""
    imax = _num(P, "ATC_RAT_YAW_IMAX", 0) or 0.5
    yi = series(M, "PIDY", "I", None)
    share = sign = None
    if yi is not None and mo is not None:
        t = np.array(yi.t)
        v = np.array(yi.v, float)
        air = _airborne_at(mo, t) & np.isfinite(v)
        if air.sum() >= 50:
            i_med = float(np.median(v[air]))
            share = abs(i_med) / imax * 100
            sign = np.sign(i_med)
            metrics["yaw_i_pct"] = _r(share)

    bias = None
    if mo is not None and mo["frame"] and mo["air"].sum() >= 50:
        spins = [s for _a, s in mo["frame"][1]]
        avg = mo["out"][mo["air"]].mean(axis=0)
        cw = avg[[i for i, s in enumerate(spins) if s == "CW"]].mean()
        ccw = avg[[i for i, s in enumerate(spins) if s == "CCW"]].mean()
        bias = float(cw - ccw)
        metrics["yaw_bias_pts"] = _r(bias)
        motors["cw_minus_ccw"] = _r(bias)

    if share is None and bias is None:
        return
    harder = None if bias is None or abs(bias) < 1 else ("CW" if bias > 0 else "CCW")
    turn = None
    if sign:
        # A negative yaw I-term means the autopilot is constantly pushing the nose left, i.e. holding
        # off a disturbance that turns the drone clockwise (to the right) -- and vice versa.
        turn = "clockwise (to the right)" if sign < 0 else "counter-clockwise (to the left)"
    elif harder:
        turn = "clockwise (to the right)" if harder == "CW" else "counter-clockwise (to the left)"

    if share is not None:
        sev = "crit" if share >= 75 else "warn" if share >= 50 else "info" if share >= 35 else "ok"
        value = _r(share)
    else:  # no PIDY logged: judge on the spin-direction split alone
        sev = "warn" if abs(bias) >= 25 else "info" if abs(bias) >= 15 else "ok"
        value = _r(bias)

    parts = []
    split = ""
    if harder and abs(bias) >= 3:
        pts = round(abs(bias))
        split = (f"the {SPIN[harder]}-spinning motors {pts} point{'s' if pts != 1 else ''} of throttle harder than the "
                 f"{SPIN['CCW' if harder == 'CW' else 'CW']} ones")
    if share is not None:
        parts.append(f"The autopilot spent {share:.0f}% of its yaw-correction budget (ATC_RAT_YAW_IMAX) just holding the heading"
                     + (f"; left alone the drone would turn {turn}" if turn and share >= 20 else "") + ".")
        if split:
            parts.append(f"To do that it ran {split}.")
    elif split:
        parts.append(f"Over the flight it ran {split} (the yaw controller itself wasn't logged).")
    else:
        parts.append("Both spin directions shared the load evenly (the yaw controller itself wasn't logged).")
    if sev in ("warn", "crit"):
        parts.append("ArduPilot raises its own \"Yaw Imbalance\" warning above 50%. Usual causes: a motor or arm twisted so its "
                     "thrust isn't vertical, a bent motor shaft, or mismatched or damaged propellers. Check every motor mount "
                     "is square to the arm and the arms aren't twisted.")
    elif sev == "info":
        parts.append("Not a problem yet, but getting closer to ArduPilot's 50% \"Yaw Imbalance\" warning.")
    else:
        parts.append("Plenty of yaw authority left.")
    title = {"ok": "Yaw balance good", "info": "Slight yaw imbalance", "warn": "Yaw imbalance", "crit": "Severe yaw imbalance"}[sev]
    _check(checks, "yaw_balance", sev, title, " ".join(parts), None, value)


def _motor_load(mo, checks, metrics, motors):
    """Per-motor effort, and in hover which side of the frame works harder (centre of gravity)."""
    if mo is None or not mo["frame"] or mo["air"].sum() < 50:
        return
    name, layout = mo["frame"]
    avg = mo["out"][mo["air"]].mean(axis=0)
    mean = avg.mean()
    motors["frame"] = name
    motors["motors"] = [{"n": i + 1, "angle": a, "position": position(a), "spin": s, "out_pct": _r(avg[i]), "dev": _r(avg[i] - mean)}
                        for i, (a, s) in enumerate(layout)]
    spread = float(avg.max() - avg.min())
    motors["spread"] = _r(spread)
    metrics["motor_spread_pts"] = _r(spread)

    hover = mo["air"] & mo["hover"]
    motors["hover_samples"] = int(hover.sum())
    if hover.sum() < 50:
        return
    # Fit output = thrust + right*sin(angle) + front*cos(angle) + yaw*spin to the hover averages, so the
    # side-to-side and front-to-back differences come out free of the yaw split (exact for a quad).
    h = mo["out"][hover].mean(axis=0)
    ang = np.radians([a for a, _s in layout])
    X = np.column_stack([np.ones(len(layout)), np.sin(ang), np.cos(ang), [1 if s == "CW" else -1 for _a, s in layout]])
    coef, *_ = np.linalg.lstsq(X, h, rcond=None)
    side = float(2 * coef[1] * np.abs(np.sin(ang)).mean())
    front = float(2 * coef[2] * np.abs(np.cos(ang)).mean())
    motors["hover_right_minus_left"], motors["hover_front_minus_back"] = _r(side), _r(front)
    metrics["side_bias_pts"], metrics["front_back_pts"] = _r(side), _r(front)

    # Most of the fleet, golden sample included, runs its back motors 5-11 points harder in hover, so
    # only a clearly bigger offset is worth a warning.
    worst = max(abs(side), abs(front))
    sev = "warn" if worst >= 15 else "info" if worst >= 8 else "ok"
    hover_s = float(np.diff(mo["t"], prepend=mo["t"][0])[hover].sum())
    hardest = int(np.argmax(h))
    if sev == "ok":
        text = f"In hover ({hover_s:.0f} s of steady flight) the motors shared the load evenly: the centre of gravity is well centred."
    else:
        lean = "-".join(([("front" if front > 0 else "back")] if abs(front) >= 4 else [])
                        + ([("right" if side > 0 else "left")] if abs(side) >= 4 else []))
        text = (f"In hover ({hover_s:.0f} s of steady flight) the {lean} motors worked {worst:.0f} points of throttle harder than "
                f"the opposite side, so the centre of gravity sits towards the {lean} (or that side's motors are weaker)."
                + (" Re-centre the battery and payload." if sev == "warn" else ""))
    if spread >= 10:
        text += f" Motor {hardest + 1} ({position(layout[hardest][0])}) worked hardest at {h[hardest]:.0f}%."
    title = {"ok": "Centre of gravity centred", "info": "Centre of gravity slightly off", "warn": "Centre of gravity off-centre"}[sev]
    _check(checks, "motor_load", sev, title, text, None, _r(worst))


def _compass(M, mo, checks, metrics, compass_out):
    m = M.get("MAG")
    if m is None or not m.rows or not m.has("MagX"):
        return
    instances = sorted({r[m.idx["I"]] for r in m.rows}) if m.has("I") else [0]
    cur = series(M, "BAT", "Curr", 0)
    worst_sev, rows = "ok", []
    order = ["ok", "info", "warn", "crit"]
    for inst in instances[:3]:
        sx, sy, sz = (series(M, "MAG", c, inst) for c in ("MagX", "MagY", "MagZ"))
        if sx is None:
            continue
        t = np.array(sx.t)
        b = np.sqrt(np.array(sx.v, float) ** 2 + np.array(sy.v, float) ** 2 + np.array(sz.v, float) ** 2)
        keep = np.isfinite(b) & (_airborne_at(mo, t) if mo is not None else np.ones(len(t), bool))
        if keep.sum() < 50:
            continue
        b, t = b[keep], t[keep]
        med_b = float(np.median(b))
        if med_b <= 0:
            continue
        p5, p95 = np.percentile(b, [5, 95])
        spread = float((p95 - p5) / med_b * 100)
        interference = corr = None
        if cur is not None:
            c = _at(t, np.array(cur.t), np.array(cur.v, float))
            ok = np.isfinite(c)
            if ok.sum() >= 50 and np.ptp(c[ok]) >= 2:
                slope, _icept = np.polyfit(c[ok], b[ok], 1)
                interference = float(abs(slope) * np.max(c[ok]) / med_b * 100)
                corr = float(np.corrcoef(c[ok], b[ok])[0, 1])
        sev = "crit" if spread >= 25 or (interference or 0) >= 60 else "warn" if spread >= 15 or (interference or 0) >= 30 else "ok"
        if order.index(sev) > order.index(worst_sev):
            worst_sev = sev
        rows.append({"instance": int(inst), "field": _r(med_b, 0), "spread_pct": _r(spread), "interference_pct": _r(interference),
                     "current_corr": _r(corr, 2)})
    if not rows:
        return
    compass_out.extend(rows)
    metrics["compass_spread_pct"] = max(r["spread_pct"] for r in rows)
    if any(r["interference_pct"] is not None for r in rows):
        metrics["compass_interference_pct"] = max(r["interference_pct"] or 0 for r in rows)

    lines = []
    for r in rows:
        lines.append(f"Compass {r['instance'] + 1}: field strength steady within {r['spread_pct']:.0f}% (healthy under 15%)"
                     + (f", and it moved {r['interference_pct']:.0f}% with battery current (ArduPilot's guidance: under 30%)" if r["interference_pct"] is not None else "")
                     + ".")
    if worst_sev == "ok":
        lines.append("No sign of magnetic interference. The older \"COMPASS INTERFERENCE\" alert looks at the swing of a single "
                     "axis, which changes every time the drone turns, so on its own it isn't evidence of interference.")
    else:
        lines.append("Move the compass/GPS mast away from power wiring and ESCs, then redo the compass calibration"
                     + (" and run CompassMot" if any((r["interference_pct"] or 0) >= 30 for r in rows) else "") + ".")
    title = {"ok": "Compass healthy", "warn": "Compass disturbed", "crit": "Compass badly disturbed"}[worst_sev]
    _check(checks, "compass", worst_sev, title, " ".join(lines), None, metrics["compass_spread_pct"])


def _battery(M, P, mo, checks, metrics, battery):
    res = series(M, "BAT", "Res", 0)
    volt = series(M, "BAT", "VoltR", 0) or series(M, "BAT", "Volt", 0)
    vmax = _num(P, "MOT_BAT_VOLT_MAX", 0)
    cells = round(vmax / 4.35) if vmax else None
    if not cells and volt is not None:
        top = max((v for v in volt.v if _ok(v)), default=0)
        cells = round(top / 4.1) if top else None
    battery["cells"] = cells
    used = series(M, "BAT", "CurrTot", 0)
    cap = _num(P, "BATT_CAPACITY", 0)
    if used is not None and cap:
        last = next((v for v in reversed(used.v) if _ok(v)), None)
        if last is not None:
            battery["mah_used"], battery["capacity"] = round(last), round(cap)
            battery["used_pct"] = _r(last / cap * 100, 0)
    if res is None or mo is None or not cells:
        return
    t = np.array(res.t)
    v = np.array(res.v, float)
    # ArduPilot's estimate needs a minute or two of load changes to settle; use the airborne part
    # after the first 60 s of flight.
    air = _airborne_at(mo, t)
    if air.any():
        air &= t > t[air][0] + 60
    keep = air & np.isfinite(v) & (v > 0)
    if keep.sum() < 30:
        return
    pack = float(np.median(v[keep]) * 1000)
    per_cell = pack / cells
    battery["res_mohm_pack"], battery["res_mohm_cell"] = _r(pack), _r(per_cell, 2)
    metrics["battery_res_mohm_cell"] = _r(per_cell, 2)
    sev = "crit" if per_cell >= 25 else "warn" if per_cell >= 15 else "info"
    text = (f"ArduPilot estimated the pack's internal resistance at {pack:.0f} mΩ, about {per_cell:.1f} mΩ per cell ({cells}S)"
            + (f"; {battery['mah_used']} of {battery['capacity']} mAh used" if "mah_used" in battery else "") + ". "
            + ("That's high: the pack will sag under load and should be retired or tested." if sev != "info"
               else "Resistance rises as a pack ages, so watch this number on the drone's health-trend page."))
    _check(checks, "battery", sev, "Battery internal resistance" if sev == "info" else "Battery resistance high", text, None, _r(per_cell, 2))


def _fc_load(M, mo, checks, metrics):
    m = M.get("PM")
    if m is None or not m.rows or not m.has("Load"):
        return
    ti = m.idx["TimeUS"]
    t = np.array([r[ti] for r in m.rows], float) / 1e6
    rows = [r for r, a in zip(m.rows, _airborne_at(mo, t) if mo is not None else [True] * len(t)) if a] or m.rows
    load = np.array([r[m.idx["Load"]] for r in rows], float) / 10  # logged in tenths of a percent
    nlon = sum(r[m.idx["NLon"]] for r in rows) if m.has("NLon") else 0
    nl = sum(r[m.idx["NL"]] for r in rows) if m.has("NL") else 0
    long_pct = nlon / nl * 100 if nl else 0
    med_load = float(np.median(load))
    metrics["fc_load_pct"] = _r(med_load)
    sev = "crit" if med_load >= 85 else "warn" if med_load >= 60 or long_pct >= 5 else "ok"
    _check(checks, "fc_load", sev, "Flight controller busy" if sev != "ok" else "Flight controller load fine",
           f"Processor load {med_load:.0f}% typical, {float(load.max()):.0f}% at worst; {long_pct:.1f}% of main loops ran late."
           + (" A busy flight controller reacts late: reduce logging (LOG_BITMASK), scripting or extra sensors." if sev != "ok" else ""),
           None, _r(med_load))


def _log_quality(M, mo, T, checks, metrics, quality):
    issues, sev = [], "ok"
    dsf = M.get("DSF")
    if dsf is not None and dsf.rows and dsf.has("Dp"):
        dp = [r[dsf.idx["Dp"]] for r in dsf.rows]
        dropped = int(max(dp) if all(b >= a for a, b in zip(dp, dp[1:])) else sum(dp))
        quality["dropped"] = dropped
        metrics["dropped_msgs"] = dropped
        if dropped:
            sev = "warn" if dropped > 100 else "info"
            issues.append(f"{dropped} log messages were dropped (the SD card couldn't keep up)")
    if mo is not None and len(mo["t"]) > 1:
        dt = np.diff(mo["t"])
        gap_idx = np.where((dt > 1.0) & mo["air"][:-1] & mo["air"][1:])[0]
        if len(gap_idx):
            worst = float(dt[gap_idx].max())
            quality["gaps"] = [{"t": T(mo["t"][i]), "s": _r(dt[i])} for i in gap_idx[:10]]
            sev = "crit" if worst > 5 else "warn"
            issues.append(f"the recording stopped {len(gap_idx)} time{'s' if len(gap_idx) > 1 else ''} in flight, up to {worst:.1f} s")
    missing = [what for k, what in (("GPS", "GPS"), ("BAT", "battery"), ("RCOU", "motor outputs"), ("VIBE", "vibration"),
                                    ("PIDY", "yaw controller (PIDY)"), ("MAG", "compass"))
               if M.get(k) is None or not M[k].rows]
    if missing:
        quality["missing"] = missing
        if sev == "ok":
            sev = "info"
        issues.append("not logged: " + ", ".join(missing))
    arm = M.get("ARM")
    cycles = sum(1 for r in arm.rows if r[arm.idx["ArmState"]] == 1) if arm is not None and arm.has("ArmState") else 0
    quality["arm_cycles"] = cycles
    if cycles > 1:
        if sev == "ok":
            sev = "info"
        issues.append(f"{cycles} separate arm/disarm cycles in one file (the flight investigation covers the longest)")
    quality["confidence"] = {"ok": "high", "info": "high", "warn": "medium", "crit": "low"}[sev]
    _check(checks, "log_quality", sev, "Log complete" if sev == "ok" else "Log quality",
           ("Nothing missing or dropped: the analysis can be trusted. " if sev == "ok" else cap(issues) + ". ")
           + f"Confidence in this analysis: {quality['confidence']}.", None, None)


def cap(issues):
    s = "; ".join(issues)
    return s[:1].upper() + s[1:]


# ----------------------------------------------------------------------------------------------- entry points
def analyse(path):
    """Log-only advanced checks for one .bin log. JSON-safe dict, or None for unsupported logs."""
    if not str(path).lower().endswith(".bin"):
        return None
    M, _types = read_dataflash(path, WANT)
    P = _params(M)
    mo = _motor_outputs(M, P)
    timed = [m for m in M.values() if m.rows and m.has("TimeUS")]
    if not timed:
        return None
    arm_t = _arm_time(M, min(m.rows[0][m.idx["TimeUS"]] for m in timed) / 1e6)
    end_t = max(m.rows[-1][m.idx["TimeUS"]] for m in timed) / 1e6

    def T(t):
        return "T+" + fmt_t(t - arm_t)

    if mo is not None:
        gs, vz = series(M, "GPS", "Spd", 0), series(M, "GPS", "VZ", 0)
        if gs is not None and vz is not None:
            spd = _at(mo["t"], np.array(gs.t), np.array(gs.v, float))
            climb = _at(mo["t"], np.array(vz.t), np.array(vz.v, float))
            mo["hover"] = (spd < HOVER_SPEED) & (np.abs(climb) < HOVER_CLIMB)
        else:
            mo["hover"] = np.zeros(len(mo["t"]), bool)

    checks, metrics, motors, compass, battery, quality = [], {}, {}, [], {}, {}
    for step in (lambda: _thrust_loss(M, mo, T, end_t, checks, metrics),
                 lambda: _yaw_balance(M, P, mo, checks, metrics, motors),
                 lambda: _motor_load(mo, checks, metrics, motors),
                 lambda: _compass(M, mo, checks, metrics, compass),
                 lambda: _battery(M, P, mo, checks, metrics, battery),
                 lambda: _fc_load(M, mo, checks, metrics),
                 lambda: _log_quality(M, mo, T, checks, metrics, quality)):
        step()
    return {
        "version": VERSION, "checks": checks, "metrics": metrics, "motors": motors, "compass": compass,
        "battery": battery, "log_quality": quality, "verdict": None,
    }


def combine(adv, report, investigation):
    """Adds adv["verdict"]: one crash verdict reconciling rca.py with how investigator.py says the flight ended."""
    if adv is None:
        return None
    report = report or {}
    rca = report.get("rca") or {}
    level = rca.get("incident_level")
    alerts = " ".join(report.get("alerts") or [])
    crash_check = "CRASH CHECK" in alerts or "CRASH DETECTED" in alerts
    kind = (investigation or {}).get("kind")
    ended = (investigation or {}).get("title")
    reasons = list(rca.get("crash_confidence_reasons") or [])
    thrust = [c for c in adv["checks"] if c["id"] == "thrust_loss"]

    if crash_check or kind == "crash":
        why = []
        if crash_check:
            why.append("ArduPilot's own crash check fired and disarmed the motors")
        if kind == "crash":
            why.append(f"the flight investigation found the impact ({ended})")
        v = {"kind": "crash", "sev": "crit", "label": "Crash confirmed", "text": cap(why) + "."}
    elif kind == "log_end":
        v = {"kind": "log_end", "sev": "crit", "label": "Log ends in mid-air",
             "text": f"{ended}. The recording stops while flying, so how the flight ended can't be seen in the log; a sudden "
                     "loss of power or a reset of the flight controller is the usual reason."}
    elif kind == "hard_landing":
        v = {"kind": "hard_landing", "sev": "warn", "label": "Hard landing", "text": f"{ended}. No crash check fired."}
    elif kind == "normal":
        flagged = level in ("CONFIRMED_CRASH", "PROBABLE_CRASH", "POSSIBLE_LOSS_OF_CONTROL")
        landing = ended[:1].lower() + ended[1:] if ended else "normal landing"
        t0 = (rca.get("root_cause") or {}).get("t")
        total = (report.get("summary") or {}).get("session_duration")
        event_before_end = total * 60 - t0 if flagged and t0 is not None and total else None
        thrust_before_end = min((c["before_end_s"] for c in thrust if c.get("before_end_s") is not None), default=None)
        parts = []
        if flagged:
            parts.append(f"The root-cause section rates this flight \"{LEVEL_LABELS.get(level, level)}\" because "
                         f"{_describe_rca(reasons[0] if reasons else '')}"
                         + (f", {fmt_t(event_before_end)} before the log ends" if event_before_end is not None else "") + ".")
        late = [x for x in (event_before_end, thrust_before_end) if x is not None and x <= 180]
        if late:
            # Something went wrong near the end of the log: the investigator saw a landing, but a
            # landing read from the log can't rule out a hard arrival or damage.
            parts.append(f"The flight investigation read the end of the flight as a {landing} rather than an impact, and "
                         "ArduPilot's crash check never fired, but "
                         + ("the thrust-loss warning" if thrust_before_end is not None and thrust_before_end <= 180 else "that event")
                         + f" came only {fmt_t(min(late))} before the log ends. Inspect the aircraft before the next flight.")
            v = {"kind": "check_aircraft", "sev": "warn", "label": "Landed, but check the aircraft", "text": " ".join(parts)}
        else:
            parts.append(f"The flight then ended with a {landing}, and ArduPilot's crash check never fired.")
            if flagged:
                parts.append("Short bursts like that usually come from hard manoeuvres, gusts or a motor briefly running at its "
                             "limit, not from hitting something.")
            if thrust:
                parts.append(f"Note the thrust-loss warning{'s' if len(thrust) > 1 else ''} below, even though it landed safely.")
            v = {"kind": "no_crash", "sev": "info" if flagged or thrust else "ok", "label": "No crash detected", "text": " ".join(parts)}
    else:
        v = {"kind": "undetermined", "sev": "info", "label": "Undetermined",
             "text": "The flight investigation couldn't follow this flight, so only the root-cause section's rating ("
                     f"{LEVEL_LABELS.get(level, 'not available')}) is available."}
    v["rca_level"] = level
    v["investigation_kind"] = kind
    adv["verdict"] = v
    return adv


_RCA_CHANNELS = {"ALTITUDE": "height", "ATTITUDE": "attitude", "MOTOR": "motor-output", "RPM": "motor-RPM",
                 "CURRENT": "current", "VOLTAGE": "voltage"}


def _describe_rca(reason):
    """rca.py's 'POSSIBLE CRASH / COLLISION EVENT at t=135.8s — correlated ALTITUDE, MOTOR anomalies', in words."""
    mm = re.search(r"at t=([\d.]+)s\s*\S\s*correlated ([A-Z, ]+) anomalies", reason)
    if mm:
        names = [_RCA_CHANNELS.get(c.strip(), c.strip().lower()) for c in mm.group(2).split(",")]
        joined = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
        return f"the {joined} readings jumped together at {fmt_t(float(mm.group(1)))} log time"
    if "crash-check" in reason or "Crash: Disarming" in reason:
        return "ArduPilot's crash check fired"
    if reason.startswith("Peak attitude tracking error"):
        return "the drone's attitude strayed far from what the autopilot asked for"
    return "several readings changed at once"


def run_advanced(path, report, investigation):
    return combine(analyse(path), report, investigation)


if __name__ == "__main__":  # quick manual check: python advanced.py some.bin
    import json
    import sys
    res = analyse(sys.argv[1])
    print(json.dumps(res, indent=1, ensure_ascii=False) if res else "unsupported")
