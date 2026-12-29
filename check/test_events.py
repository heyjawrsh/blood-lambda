"""Unit tests for events_compare.py. Run by `run.sh --prove`, or by hand:

    python3 -B -m unittest test_events
"""

import json
import os
import unittest

from common import CheckFailed
from events_checks import same_spelling
from events_compare import (
    ANY, CHANGED, ELEMENT, INVENTED, LOST, compare, covered, every_path, matches, parse_pattern, put, remove, show,
)

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")


def found(sent, seen, raw=()):
    return [(what, show(path)) for what, path, _ in compare(sent, seen, raw)]


class Patterns(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(parse_pattern("a"), ("a",))
        self.assertEqual(parse_pattern("detail-type"), ("detail-type",))
        self.assertEqual(parse_pattern("a.b.c"), ("a", "b", "c"))
        self.assertEqual(parse_pattern("a[]"), ("a", ELEMENT))
        self.assertEqual(parse_pattern("a[][]"), ("a", ELEMENT, ELEMENT))
        self.assertEqual(parse_pattern("*"), (ANY,))
        self.assertEqual(parse_pattern("*[]"), (ANY, ELEMENT))
        self.assertEqual(
            parse_pattern("Records[].messageAttributes.*.binaryListValues"),
            ("Records", ELEMENT, "messageAttributes", ANY, "binaryListValues"),
        )

    def test_parse_rejects(self):
        for text in ("", ".", "a.", ".a", "a..b", "[]", "[].a", "a.[]", "a[0]", "a[", "a[]b", "a*", "a.*b", "a[*]", None, 5, ["a"]):
            with self.assertRaises(ValueError, msg=repr(text)):
                parse_pattern(text)

    def test_matches(self):
        pattern = parse_pattern("Records[].messageAttributes.*.binaryListValues")
        self.assertTrue(matches(pattern, ("Records", 0, "messageAttributes", "x", "binaryListValues")))
        self.assertTrue(matches(pattern, ("Records", 9, "messageAttributes", "", "binaryListValues")))
        for path in (
            ("Records", 0, "messageAttributes", "x"),
            ("Records", 0, "messageAttributes", "x", "binaryListValues", 0),
            ("Records", 0, "messageAttributes", "x", "stringListValues"),
            ("Records", 0, "attributes", "x", "binaryListValues"),
            ("Records", "0", "messageAttributes", "x", "binaryListValues"),
            ("Records", 0, "messageAttributes", 0, "binaryListValues"),
            ("records", 0, "messageAttributes", "x", "binaryListValues"),
        ):
            self.assertFalse(matches(pattern, path), path)

    def test_star_is_one_level_and_not_an_index(self):
        self.assertTrue(matches(parse_pattern("a.*"), ("a", "b")))
        self.assertFalse(matches(parse_pattern("a.*"), ("a", "b", "c")))
        self.assertFalse(matches(parse_pattern("a.*"), ("a", 0)))
        self.assertFalse(matches(parse_pattern("a[]"), ("a", "b")))

    def test_covered_reaches_down_not_up_or_sideways(self):
        patterns = [parse_pattern("a.b")]
        self.assertTrue(covered(patterns, ("a", "b")))
        self.assertTrue(covered(patterns, ("a", "b", "c", 0)))
        self.assertFalse(covered(patterns, ("a",)))
        self.assertFalse(covered(patterns, ("a", "bb")))
        self.assertFalse(covered(patterns, ("b",)))
        self.assertFalse(covered([], ("a",)))


class Comparison(unittest.TestCase):
    def test_equal(self):
        value = {"a": [1, "x", None, {"b": True}], "c": {}}
        self.assertEqual(found(value, json.loads(json.dumps(value))), [])

    def test_null_is_absent(self):
        self.assertEqual(found({"a": None}, {}), [])
        self.assertEqual(found({}, {"a": None}), [])

    def test_null_is_not_absent_in_raw_values(self):
        raw = [parse_pattern("d")]
        self.assertEqual(found({"d": {"a": None}}, {"d": {}}, raw), [(LOST, "d.a")])
        self.assertEqual(found({"d": {}}, {"d": {"a": None}}, raw), [(INVENTED, "d.a")])
        self.assertEqual(found({"d": {"a": None}}, {"d": {"a": None}}, raw), [])
        self.assertEqual(found({"d": None}, {}, raw), [])  # the field itself

    def test_invented(self):
        for made_up in ("", 0, False, [], {}, {"x": None}):
            self.assertEqual(found({}, {"a": made_up}), [(INVENTED, "a")], repr(made_up))
            self.assertEqual(found({"a": None}, {"a": made_up}), [(INVENTED, "a")], repr(made_up))

    def test_lost(self):
        for value in ("", 0, False, [], {}, "x"):
            self.assertEqual(found({"a": value}, {}), [(LOST, "a")], repr(value))
            self.assertEqual(found({"a": value}, {"a": None}), [(LOST, "a")], repr(value))

    def test_changed(self):
        for sent, seen in (
            ("1", 1), (1, "1"), (1, True), (True, 1), (0, False), ("a", "A"), ([], {}), ({}, []), ("", []),
            (9007199254740993, 9007199254740992), ("caf\u00e9", "caf?"),
        ):
            self.assertEqual(found({"a": sent}, {"a": seen}), [(CHANGED, "a")], (sent, seen))

    def test_case_of_a_key(self):
        self.assertEqual(sorted(found({"id": 1}, {"Id": 1})), [(INVENTED, "Id"), (LOST, "id")])

    def test_arrays(self):
        self.assertEqual(found([1, 2, 3], [1]), [(LOST, "[1]"), (LOST, "[2]")])
        self.assertEqual(found([1], [1, 2]), [(INVENTED, "[1]")])
        self.assertEqual(found([1, 2], [2, 1]), [(CHANGED, "[0]"), (CHANGED, "[1]")])


class Editing(unittest.TestCase):
    def test_put_and_remove_copy(self):
        value = {"a": [{"b": 1}]}
        self.assertEqual(put(value, ("a", 0, "b"), 2), {"a": [{"b": 2}]})
        self.assertEqual(remove(value, ("a", 0, "b")), {"a": [{}]})
        self.assertEqual(value, {"a": [{"b": 1}]})

    def test_every_path(self):
        paths = [path for path, _ in every_path({"a": [{"b": 1}], "c": 2})]
        self.assertEqual(paths, [("a",), ("a", 0), ("a", 0, "b"), ("c",)])


class SnsSpelling(unittest.TestCase):
    def test_one_spelling(self):
        event = {"Records": [{"Sns": {"SigningCertUrl": "a", "UnsubscribeURL": "b"}}]}
        wanted = {"Records": [{"Sns": {"SigningCertURL": "a", "UnsubscribeUrl": "b"}}]}
        self.assertEqual(same_spelling(event, "x"), wanted)
        self.assertEqual(same_spelling(wanted, "x"), wanted)
        self.assertEqual(same_spelling({"Records": "text"}, "x"), {"Records": "text"})

    def test_both_spellings(self):
        with self.assertRaises(CheckFailed):
            same_spelling({"Records": [{"Sns": {"SigningCertUrl": "a", "SigningCertURL": "a"}}]}, "x")
        event = {"Records": [{"Sns": {"SigningCertUrl": None, "SigningCertURL": "a"}}]}
        self.assertEqual(same_spelling(event, "x"), event)


class Fixtures(unittest.TestCase):
    def test_every_fixture_names_its_source(self):
        for kind in sorted(os.listdir(FIXTURES)):
            folder = os.path.join(FIXTURES, kind)
            with open(os.path.join(folder, "source.json"), encoding="utf-8") as handle:
                sources = json.load(handle)
            files = sorted(name for name in os.listdir(folder) if name != "source.json")
            self.assertEqual(files, sorted(sources), kind)
            for name, source in sources.items():
                self.assertTrue(source["url"].startswith("https://docs.aws.amazon.com/"), name)
                self.assertRegex(source["fetched"], r"^\d{4}-\d\d-\d\d$")


class StandIns(unittest.TestCase):
    def test_every_broken_stand_in_is_run(self):
        import prove_events

        with open(os.path.join(os.path.dirname(FIXTURES), "standins", "events_broken.py"), encoding="utf-8") as handle:
            names = {line.split('"')[1] for line in handle if line.startswith("    name = ")}
        self.assertEqual(names, {row[0] for row in prove_events.ROWS} - {"good"})


if __name__ == "__main__":
    unittest.main()
