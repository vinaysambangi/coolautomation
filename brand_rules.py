"""Brand-specific CoolMaster capabilities and limits."""


FAN_SPEEDS = {"VLow", "Low", "Med", "High", "Top", "Auto"}

# Add brand codes here if a controller advertises support that differs.
SWING_BRANDS = {"SA", "MD", "TO"}
LOCK_BRANDS = {"SA", "DK", "MD", "TO"}


def brand_code(brand):
    """Return the first line-brand code, for example 'SA' from 'SA U00/G02'."""
    if not brand:
        return ""
    return str(brand).strip().split()[0].upper()


def supports_swing(brand):
    return brand_code(brand) in SWING_BRANDS


def supports_lock(brand):
    return brand_code(brand) in LOCK_BRANDS


def lock_options(brand):
    """Lock options supported by the line brand."""
    code = brand_code(brand)
    if code not in LOCK_BRANDS:
        return []

    options = ["full", "o", "m", "t"]
    if code in {"DK", "SA"}:
        options.append("n")
    return options


def temp_limits(scale):
    """Return the inclusive set-temperature limits for Celsius or Fahrenheit."""
    return (16, 30) if str(scale).upper() == "C" else (61, 86)
