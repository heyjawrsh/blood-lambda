"""Paths and comparison for typed events. test_events.py tests this file.

A path is a tuple of object keys (strings) and array indexes (integers), such
as ("Records", 0, "body"). A pattern is a tuple of keys, ELEMENT and ANY.
"""

import copy

from common import difference, is_number


class Wild:
    def __init__(self, text):
        self.text = text

    def __repr__(self):
        return self.text


ELEMENT = Wild("[]")  # every element of an array
ANY = Wild("*")  # every key of an object


def parse_pattern(text):
    """Parses the contract's path syntax for unmodeled.json.

    Keys are separated by dots and start at the event root. `[]` after a key
    means every element of that array. `*` as a key means every key of that
    object. Example: Records[].messageAttributes.*.binaryListValues
    """
    if not isinstance(text, str) or not text:
        raise ValueError("a path must be a non-empty string, saw %r" % (text,))
    steps = []
    for segment in text.split("."):
        key = segment
        elements = 0
        while key.endswith("[]"):
            key = key[:-2]
            elements += 1
        if not key:
            raise ValueError("%r has an empty key" % text)
        if "[" in key or "]" in key or ("*" in key and key != "*"):
            raise ValueError("%r uses [ ] or * in a way the contract does not define" % text)
        steps.append(ANY if key == "*" else key)
        steps.extend([ELEMENT] * elements)
    return tuple(steps)


def matches(pattern, path):
    """True if the pattern names exactly this path."""
    if len(pattern) != len(path):
        return False
    for wanted, step in zip(pattern, path):
        if wanted is ELEMENT:
            if not isinstance(step, int):
                return False
        elif not isinstance(step, str) or (wanted is not ANY and wanted != step):
            return False
    return True


def covered(patterns, path):
    """True if a pattern names this path or something that contains it."""
    return any(
        matches(pattern, path[:length]) for pattern in patterns for length in range(1, len(path) + 1)
    )


def show(path):
    text = ""
    for step in path:
        text += "[%d]" % step if isinstance(step, int) else ("." if text else "") + step
    return text or "the whole value"


# Reading and changing values by path. Changes return a copy.


def every_path(value, path=()):
    """Yields (path, value) for everything below the root, parents first."""
    if isinstance(value, dict):
        items = list(value.items())
    elif isinstance(value, list):
        items = list(enumerate(value))
    else:
        return
    for step, item in items:
        yield path + (step,), item
        yield from every_path(item, path + (step,))


def get(value, path):
    """The value at a path, or None if there is nothing."""
    for step in path:
        if isinstance(value, dict) and isinstance(step, str):
            value = value.get(step)
        elif isinstance(value, list) and isinstance(step, int) and step < len(value):
            value = value[step]
        else:
            return None
    return value


def put(value, path, new):
    value = copy.deepcopy(value)
    get(value, path[:-1])[path[-1]] = new
    return value


def remove(value, path):
    value = copy.deepcopy(value)
    del get(value, path[:-1])[path[-1]]
    return value


# Comparison

CHANGED = "changed"  # present in both, not equal
INVENTED = "invented"  # present in the answer only
LOST = "lost"  # present in the input only


def compare(sent, seen, raw=(), path=()):
    """Compares a typed echo with its input. Yields (what, path, text).

    Null and absent mean the same, except inside a value that a pattern in
    `raw` names. Such a value must come back unchanged, nulls included.
    """
    if seen is None or sent is None:
        if sent is None and seen is not None:
            yield INVENTED, path, "%s was null or absent, saw %s" % (show(path), brief(seen))
        elif seen is None and sent is not None:
            yield LOST, path, "%s was %s, saw null" % (show(path), brief(sent))
        return
    if isinstance(sent, dict) and isinstance(seen, dict):
        for key, value in seen.items():
            here = path + (key,)
            if key not in sent and (value is not None or covered(raw, path)):
                yield INVENTED, here, "%s was not in the input, saw %s" % (show(here), brief(value))
        for key, value in sent.items():
            here = path + (key,)
            if key in seen:
                yield from compare(value, seen[key], raw, here)
            elif value is not None or covered(raw, path):
                yield LOST, here, "%s was %s, it is missing" % (show(here), brief(value))
        return
    if isinstance(sent, list) and isinstance(seen, list):
        for index in range(max(len(sent), len(seen))):
            here = path + (index,)
            if index >= len(seen):
                yield LOST, here, "%s was %s, it is missing" % (show(here), brief(sent[index]))
            elif index >= len(sent):
                yield INVENTED, here, "%s was not in the input, saw %s" % (show(here), brief(seen[index]))
            else:
                yield from compare(sent[index], seen[index], raw, here)
        return
    if is_number(sent) and is_number(seen):
        equal = difference(sent, seen) is None
    else:
        equal = type(sent) is type(seen) and sent == seen
    if not equal:
        yield CHANGED, path, "%s was %s, saw %s" % (show(path), brief(sent), brief(seen))


def brief(value):
    text = str(value) if is_number(value) else repr(value)
    return text if len(text) <= 120 else "%s ... (%d characters)" % (text[:120], len(text))
