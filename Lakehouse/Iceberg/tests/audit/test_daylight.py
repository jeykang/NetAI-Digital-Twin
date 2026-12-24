"""Darkness estimate used by the Gold scorer's perceptual axis.

Plain Python: runs in CI without Spark, numpy or footage.
"""
import pytest

from nvidia_ingestion import daylight

from .contracts import expect


def test_same_hour_is_night_in_winter_and_day_in_summer():
    # Germany, 05:30 on 15 June: the sun is up. 17:30 on 15 December: it is night.
    june, _ = daylight.clip_darkness(5, 6, "Germany")
    december, _ = daylight.clip_darkness(17, 12, "Germany")
    expect(june < 0.3, f"a sunlit June morning scored {june:.2f}")
    expect(december == 1.0, f"a December night scored {december:.2f}")


@pytest.mark.parametrize("country", sorted(daylight.REFERENCE_POINTS))
def test_noon_is_day_and_small_hours_are_dark_everywhere(country):
    for month in range(1, 13):
        noon = daylight.clip_darkness(12, month, country)[0]
        expect(noon == daylight.DAY_FLOOR, f"{country} month {month}: noon scored {noon:.2f}")
    for month in (11, 12, 2):       # month 1 with hour 0 is the placeholder
        night = daylight.clip_darkness(0, month, country)[0]
        expect(night == 1.0, f"{country} month {month}: midnight scored {night:.2f}")


def test_midsummer_midnight_in_finland_is_twilight_not_night():
    score, info = daylight.clip_darkness(0, 6, "Finland")
    expect(info["source"] == "sun" and -9 < info["sun_elevation"] < 0, f"{info}")
    expect(daylight.DAY_FLOOR < score < 1.0, f"scored {score:.2f}")


@pytest.mark.parametrize("country, month, noon", [
    ("Germany", 1, 12.46), ("Germany", 3, 12.46), ("Germany", 4, 13.31), ("Germany", 7, 13.41),
    ("Germany", 10, 13.07), ("Germany", 11, 12.05),
    ("United States", 2, 12.24), ("United States", 3, 13.15), ("United States", 10, 12.77),
    ("United States", 11, 11.74),
])
def test_clock_hours_are_read_as_summer_time_in_summer(country, month, noon):
    """The hour at which the sun is highest on the 15th. `noon` does not come from this
    code: 12 + distance to the zone's meridian (15 degrees an hour) - equation of time,
    + 1 in summer time. In March, only the United States have changed their clocks by
    the 15th; in November nobody has summer time any more."""
    highest = max((h / 50 for h in range(24 * 50)), key=lambda h: daylight.sun_elevation(country, month, h))
    expect(abs(highest - noon) < 0.05, f"{country}, month {month}: sun highest at {highest:.2f}, not {noon:.2f}")


def test_placeholder_time_is_unknown_not_midnight():
    score, info = daylight.clip_darkness(0, 1, "United States")
    expect(info["source"] == "unknown", f"month 1, hour 0 was read as {info}")
    expect(score == daylight.DAY_FLOOR, f"a clip with no recorded time scored {score:.2f}")
    expect(daylight.condition_label(0, 1, "United States") == "unknown", "labelled as a time of day")
    # the same hour in another month, and another hour in January, are real times
    expect(daylight.clip_darkness(0, 2, "United States")[1]["source"] == "sun", "February midnight")
    expect(daylight.clip_darkness(1, 1, "United States")[1]["source"] == "sun", "January 01:00")


def test_footage_wins_over_the_hour_label():
    bright_at_midnight, info = daylight.clip_darkness(0, 8, "United States", sky=150.0)
    expect(info["source"] == "footage", f"{info}")
    expect(bright_at_midnight == daylight.DAY_FLOOR, f"bright sky scored {bright_at_midnight:.2f}")
    dark_at_noon = daylight.clip_darkness(12, 6, "Germany", sky=20.0)[0]
    expect(dark_at_noon == 1.0, f"dark footage scored {dark_at_noon:.2f}")
    # a placeholder time is resolved by the footage as well
    expect(daylight.clip_darkness(0, 1, "Luxembourg", sky=20.0)[0] == 1.0, "dark January clip")
    expect(daylight.condition_label(0, 1, "Luxembourg", sky=150.0) == "day", "bright January clip")


def test_missing_values_do_not_raise():
    for hour, month, country, sky in (
        (None, None, None, None), (99, 13, "Nowhere", None), ("x", "y", None, "z"),
        (3, None, "Germany", None), (3, 7, None, float("nan")),
    ):
        score, info = daylight.clip_darkness(hour, month, country, sky)
        expect(daylight.DAY_FLOOR <= score <= 1.0, f"{(hour, month, country, sky)} -> {score}")
        expect(info["source"] in ("footage", "sun", "unknown"), f"{info}")
    # an hour without a month is averaged over the year
    score, info = daylight.clip_darkness(3, None, "Germany")
    expect(info["source"] == "sun" and score > 0.9, f"03:00 without a month: {score:.2f} {info}")


def test_condition_labels_follow_the_darkness():
    expect(daylight.condition_label(13, 7, "France") == "day", "July afternoon")
    expect(daylight.condition_label(2, 11, "France") == "night", "November night")
    expect(daylight.condition_label(None, 7, "France") == "unknown", "no hour")
    expect(daylight.condition_label(13, 7, "France", sky=92.0) == "dawn_dusk", "sky between the thresholds")


def test_sky_value_reads_the_top_centre_of_the_frame():
    np = pytest.importorskip("numpy")
    frame = np.zeros((90, 100, 3), dtype=np.uint8)
    frame[:30, 20:80] = (10, 200, 30)        # sky region: max channel 200
    frame[30:] = 255                          # road and bonnet are ignored
    frame[:30, :20] = 255                     # so are the left and right edges
    frame[:30, 80:] = 255
    expect(daylight.sky_value(frame) == 200.0, f"sky value {daylight.sky_value(frame)}")
    expect(daylight.sky_value(None) is None, "no frame")
    expect(daylight.sky_value(np.zeros((4, 4), dtype=np.uint8)) is None, "grey frame")
