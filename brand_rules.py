"""Shared capability rules used when discovering and controlling HVAC units."""

FAN_SPEEDS = {"VLow", "Low", "Med", "High", "Top", "Auto"}  # Fan values recognized from ls+.
SWING_BRANDS = {"SA", "MD", "TO"}  # Line brands known to support swing queries.
LOCK_BRANDS = {"SA", "DK", "MD", "TO"}  # Line brands known to support lock queries.


def brand_code(brand):
    """Extract the first brand code from a line description.

    Args:
        brand: Text such as "SA U00/G02" or an empty string.

    Returns:
        Uppercase first word, or an empty string when no brand was supplied.
    """
    if not brand:  # Missing line info means the brand is unknown.
        return ""  # Empty code will not match a supported brand.
    return str(brand).strip().split()[0].upper()  # Trim, take first word, normalize case.


def supports_swing(brand):
    """Return whether the given brand is expected to support swing control."""
    return brand_code(brand) in SWING_BRANDS  # Test normalized code against known brands.


def supports_lock(brand):
    """Return whether the given brand is expected to support lock control."""
    return brand_code(brand) in LOCK_BRANDS  # Test normalized code against known brands.


def lock_options(brand):
    """List lock flags supported for a brand.

    Args:
        brand: Line brand description.

    Returns:
        Empty list for unsupported brands, otherwise supported lock option codes.
    """
    code = brand_code(brand)  # Normalize description before testing support.
    if code not in LOCK_BRANDS:  # Unsupported brands have no lock controls.
        return []  # Empty list is safe for callers checking available options.
    options = ["full", "o", "m", "t"]  # Common full, on/off, mode, and temperature options.
    if code in {"DK", "SA"}:  # These brands additionally support the "n" option.
        options.append("n")  # Add that option to the returned capability list.
    return options  # Give caller a fresh list of supported lock choices.


def temp_limits(scale):
    """Return the allowed whole-number set-temperature range.

    Args:
        scale: "C" for Celsius or "F" for Fahrenheit.

    Returns:
        A pair `(minimum, maximum)`.
    """
    return (16, 30) if str(scale).upper() == "C" else (61, 86)  # Select limits by unit.
