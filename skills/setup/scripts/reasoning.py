"""Reasoning defaults for the agent calls described in skills/reasoning.md."""
import re

LEVELS = ("minimal", "low", "medium", "high", "xhigh", "max")
NEON = {level: f"gemini-4-neon-{level}" for level in ("low", "medium", "high")}
RISK = re.compile(
    r"\b(auth|authn|authz|authentication|authori[sz]ation|oauth2?|permissions?|access control|"
    r"tenant isolation|multi[ -]tenant|cross[ -]tenant|rls|row[ -]level security|security|"
    r"migrations?|schema design|database (schema|design)|transactions?|concurren\w*|race conditions?|"
    r"idempoten\w*|deadlocks?|locking|architecture|architectural|cross[ -](module|service|subsystem)|"
    r"multiple (modules|services|subsystems)|complex|high[ -]risk|invariants?|ambiguous|unclear)\b", re.I)


def effort(cli, phase, override=None, *, item=None, attempt=1):
    """Keep automatic choices local to a call, even on a pinned or resumed build."""
    if phase == "review" and cli == "agy":
        return None  # the selected review model already encodes effort
    if phase == "review":
        return "high"
    if override and (cli != "agy" or override == "high"):
        return override
    if cli == "agy" and phase == "notes" and not override:
        return "low"
    if phase == "plan":
        return "high"
    if item:
        text = "\n".join([item["title"], item["body"], *item.get("comments", []), *item.get("labels", [])])
        if attempt >= 3 or RISK.search(text):
            return "high"
    return "medium"
