"""Building with Gemini Neon through the Antigravity CLI.

The agent never touches the files. Each turn is a new agy process without tools, in an empty folder, that answers with one
step: a command, which ralph runs in the container it also uses for checks, or the final answer. What is known between turns
is only what is put in the next prompt.
"""
import json
import re
from pathlib import Path

import cross_review
import reasoning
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
    effort = getattr(args, "effort", None)
    if args.model not in (None, AGY_MODEL, reasoning.NEON["medium"]) or effort not in (None, "medium", "high"):
        return f"--builder agy accepts {AGY_MODEL} or {reasoning.NEON['medium']} and medium or high effort"
    if args.model and effort and args.model != reasoning.NEON[effort]:
        return f"{args.model} conflicts with --effort {effort}"
    if getattr(args, "dangerously_skip_sandbox", False):
        return "--builder agy does not work without its sandbox"
    return None


def clip(text, size=OUTPUT):
    half = size // 2
    return text if len(text) <= size else f"{text[:half]}\n[... cut here ...]\n{text[-half:]}"


def reviewer_options(author):
    """What holds cross_review.py to the reviewer this builder needs, because the Git config may have changed since the start."""
    return ["--require-reviewer", REVIEWER] if author == "agy" else []


def unusable_text(value):
    """Whether any string in this, keys included, has a null byte or is not valid Unicode."""
    left = [value]
    while left:
        part = left.pop()
        if isinstance(part, dict):
            left += [*part, *part.values()]
        elif isinstance(part, list):
            left += part
        elif isinstance(part, str) and re.search(r"[\x00\ud800-\udfff]", part):
            return True
    return False


def read_step(answer):
    if not isinstance(answer, dict) or set(answer) != {"action", "content"} or answer["action"] not in ("run", "finish") \
            or not isinstance(answer["content"], str):
        raise NoAnswer("it was not a step with `action` and `content`")
    content = answer["content"]
    if unusable_text(content):
        raise NoAnswer("`content` has a null byte or is not valid Unicode")
    if not content.strip():
        raise NoAnswer("`content` is empty")
    return answer["action"], content


def read_outcome(content, valid):
    try:
        outcome = json.loads(content)
    except (ValueError, RecursionError) as error:
        raise NoAnswer(f"`content` of `finish` is not JSON: {error}")
    if unusable_text(outcome):  # escapes in the JSON only become these characters once it is decoded
        raise NoAnswer("the JSON in `content` of `finish` has text with a null byte or invalid Unicode")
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


def drive(prompt, schema, valid, place, ask, run, *, acceptance=False):
    """Ask for steps until there is a valid final answer. `ask` takes a prompt and returns agy's answer, `run` takes a command
    and returns its result as text. With `acceptance`, a scenario can only pass or fail after a command was run.
    Raises NoAnswer if agy does not work, and OutOfSteps."""
    rules = RULES.read_text().replace("@PLACE@", f"`{place}`").replace("@SCHEMA@", json.dumps(schema))
    steps, misses, problem = [], 0, ""
    for _ in range(MAX_STEPS):
        try:
            action, content = read_step(ask(f"{prompt}\n\n{rules}{history(steps)}{problem}"))
            if action == "finish":
                outcome = read_outcome(content, valid)
                if acceptance and not steps and any(r["result"] != "not_run" for r in outcome["results"]):
                    raise NoAnswer("no command was run, so no scenario can be `passed` or `failed`. Run them first, or mark them `not_run`")
                return outcome
        except NoAnswer as error:
            misses += 1
            if misses == MAX_MISSES or cross_review.out_of_usage(error):
                raise
            problem = f"\n\nYour last answer could not be used: {error}"
            continue
        misses, problem = 0, ""
        steps.append((content, clip(run(content))))
    raise OutOfSteps(f"it was stopped after {MAX_STEPS} steps")
