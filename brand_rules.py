FAN_SPEEDS = {"VLow", "Low", "Med", "High", "Top", "Auto"}
SWING_BRANDS = {"SA", "MD", "TO"}
LOCK_BRANDS = {"SA", "DK", "MD", "TO"}


def brand_code(brand):
    if not brand: 
        return "" 
    return str(brand).strip().split()[0].upper() 


def supports_swing(brand):
    return brand_code(brand) in SWING_BRANDS  


def supports_lock(brand):
    return brand_code(brand) in LOCK_BRANDS


def lock_options(brand):
    code = brand_code(brand)
    if code not in LOCK_BRANDS:
        return []
    options = ["full", "o", "m", "t"] 
    if code in {"DK", "SA"}:
        options.append("n")
    return options


def temp_limits(scale):
    return (16, 30) if str(scale).upper() == "C" else (61, 86)
