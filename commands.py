import re


class ControlError(ValueError):
    """Raised when a requested control action is invalid or unavailable."""


MODE_CHOICES = {
    "cool": "Cool",
    "heat": "Heat",
    "fan": "Fan",
    "dry": "Dry",
    "auto": "Auto",
}

FAN_CHOICES = {
    "very_low": ("v", "VLow"),
    "low": ("l", "Low"),
    "medium": ("m", "Med"),
    "high": ("h", "High"),
    "top": ("t", "Top"),
    "auto": ("a", "Auto"),
}

SWING_STOP = "x"

SWING_CHOICES = {
    "horizontal": "h",
    "vertical": "v",
    "auto": "a",
    "30": "3",
    "45": "4",
    "60": "6",
    "stop": SWING_STOP,
}

# UI lock choice -> (argument sent to device, required capability name).
LOCK_CHOICES = {
    "full_lock": ("+", "full"),
    "full_unlock": ("-", "full"),
    "lock_onoff": ("+o", "o"),
    "unlock_onoff": ("-o", "o"),
    "lock_mode": ("+m", "m"),
    "unlock_mode": ("-m", "m"),
    "lock_temp": ("+t", "t"),
    "unlock_temp": ("-t", "t"),
    "lock_on": ("+n", "n"),
    "unlock_on": ("-n", "n"),
}


class Target:

    def __init__(self, kind, name=""):
        self.kind = kind 
        self.name = name

    @classmethod
    def parse(cls, text):
        text = str(text).strip().upper()
        if re.fullmatch(r"L\d\.\w+", text):
            return cls("unit", text)
        raise ControlError(f"'{text}' is not a unit ID like L1.101")

    def word(self):
        return self.name

    def label(self):
        return self.name  # The target is always one unit ID.


def build(verb, target, argument=""):
    return " ".join(part for part in (verb, target.word(), argument) if part) # "on L1.101"

def power_command(on, target):
    return build("on" if on else "off", target)

def mode_command(choice, target):
    return build(choice, target)

def fan_command(letter, target):
    return build("fspeed", target, letter)

def temp_command(argument, target):
    return build("temp", target, argument)

def swing_command(letter, target):
    return build("swing", target, letter)

def lock_command(text, target):
    return build("lock", target, text)
