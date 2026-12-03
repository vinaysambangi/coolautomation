"""Turns a control choice into the exact CoolMaster command text. No I/O in this file."""
import re


class ControlError(ValueError):
    """Bad control request (unknown target or choice, unit does not support it, not connected)."""


# ------------------------------------------------------------------ choices
# mode choice -> value that `ls+` prints for it
MODE_CHOICES = {"cool": "Cool", "heat": "Heat", "fan": "Fan", "dry": "Dry", "auto": "Auto"}

# fan choice -> (command letter, value that `ls+` prints)
FAN_CHOICES = {
    "very_low": ("v", "VLow"), "low": ("l", "Low"), "medium": ("m", "Med"),
    "high": ("h", "High"), "top": ("t", "Top"), "auto": ("a", "Auto"),
}

# The PRM is inconsistent about the stop letter: the synopsis says "x", the text says "-".
# `query <UID> s` also reports "x". If your device wants "-", change it here.
SWING_STOP = "x"

# swing choice -> command letter (7 choices)
SWING_CHOICES = {
    "horizontal": "h", "vertical": "v", "auto": "a",
    "30": "3", "45": "4", "60": "6", "stop": SWING_STOP,
}

# lock choice -> (command text, lock option the brand must support). 10 choices.
LOCK_CHOICES = {
    "full_lock": ("+", "full"), "full_unlock": ("-", "full"),
    "lock_onoff": ("+o", "o"), "unlock_onoff": ("-o", "o"),
    "lock_mode": ("+m", "m"), "unlock_mode": ("-m", "m"),
    "lock_temp": ("+t", "t"), "unlock_temp": ("-t", "t"),
    "lock_on": ("+n", "n"), "unlock_on": ("-n", "n"),
}


# ------------------------------------------------------------------- target
class Target:
    """What a control applies to: 'all', a line ('L1') or one unit ('L1.101')."""

    def __init__(self, kind, name=""):
        self.kind = kind          # "all" | "line" | "unit"
        self.name = name

    @classmethod
    def parse(cls, text):
        text = str(text).strip().upper()
        if text == "ALL":
            return cls("all")
        if re.fullmatch(r"L\d", text):
            return cls("line", text)
        if re.fullmatch(r"L\d\.\w+", text):
            return cls("unit", text)
        raise ControlError(f"'{text}' is not 'all', a line like L1, or a unit like L1.101")

    def word(self):
        """How the target is written in a command ('' for all units)."""
        if self.kind == "unit":
            return self.name
        if self.kind == "line":
            return self.name + "*"          # L1* = every unit on line L1
        return ""

    def label(self):
        return "all units" if self.kind == "all" else self.name


# ------------------------------------------------------------ command text
def build(verb, target, argument=""):
    return " ".join(part for part in (verb, target.word(), argument) if part)


def power_command(on, target):
    if target.kind == "all":
        return "allon" if on else "alloff"
    return build("on" if on else "off", target)


def mode_command(choice, target):
    return build(choice, target)                     # cool / heat / fan / dry / auto


def fan_command(letter, target):
    return build("fspeed", target, letter)


def temp_command(argument, target):
    return build("temp", target, argument)           # "+1", "-1" or "23"


def swing_command(letter, target):
    return build("swing", target, letter)


def lock_command(text, target):
    return build("lock", target, text)