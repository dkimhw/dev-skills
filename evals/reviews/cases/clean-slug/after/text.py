"""Text helpers."""
import re


def slug(title):
    """Lower-case words joined by single hyphens, keeping only ASCII letters and digits."""
    return "-".join(re.findall(r"[A-Za-z0-9]+", title)).lower()
