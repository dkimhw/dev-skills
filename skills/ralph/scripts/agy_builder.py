"""Building with Gemini Neon High through the Antigravity CLI.

The agent never touches the files. Each turn is a new agy process without tools, in an empty folder, that answers with one
step: a command, which ralph runs in the container it also uses for checks, or the final answer. What is known between turns
is only what is put in the next prompt.
"""
import json
from pathlib import Path

import cross_review
from containment import AGY_MODEL, NoAnswer

REVIEWER = "gpt-6.3-astra"  # the only model that dev.neonReviewModel may name for this builder
RULES = Path(__file__).resolve().parent.parent / "prompts/agy.md"
OUTPUT = 30_000  # characters of a command, and of its result, that are shown to the agent
HISTORY = 150_000  # characters of earlier steps
MAX_STEPS = 200
MAX_MISSES = 3  # unusable answers in a row


class OutOfSteps(Exception):
    pass


def refused(args):
    """Why these options cannot be used with agy, or None."""
    if getattr(args, "builder", None) != "agy":
        return None
    if args.model not in (None, AGY_MODEL):
        return f"--builder agy builds with {AGY_MODEL} only, not {args.model}"
    if (effort := getattr(args, "effort", None)) not in (None, "high"):
        return f"--builder agy builds with {AGY_MODEL}, which has high effort, not {effort}"
    if getattr(args, "dangerously_skip_sandbox", False):
        return "--builder agy does not work without its sandbox"
    return None


def clip(text, size=OUTPUT):
    half = size // 2
    return text if len(text) <= size else f"{text[:half]}\n[... cut here ...]\n{text[-half:]}"


def read_step(answer):
    if not isinstance(answer, dict) or set(answer) != {"action", "content"} or answer["action"] not in ("run", "finish") \
            or not isinstance(answer["content"], str):
        raise NoAnswer("it was not a step with `action` and `content`")
    content = answer["content"]
    try:
        content.encode()
    except UnicodeEncodeError:
        raise NoAnswer("`content` is not valid text")
    if not content.strip() or "\0" in content:
        raise NoAnswer("`content` is empty or has a null byte")
    return answer["action"], content


def read_outcome(content, valid):
    try:
        outcome = json.loads(content)
    except ValueError as error:
        raise NoAnswer(f"`content` of `finish` is not JSON: {error}")
    if not valid(outcome):
        raise NoAnswer("the JSON in `content` of `finish` does not match the schema, or is incomplete")
    return outcome


def history(steps):
    """The latest steps that fit, oldest first. The last one is always there."""
    shown, used = [], 0
    for command, result in reversed(steps):
        part = cross_review.fenced("You ran", clip(command)) + cross_review.fenced("The result", result)
        if shown and used + len(part) > HISTORY:
            break
        shown.append(part)
        used += len(part)
    if not shown:
        return "\n\nThis is your first step."
    left = len(steps) - len(shown)
    return "\n\n## Your steps so far" + (f"\n\n{left} earlier step(s) are left out. The files show what they did." if left else "") \
        + "".join(reversed(shown))


def drive(prompt, schema, valid, place, ask, run):
    """Ask for steps until there is a valid final answer. `ask` takes a prompt and returns agy's answer, `run` takes a command
    and returns its result as text. Raises NoAnswer if agy does not work, and OutOfSteps."""
    rules = RULES.read_text().replace("@PLACE@", f"`{place}`").replace("@SCHEMA@", json.dumps(schema))
    steps, misses, problem = [], 0, ""
    for _ in range(MAX_STEPS):
        try:
            action, content = read_step(ask(f"{prompt}\n\n{rules}{history(steps)}{problem}"))
            if action == "finish":
                return read_outcome(content, valid)
        except NoAnswer as error:
            misses += 1
            if misses == MAX_MISSES or cross_review.out_of_usage(error):
                raise
            problem = f"\n\nYour last answer could not be used: {error}"
            continue
        misses, problem = 0, ""
        steps.append((content, clip(run(content))))
    raise OutOfSteps(f"it was stopped after {MAX_STEPS} steps")
