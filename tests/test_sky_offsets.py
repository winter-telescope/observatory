"""
On-sky geometry used by the mount dither settle check
(wsp/utils/sky_offsets.py, called from wintercmd.mount_dither_arcsec_radec).

The cases at dec = +81.4 are the residuals logged on 2026-12-16, when a ToO
near the pole timed out on every dither: the mount had settled to ~1 arcsec
on the sky, but the settle check compared the raw RA coordinate difference
(7-8 arcsec, inflated by 1/cos(dec)) against the 5 arcsec threshold.

Run with:  python -m pytest tests/test_sky_offsets.py -v
"""

import os
import sys

import numpy as np
import pytest

WSP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, WSP_ROOT)

from wsp.utils.sky_offsets import (  # noqa: E402
    on_sky_residual_arcsec,
    ra_coord_delta_arcsec,
    wrap_delta_deg,
)

THRESHOLD_ARCSEC = 5.0
HOURS_PER_ARCSEC = 1.0 / 3600.0 / 15.0


@pytest.mark.parametrize(
    "ra_coord_resid_arcsec, dec_resid_arcsec, dec_goal_deg",
    [
        (6.937046089369403, 0.4030571131636407, 81.446872),  # 18:30:01 timeout
        (8.1832661347363, 1.4348095040531916, 81.430326),  # 18:32:52 timeout
    ],
)
def test_logged_high_dec_residuals_are_on_target(
    ra_coord_resid_arcsec, dec_resid_arcsec, dec_goal_deg
):
    ra_goal_hours = 20.32
    dra, ddec, sep = on_sky_residual_arcsec(
        ra_goal_hours + ra_coord_resid_arcsec * HOURS_PER_ARCSEC,
        dec_goal_deg + dec_resid_arcsec / 3600.0,
        ra_goal_hours,
        dec_goal_deg,
    )
    # the old check saw the raw coordinate difference and failed
    assert ra_coord_resid_arcsec > THRESHOLD_ARCSEC
    # on the sky the mount is well inside the threshold
    assert abs(dra) < 1.5
    assert ddec == pytest.approx(dec_resid_arcsec, abs=1e-6)
    assert sep < 2.0 < THRESHOLD_ARCSEC


def test_real_miss_at_high_dec_is_still_rejected():
    # 10 arcsec on the sky in the RA direction at dec 81.4 = 67 arcsec of RA
    dec = 81.4
    ra_coord_arcsec = 10.0 / np.cos(np.radians(dec))
    _, _, sep = on_sky_residual_arcsec(
        20.0 + ra_coord_arcsec * HOURS_PER_ARCSEC, dec, 20.0, dec
    )
    assert sep == pytest.approx(10.0, abs=0.01)
    assert sep > THRESHOLD_ARCSEC


def test_dec_only_miss_is_rejected():
    _, ddec, sep = on_sky_residual_arcsec(3.0, 33.0 + 8.0 / 3600.0, 3.0, 33.0)
    assert ddec == pytest.approx(8.0, abs=1e-6)
    assert sep == pytest.approx(8.0, abs=1e-6)


def test_equator_matches_coordinate_difference():
    dra, ddec, sep = on_sky_residual_arcsec(
        5.0 + 3.0 * HOURS_PER_ARCSEC, 4.0 / 3600.0, 5.0, 0.0
    )
    assert dra == pytest.approx(3.0, abs=1e-6)
    assert ddec == pytest.approx(4.0, abs=1e-6)
    assert sep == pytest.approx(5.0, abs=1e-6)


def test_residual_across_ra_wrap():
    # mount at 23h59m59.9s, goal at 0h00m00.1s: 0.2 s of RA = 3 arcsec, not 24 h
    dra, _, sep = on_sky_residual_arcsec(
        24.0 - 0.1 / 3600.0, 0.0, 0.1 / 3600.0, 0.0
    )
    assert dra == pytest.approx(-3.0, abs=1e-6)
    assert sep == pytest.approx(3.0, abs=1e-6)


def test_ra_coord_delta_wraps():
    assert ra_coord_delta_arcsec(1.0, 1.0 + 100 * HOURS_PER_ARCSEC) == pytest.approx(
        100.0, abs=1e-6
    )
    # eastward across 24h -> 0h
    assert ra_coord_delta_arcsec(
        24.0 - 50 * HOURS_PER_ARCSEC, 50 * HOURS_PER_ARCSEC
    ) == pytest.approx(100.0, abs=1e-6)
    # westward across 0h -> 24h
    assert ra_coord_delta_arcsec(
        50 * HOURS_PER_ARCSEC, 24.0 - 50 * HOURS_PER_ARCSEC
    ) == pytest.approx(-100.0, abs=1e-6)


def test_wrap_delta_deg_range():
    assert wrap_delta_deg(359.0) == pytest.approx(-1.0)
    assert wrap_delta_deg(-359.0) == pytest.approx(1.0)
    assert wrap_delta_deg(10.0) == pytest.approx(10.0)


def test_matches_astropy_separation():
    astropy = pytest.importorskip("astropy.coordinates")
    import astropy.units as u

    for ra1, dec1, ra2, dec2 in [
        (20.3167, 81.4242, 20.3208, 81.4469),
        (1.1163, 33.0, 1.1167, 33.0230),
        (23.9999, 89.5, 0.0001, 89.51),
        (12.0, -45.0, 12.001, -45.002),
    ]:
        a = astropy.SkyCoord(ra=ra1 * u.hour, dec=dec1 * u.deg)
        b = astropy.SkyCoord(ra=ra2 * u.hour, dec=dec2 * u.deg)
        _, _, sep = on_sky_residual_arcsec(ra1, dec1, ra2, dec2)
        assert sep == pytest.approx(a.separation(b).arcsecond, rel=1e-6)
