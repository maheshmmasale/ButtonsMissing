"""Vehicle math from /docs/physics: rocket equation, nozzle backpressure,
physical dry-mass floor, and StageSpec limits from /docs/actions.

Units follow the sim's vehicle conventions: tonnes (t), kN, m/s, Pa, s.
"""
import math

from .check import finite, positive
from .constants import G0, PROPELLANTS

P0_PA = 101325.0
THROTTLE_FLOOR = 0.32


# ---------------------------------------------------------------- rocket eq.

def delta_v_ms(isp_s, m0_t, mf_t):
    """Tsiolkovsky: dv = Isp * g0 * ln(m0 / mf), m/s."""
    isp_s = positive(isp_s, "isp_s")
    m0_t = positive(m0_t, "m0_t")
    mf_t = positive(mf_t, "mf_t")
    if mf_t > m0_t:
        raise ValueError("final mass %r exceeds initial mass %r" % (mf_t, m0_t))
    return isp_s * G0 * math.log(m0_t / mf_t)


def propellant_for_dv(dv_ms, isp_s, m0_t):
    """Propellant (t) to give a vehicle of wet mass m0_t a delta-v of dv_ms:
    m_prop = m0 * (1 - exp(-dv / (Isp * g0)))."""
    dv_ms = finite(dv_ms, "dv_ms")
    if dv_ms < 0:
        raise ValueError("dv_ms must be >= 0, got %r" % dv_ms)
    return positive(m0_t, "m0_t") * (
        1.0 - math.exp(-dv_ms / (positive(isp_s, "isp_s") * G0)))


def propellant_for_dv_dry(dv_ms, isp_s, mf_t):
    """Propellant (t) for dv_ms when the mass *after* the burn is mf_t."""
    dv_ms = finite(dv_ms, "dv_ms")
    if dv_ms < 0:
        raise ValueError("dv_ms must be >= 0, got %r" % dv_ms)
    return positive(mf_t, "mf_t") * (
        math.exp(dv_ms / (positive(isp_s, "isp_s") * G0)) - 1.0)


def propellant_split(propellant, tonnes):
    """Split a propellant load into refuel_assembly / transfer_propellant
    fields, e.g. methalox 100 t -> {"lox_tonnes": 78.0, "lch4_tonnes": 22.0}."""
    if propellant not in PROPELLANTS:
        raise ValueError("unknown propellant %r (one of %s)"
                         % (propellant, ", ".join(sorted(PROPELLANTS))))
    tonnes = finite(tonnes, "tonnes")
    if tonnes < 0:
        raise ValueError("tonnes must be >= 0, got %r" % tonnes)
    p = PROPELLANTS[propellant]
    out = {}
    if p["lox_frac"] > 0:
        out["lox_tonnes"] = tonnes * p["lox_frac"]
    out[p["fuel"] + "_tonnes"] = tonnes * (1.0 - p["lox_frac"])
    return out


# ---------------------------------------------------------------- nozzle

def isp_vac_s(propellant_or_isp_base, eps):
    """Isp_vac = Isp_base * (0.91 + 0.13 * eps_norm),
    eps_norm = clamp(ln(eps / 8) / ln(15), 0, 1)."""
    if isinstance(propellant_or_isp_base, str):
        if propellant_or_isp_base not in PROPELLANTS:
            raise ValueError("unknown propellant %r" % propellant_or_isp_base)
        base = PROPELLANTS[propellant_or_isp_base]["isp_base_s"]
    else:
        base = positive(propellant_or_isp_base, "isp_base_s")
    eps = positive(eps, "eps")
    eps_norm = min(1.0, max(0.0, math.log(eps / 8.0) / math.log(15.0)))
    return base * (0.91 + 0.13 * eps_norm)


def backpressure_eta(p_amb_pa, eps):
    """eta_p = max(0.20, 1 - clamp((p_amb/101325)*(0.045+0.0072*eps), 0, 0.72))."""
    loss = (p_amb_pa / P0_PA) * (0.045 + 0.0072 * eps)
    loss = min(0.72, max(0.0, loss))
    return max(0.20, 1.0 - loss)


def engine_mass_t(propellant, total_thrust_kn, n_engines):
    """m_engines per /docs/physics (tonnes)."""
    if propellant == "lh2_ntp":
        return 3.2 + total_thrust_kn / 95.0
    if propellant == "xenon_hall":
        return 0.8 + 0.45 * total_thrust_kn
    if propellant not in PROPELLANTS:
        raise ValueError("unknown propellant %r" % propellant)
    return max(total_thrust_kn / 1150.0, 0.08 * n_engines)


def dry_mass_floor_t(propellant, propellant_mass_t, engine_count,
                     thrust_per_engine_kn, nozzle_expansion_ratio,
                     reusable=False, vacuum_built=False):
    """Physical stage dry-mass floor (t), which the sim uses when a StageSpec
    has dry_mass_t = 0:
        max(0.6, m_prop * tank_mass_frac * (0.82 if vacuum_built else 1)
                 + m_engines + 0.004 * (eps - 8) + m_reusable + 0.45)
    m_reusable = min(4.5, 0.6 + 0.012 * m_prop) if reusable else 0."""
    if propellant not in PROPELLANTS:
        raise ValueError("unknown propellant %r" % propellant)
    p = PROPELLANTS[propellant]
    m_prop = finite(propellant_mass_t, "propellant_mass_t")
    f_total = engine_count * thrust_per_engine_kn
    m_eng = engine_mass_t(propellant, f_total, engine_count)
    m_reu = min(4.5, 0.6 + 0.012 * m_prop) if reusable else 0.0
    tank = m_prop * p["tank_mass_frac"] * (0.82 if vacuum_built else 1.0)
    return max(0.6, tank + m_eng + 0.004 * (nozzle_expansion_ratio - 8.0)
               + m_reu + 0.45)


# ---------------------------------------------------------------- StageSpec

STAGE_DEFAULTS = {"nozzle_expansion_ratio": 22.0, "reusable": False,
                  "dry_mass_t": 0.0}


def validate_stage(spec, stage_index):
    """Check a StageSpec dict against /docs/actions limits. Returns a copy
    with defaults filled in and `dry_mass_t` resolved (0 -> physical floor)
    plus derived `isp_vac_s`. stage_index is 0 for Stage 1."""
    s = dict(STAGE_DEFAULTS)
    s.update(spec)
    prop = s.get("propellant")
    if prop not in PROPELLANTS:
        raise ValueError("stage %d: propellant must be one of %s, got %r"
                         % (stage_index + 1, sorted(PROPELLANTS), prop))
    m = finite(s.get("propellant_mass_t"), "propellant_mass_t")
    n = s.get("engine_count")
    f = finite(s.get("thrust_per_engine_kn"), "thrust_per_engine_kn")
    eps = finite(s["nozzle_expansion_ratio"], "nozzle_expansion_ratio")
    where = "stage %d" % (stage_index + 1)
    if prop == "xenon_hall":
        if not 0.05 < m <= 240.0:
            raise ValueError("%s: xenon propellant_mass_t must be in "
                             "(0.05, 240], got %r" % (where, m))
        if not (isinstance(n, int) and 1 <= n <= 12):
            raise ValueError("%s: xenon_hall engine_count 1..12, got %r"
                             % (where, n))
        if not 0.0 < f <= 0.05:
            raise ValueError("%s: xenon_hall thrust_per_engine_kn must be in "
                             "(0, 0.05], got %r" % (where, f))
    else:
        hi = 650.0 if stage_index == 0 else 320.0
        if not 0.1 < m <= hi:
            raise ValueError("%s: propellant_mass_t must be in (0.1, %g], "
                             "got %r" % (where, hi, m))
        if not (isinstance(n, int) and 1 <= n <= 33):
            raise ValueError("%s: engine_count must be an int 1..33, got %r"
                             % (where, n))
        if not 0.05 < f <= 5000.0:
            raise ValueError("%s: thrust_per_engine_kn must be in (0.05, "
                             "5000], got %r" % (where, f))
        cap = 26000.0 if stage_index == 0 else 12000.0
        if n * f > cap:
            raise ValueError("%s: total thrust %.0f kN exceeds %g kN"
                             % (where, n * f, cap))
    if not 8.0 <= eps <= 120.0:
        raise ValueError("%s: nozzle_expansion_ratio must be 8..120, got %r"
                         % (where, eps))
    if not s.get("dry_mass_t"):
        s["dry_mass_t"] = dry_mass_floor_t(prop, m, n, f, eps,
                                           bool(s["reusable"]),
                                           bool(s.get("vacuum_built", False)))
    s["isp_vac_s"] = isp_vac_s(prop, eps)
    s["vacuum_only"] = PROPELLANTS[prop]["vacuum_only"]
    return s


def stage_delta_v_ms(stages, payload_t=0.0, fairing_t=0.0):
    """Ideal vacuum delta-v per stage (m/s) for a validated stack, Stage 1
    first. The fairing is assumed to stay on through Stage 1 only."""
    stages = [validate_stage(s, k) for k, s in enumerate(stages)]
    out = []
    for k, s in enumerate(stages):
        above = sum(x["dry_mass_t"] + x["propellant_mass_t"]
                    for x in stages[k + 1:])
        m0 = s["dry_mass_t"] + s["propellant_mass_t"] + above + payload_t \
            + (fairing_t if k == 0 else 0.0)
        mf = m0 - s["propellant_mass_t"]
        out.append(delta_v_ms(s["isp_vac_s"], m0, mf))
    return out
