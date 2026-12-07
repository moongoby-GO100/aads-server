"""Resolve an Antigravity reasoning level against available model variants."""

import re

_MODEL_ALIASES = {"antigravity": "gemini-3.8-flash-medium",
                  "antigravity-flash": "gemini-3.8-flash-medium",
                  "antigravity-pro": "gemini-4-argon-high"}
AGY_EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
_AGY_EFFORT_SUFFIX = re.compile(r"-(low|medium|high|xhigh|max)$")


def agy_effort_variants(model: str, available_models) -> dict[str, str]:
    """Use only catalogued variants of the requested AGY family."""
    native = _MODEL_ALIASES.get(model, model)
    base = _AGY_EFFORT_SUFFIX.sub("", native)
    return {level: f"{base}-{level}" for level in AGY_EFFORT_LEVELS
            if f"{base}-{level}" in available_models}


def resolve_agy_effort(model: str, requested: str, available_models) -> tuple[str, str | None]:
    variants = agy_effort_variants(model, available_models)
    if requested not in AGY_EFFORT_LEVELS or not variants:
        return model, None
    effort = min(variants, key=lambda level: (
        abs(AGY_EFFORT_LEVELS.index(level) - AGY_EFFORT_LEVELS.index(requested)),
        AGY_EFFORT_LEVELS.index(level),
    ))
    return variants[effort], effort
