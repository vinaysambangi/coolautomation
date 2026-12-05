"""Validate control targets and build CoolMaster command text without doing I/O."""

import re  # Validates line and unit identifiers using regular expressions.


class ControlError(ValueError):
    """Raised when a requested control action is invalid or unavailable."""


# UI mode name -> value displayed by the device in ls+ replies.
MODE_CHOICES = {
    "cool": "Cool",
    "heat": "Heat",
    "fan": "Fan",
    "dry": "Dry",
    "auto": "Auto",
}

# UI fan name -> (CoolMaster command letter, value displayed by ls+).
FAN_CHOICES = {
    "very_low": ("v", "VLow"),
    "low": ("l", "Low"),
    "medium": ("m", "Med"),
    "high": ("h", "High"),
    "top": ("t", "Top"),
    "auto": ("a", "Auto"),
}

SWING_STOP = "x"  # Protocol value used to stop louver movement.

# UI swing choice -> CoolMaster command letter.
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
    """Represent one discovered indoor unit as a validated target."""

    def __init__(self, kind, name=""):
        """Create a target from an already classified kind and name."""
        self.kind = kind  # Valid targets have kind "unit".
        self.name = name  # Unit ID, for example "L1.101".

    @classmethod
    def parse(cls, text):
        """Validate UI text and return its Target object.

        Args:
            text: One unit ID, such as "L1.101".

        Returns:
            Target instance describing the selected unit.

        Raises:
            ControlError: If text does not match a supported target format.
        """
        text = str(text).strip().upper()  # Normalize whitespace and letter case.
        if re.fullmatch(r"L\d\.\w+", text):  # Unit IDs add a dot and unit identifier.
            return cls("unit", text)  # Store the selected unit ID.
        raise ControlError(  # Reject all-unit and line-wide targets.
            f"'{text}' is not a unit ID like L1.101"
        )

    def word(self):
        """Return the target text used inside a CoolMaster command."""
        return self.name  # Commands always address one unit.

    def label(self):
        """Return readable target text for messages and errors."""
        return self.name  # The target is always one unit ID.


def build(verb, target, argument=""):
    """Join a command verb, target, and optional argument.

    Returns:
        Command string with empty parts omitted.
    """
    return " ".join(  # The device expects command components separated by spaces.
        part for part in (verb, target.word(), argument) if part
    )


def power_command(on, target):
    """Build the on/off command for a target."""
    return build("on" if on else "off", target)  # Address the selected unit only.


def mode_command(choice, target):
    """Build a heating/cooling mode command."""
    return build(choice, target)  # Mode name itself is the command verb.


def fan_command(letter, target):
    """Build a fan-speed command using its protocol letter."""
    return build("fspeed", target, letter)  # Include fan-speed command and letter.


def temp_command(argument, target):
    """Build a temperature command with a step or absolute value."""
    return build("temp", target, argument)  # Argument may be +1, -1, or a temperature.


def swing_command(letter, target):
    """Build a swing command using its protocol letter."""
    return build("swing", target, letter)  # Append requested louver mode/position.


def lock_command(text, target):
    """Build a lock command using raw protocol option text."""
    return build("lock", target, text)  # Append lock or unlock flags.
