"""astrokit: launch azimuth, catalog ephemeris, patched-conic tof_hours
planning, vehicle math and a local twin of the 0.5 s polar RK4 flight engine
for the Space Race hackathon. Pure Python, standard library only.
(The 2D flight twin is astrokit.flight2d; import it explicitly.)"""
from .constants import *  # noqa: F401,F403
from .azimuth import (inertial_azimuth_deg, launch_azimuth_deg,  # noqa: F401
                      rotating_azimuth_deg, corridor_azimuth,
                      inclination_from_azimuth, v_rot_ms, plane_change_dv_ms,
                      azimuth_options, best_site)
from .kepler import kepler, elements, circular_state  # noqa: F401
from .lambert import lambert, sweep_tof, frange  # noqa: F401
from .rk4 import (rk4_step, propagate, make_coast_deriv,  # noqa: F401
                  make_powered_deriv, gravity_accel, site_state, local_frame,
                  heading_vector, exp_density)
from .ephemeris import (solve_kepler_E, elements_state, node_state,  # noqa: F401
                        relative_state, node_chain, tick_to_hours,
                        hours_to_tick)
from .transfer import (oberth_dv, transfer_cost, porkchop,  # noqa: F401
                       check_tof_hours)
from .rocket import (delta_v_ms, propellant_for_dv,  # noqa: F401
                     propellant_for_dv_dry, propellant_split, isp_vac_s,
                     backpressure_eta, dry_mass_floor_t, validate_stage,
                     stage_delta_v_ms)
