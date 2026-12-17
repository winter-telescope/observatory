"""
Small-angle sky geometry helpers for mount offsets and dithers.

These exist because a difference in the RA *coordinate* is not a distance on
the sky: one arcsecond of pointing error in the RA direction shows up as
1/cos(dec) arcseconds of RA coordinate. At dec = +81.4 deg that factor is
6.7, so comparing a raw RA coordinate difference against a fixed arcsecond
tolerance rejects a mount that has settled perfectly well.

Everything here is plain numpy on floats so it is cheap to call from a
command wait loop and easy to unit test.
"""

import numpy as np

ARCSEC_PER_DEG = 3600.0
DEG_PER_HOUR = 15.0


def wrap_delta_deg(delta_deg):
    """Wrap an angle difference in degrees into [-180, 180)."""
    return (delta_deg + 180.0) % 360.0 - 180.0


def ra_coord_delta_arcsec(ra_from_hours, ra_to_hours):
    """
    Signed RA *coordinate* difference (to - from) in arcseconds, taking the
    short way around so that a move across 0h/24h is a small number instead
    of +/- 1,296,000 arcsec. This is the quantity PWI4's mount_offset
    ra add_arcsec expects.
    """
    return (
        wrap_delta_deg((ra_to_hours - ra_from_hours) * DEG_PER_HOUR) * ARCSEC_PER_DEG
    )


def on_sky_residual_arcsec(ra_hours, dec_deg, ra_goal_hours, dec_goal_deg):
    """
    How far (ra_hours, dec_deg) is from the goal position, on the sky.

    Returns (dra_arcsec, ddec_arcsec, sep_arcsec) where
        dra_arcsec:  RA offset from the goal projected on the sky, i.e. the
                     wrapped RA coordinate difference times cos(dec)
        ddec_arcsec: dec offset from the goal
        sep_arcsec:  great-circle separation (haversine, so it stays
                     accurate for small angles and right up to the poles)
    """
    dra_coord_deg = wrap_delta_deg((ra_hours - ra_goal_hours) * DEG_PER_HOUR)
    ddec_deg = dec_deg - dec_goal_deg

    dec_rad = np.radians(dec_deg)
    dec_goal_rad = np.radians(dec_goal_deg)

    dra_arcsec = dra_coord_deg * np.cos(dec_goal_rad) * ARCSEC_PER_DEG
    ddec_arcsec = ddec_deg * ARCSEC_PER_DEG

    hav = (
        np.sin(np.radians(ddec_deg) / 2.0) ** 2
        + np.cos(dec_rad) * np.cos(dec_goal_rad)
        * np.sin(np.radians(dra_coord_deg) / 2.0) ** 2
    )
    sep_arcsec = np.degrees(2.0 * np.arcsin(np.sqrt(min(1.0, hav)))) * ARCSEC_PER_DEG

    return float(dra_arcsec), float(ddec_arcsec), float(sep_arcsec)
