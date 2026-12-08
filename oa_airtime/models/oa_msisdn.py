"""Phone numbers are stored and sent in one format: the full international number, digits only
(e.g. 254712345678), whichever way they were typed (0712 345 678, 712345678, +254-712-345678)."""

import re

# Kenya: the country every organization sends to today. A local number is 9 digits after the 0.
DIAL_CODE = "254"
LOCAL_LENGTH = 9


def normalize_msisdn(value):
    digits = re.sub(r"[\s\-().]", "", value or "")
    if digits.startswith("+"):
        digits = digits[1:]
    elif digits.startswith("00"):
        digits = digits[2:]
    elif digits.startswith("0") and len(digits) == LOCAL_LENGTH + 1:
        digits = DIAL_CODE + digits[1:]
    elif len(digits) == LOCAL_LENGTH and digits[:1] in ("7", "1"):
        digits = DIAL_CODE + digits
    return digits


def is_valid_msisdn(msisdn):
    """For a normalized number: a Kenyan one is exactly 254 + 9 digits; any other is 9 to 15 digits."""
    if not msisdn or not msisdn.isdigit() or msisdn.startswith("0"):
        # Still starting with 0 after normalizing means a local number of the wrong length.
        return False
    if msisdn.startswith(DIAL_CODE):
        return len(msisdn) == len(DIAL_CODE) + LOCAL_LENGTH
    return 9 <= len(msisdn) <= 15


INVALID_MSISDN_HINT = "Use 07XXXXXXXX, 2547XXXXXXXX or +2547XXXXXXXX."
