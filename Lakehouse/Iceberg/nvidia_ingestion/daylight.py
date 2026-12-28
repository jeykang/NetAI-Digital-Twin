"""How dark a clip is.

The Gold scorer's perceptual axis needs to know whether a clip was filmed in the
dark. `hour_of_day` alone does not say: the same clock hour is night in December and
daylight in June, a group of clips carries a placeholder time, and some hour labels
disagree with the footage. This module provides, in order of preference:

  1. a measurement from the clip's own footage (`sky_value`, written per clip by
     `nvidia_ingestion/sky_brightness_runner.py`);
  2. an estimate from the sun's elevation for the clip's country, month and local
     clock hour;
  3. "unknown" when neither is available.

Everything here is plain Python (numpy only inside `sky_value`), so the Spark
driver, the host-side runners and the evaluation scripts can all import it.

Where the numbers come from (run of `hour_light_check.py` on the on-disk subset,
2026-12-22, 3,901 first frames of the front-wide camera):
  * the sky value of those frames was two-peaked with an Otsu split at 92; values
    below 74 (0.8 x split) were counted as dark and above 110 (1.2 x split) as bright;
  * for nine European countries the sun's elevation, computed as below, agreed with
    the sky in 95-100% of the frames where it predicts clearly (above +3 degrees or
    below -9 degrees) and the hours were local clock time;
  * of 190 sensor-covered clips labelled month 1, hour 0, 168 had a clear reading and
    140 of those showed a bright sky, against 30 of 522 at hour 0 in other months.
    Month 1 with hour 0 is therefore treated as "time not recorded".
Between -9 and +3 degrees, and between the two sky thresholds, the score is a linear
interpolation; that band was not validated. The United States reference point is a
single mid-latitude location and was not part of the nine-country check.
"""

import math
import re
from typing import Dict, Optional, Tuple

# Darkness score of full daylight. Kept at the previous table's midday value so the
# scale against the low-confidence signals (max(darkness, low_conf)) is unchanged.
DAY_FLOOR = 0.2

# Sun elevation (degrees) at or below which the sky is dark / at or above which it
# is bright; linear in between.
SUN_DARK_DEG = -9.0
SUN_BRIGHT_DEG = 3.0

# Sky value (0-255, see `sky_value`) at or below which a frame is dark / at or above
# which it is bright; linear in between.
SKY_DARK = 74.0
SKY_BRIGHT = 110.0

# Dark fraction at or above which a clip is labelled night, and at or below which it
# is labelled day (0.75 is a sun 6 degrees below the horizon, 0.25 the horizon).
NIGHT_FRACTION = 0.75
DAY_FRACTION = 0.25

_EU, _US = "eu", "us"

# Reference point per country: latitude, longitude (east positive), UTC offset of
# standard time, summer-time rule. The dataset gives a country, not a position, so
# these are approximate central or capital locations chosen here.
REFERENCE_POINTS: Dict[str, Tuple[float, float, int, str]] = {
    "United States": (39.0, -90.0, -6, _US),
    "Germany": (51.2, 10.4, 1, _EU),
    "France": (46.6, 2.4, 1, _EU),
    "Italy": (42.8, 12.5, 1, _EU),
    "Sweden": (59.33, 18.07, 1, _EU),
    "Spain": (40.4, -3.7, 1, _EU),
    "Portugal": (39.6, -8.0, 0, _EU),
    "Greece": (38.0, 23.7, 2, _EU),
    "Austria": (47.6, 14.1, 1, _EU),
    "Finland": (60.17, 24.94, 2, _EU),
    "Croatia": (45.8, 16.0, 1, _EU),
    "Netherlands": (52.1, 5.3, 1, _EU),
    "Denmark": (55.7, 12.6, 1, _EU),
    "Slovenia": (46.05, 14.5, 1, _EU),
    "Estonia": (59.4, 24.75, 2, _EU),
    "Slovakia": (48.7, 19.7, 1, _EU),
    "Belgium": (50.85, 4.35, 1, _EU),
    "Czechia": (49.8, 15.5, 1, _EU),
    "Lithuania": (55.2, 23.9, 2, _EU),
    "Poland": (52.0, 19.4, 1, _EU),
    "Romania": (45.9, 25.0, 2, _EU),
    "Luxembourg": (49.8, 6.1, 1, _EU),
    "Latvia": (56.9, 24.6, 2, _EU),
    "Hungary": (47.2, 19.5, 1, _EU),
    "Bulgaria": (42.7, 25.5, 2, _EU),
}
# Used when the country is missing or not listed: 45 N on its zone meridian.
DEFAULT_REFERENCE: Tuple[float, float, int, str] = (45.0, 15.0, 1, _EU)

# Day of the year of the 15th of each month; only the month is known.
_DOY15 = (15, 46, 74, 105, 135, 166, 196, 227, 258, 288, 319, 349)
# Months whose 15th falls in summer time.
_SUMMER_MONTHS = {_EU: range(4, 11), _US: range(3, 11)}


def _valid_month(month) -> Optional[int]:
    try:
        m = int(month)
    except (TypeError, ValueError):
        return None
    return m if 1 <= m <= 12 else None


def _valid_hour(hour) -> Optional[int]:
    try:
        h = int(hour)
    except (TypeError, ValueError):
        return None
    return h if 0 <= h <= 23 else None


def is_placeholder_time(month, hour) -> bool:
    """True for month 1 with hour 0, which the dataset uses when no time was recorded."""
    return _valid_month(month) == 1 and _valid_hour(hour) == 0


def sun_elevation(country: Optional[str], month: int, clock_hour: float) -> float:
    """Sun elevation in degrees at the country's reference point, on the 15th of
    `month`, at local clock time `clock_hour` (hours, may be fractional)."""
    lat, lon, utc_standard, rule = REFERENCE_POINTS.get(country or "", DEFAULT_REFERENCE)
    summer = 1 if month in _SUMMER_MONTHS[rule] else 0
    utc = clock_hour - utc_standard - summer
    g = 2 * math.pi / 365 * (_DOY15[month - 1] - 1 + (utc - 12) / 24)
    eqtime = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
                       - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    decl = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g)
            - 0.006758 * math.cos(2 * g) + 0.000907 * math.sin(2 * g)
            - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    hour_angle = math.radians((utc * 60 + eqtime + 4 * lon) / 4 - 180)
    la = math.radians(lat)
    cos_zenith = (math.sin(la) * math.sin(decl)
                  + math.cos(la) * math.cos(decl) * math.cos(hour_angle))
    return 90 - math.degrees(math.acos(max(-1.0, min(1.0, cos_zenith))))


def _ramp(value: float, dark_at: float, bright_at: float) -> float:
    """1.0 at or below `dark_at`, 0.0 at or above `bright_at`, linear in between."""
    return max(0.0, min(1.0, (bright_at - value) / (bright_at - dark_at)))


def sun_dark_fraction(country: Optional[str], month, hour,
                      placeholder: bool = True) -> Tuple[Optional[float], Optional[float]]:
    """(dark fraction in [0, 1], sun elevation) for a recording hour, or (None, None)
    when the time is missing or the placeholder. `placeholder` is False for a dataset in
    which month 1 with hour 0 is a time like any other.

    The elevation is taken at the middle of the hour. With the month missing, the
    fraction is the mean over the twelve months and the elevation is None.
    """
    h = _valid_hour(hour)
    if h is None or placeholder and is_placeholder_time(month, hour):
        return None, None
    m = _valid_month(month)
    if m is None:
        fractions = [_ramp(sun_elevation(country, k, h + 0.5), SUN_DARK_DEG, SUN_BRIGHT_DEG)
                     for k in range(1, 13)]
        return sum(fractions) / 12.0, None
    elevation = sun_elevation(country, m, h + 0.5)
    return _ramp(elevation, SUN_DARK_DEG, SUN_BRIGHT_DEG), elevation


def sky_dark_fraction(sky) -> Optional[float]:
    """Dark fraction in [0, 1] from a measured sky value, or None without one."""
    if sky is None:
        return None
    try:
        value = float(sky)
    except (TypeError, ValueError):
        return None
    if math.isnan(value):
        return None
    return _ramp(value, SKY_DARK, SKY_BRIGHT)


def clip_darkness(hour, month, country: Optional[str], sky=None, placeholder: bool = True) -> Tuple[float, dict]:
    """Darkness score in [DAY_FLOOR, 1] for one clip and how it was obtained.

    Returns (score, info); info has `source` ("footage", "sun" or "unknown"),
    `dark_fraction`, `sun_elevation` and `sky_value` (None where not applicable).
    A measured sky value wins over the hour label. An unknown time without footage
    scores DAY_FLOOR: it is not counted as dark. For `placeholder` see sun_dark_fraction.
    """
    sun_fraction, elevation = sun_dark_fraction(country, month, hour, placeholder)
    fraction = sky_dark_fraction(sky)
    if fraction is not None:
        source = "footage"
    elif sun_fraction is not None:
        fraction, source = sun_fraction, "sun"
    else:
        fraction, source = None, "unknown"
    score = DAY_FLOOR + (1.0 - DAY_FLOOR) * (fraction or 0.0)
    info = {
        "source": source,
        "dark_fraction": fraction,
        "sun_elevation": elevation,
        "sky_value": float(sky) if source == "footage" else None,
    }
    return score, info


def when(recorded_at: Optional[str]) -> Tuple[Optional[str], Optional[int]]:
    """(date, hour) of the time that a dataset adapter gives for a clip (ClipInfo.recorded_at
    in evaluation/scenario.py), each None if it is not in there."""
    if not recorded_at:
        return None, None
    found = re.fullmatch(r"(\d{4}-(?:0\d|1[0-2])-[0-3]\d)(?:[T ]([01]\d|2[0-3])\b.*)?", recorded_at)
    if not found:
        raise ValueError(f"recorded_at is {recorded_at!r}, which is not a time in ISO 8601")
    return found.group(1), None if found.group(2) is None else int(found.group(2))


def condition_label(hour, month, country: Optional[str], sky=None, placeholder: bool = True) -> str:
    """"night", "dawn_dusk", "day" or "unknown" for one clip, from the same
    darkness estimate the scorer uses. For `placeholder` see sun_dark_fraction."""
    _, info = clip_darkness(hour, month, country, sky, placeholder)
    fraction = info["dark_fraction"]
    if fraction is None:
        return "unknown"
    if fraction >= NIGHT_FRACTION:
        return "night"
    if fraction <= DAY_FRACTION:
        return "day"
    return "dawn_dusk"


def season_of(month) -> Optional[str]:
    """Meteorological season of a month; every country in the dataset is in the
    northern hemisphere."""
    m = _valid_month(month)
    if m is None:
        return None
    return ("winter", "winter", "spring", "spring", "spring", "summer",
            "summer", "summer", "fall", "fall", "fall", "winter")[m - 1]


def sky_value(frame) -> Optional[float]:
    """Median of max(B, G, R) over the top third, central 60% of the width, of one
    decoded frame (an HxWx3 uint8 array). 0-255; None for an unusable frame."""
    import numpy as np

    if frame is None or getattr(frame, "ndim", 0) != 3 or frame.shape[2] < 3:
        return None
    h, w = frame.shape[:2]
    top = frame[: h // 3, w // 5: w - w // 5]
    if top.size == 0:
        return None
    return float(np.median(top[:, :, :3].max(axis=2)))
