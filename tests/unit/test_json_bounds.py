"""The shared recursive bounder: one walk, caller-supplied caps (issue #614).

``errors`` bounds an upstream document before inlining it into a tool result,
and ``call_log`` projects a result before serializing its row. Both callers
use the same walk with different caps and markers; this suite pins the walk's
contract and the two specs' shapes, so a drift between a caller's numbers and
its spec is a test failure rather than a silent behavior change.
"""

import pytest

from nextdns_mcp import call_log, errors
from nextdns_mcp.json_bounds import BoundSpec, bound_json


class TestStringCap:
    def test_a_cut_string_carries_the_marker_and_the_flag(self):
        spec = BoundSpec(max_string_chars=4, string_marker="…")
        bounded, cut = bound_json("abcdefgh", spec)
        assert bounded == "abcd…"
        assert cut is True

    def test_a_string_under_the_cap_passes_through_unmarked(self):
        spec = BoundSpec(max_string_chars=4)
        bounded, cut = bound_json("abc", spec)
        assert bounded == "abc"
        assert cut is False

    def test_a_cut_string_without_a_marker_cuts_bare(self):
        spec = BoundSpec(max_string_chars=2)
        bounded, cut = bound_json("abcd", spec)
        assert bounded == "ab"
        assert cut is True


class TestContainers:
    def test_containers_are_rebuilt_with_flag_propagating_from_a_deep_string(self):
        spec = BoundSpec(max_string_chars=2)
        bounded, cut = bound_json({"a": {"b": ["x" * 5, 7]}}, spec)
        assert bounded == {"a": {"b": ["xx", 7]}}
        assert cut is True

    def test_a_scalar_passes_through_with_no_flag(self):
        spec = BoundSpec(max_string_chars=2)
        assert bound_json(42, spec) == (42, False)
        assert bound_json(None, spec) == (None, False)
        assert bound_json(True, spec) == (True, False)

    def test_the_input_document_is_not_mutated(self):
        spec = BoundSpec(max_string_chars=2)
        source = {"a": ["x" * 5, {"b": ["y" * 5]}]}
        snapshot = {"a": ["x" * 5, {"b": ["y" * 5]}]}
        bound_json(source, spec)
        assert source == snapshot


class TestSpecValidation:
    def test_max_items_without_an_omission_key_is_rejected(self):
        with pytest.raises(ValueError, match="omitted_key is required when max_items is set"):
            BoundSpec(max_string_chars=10, max_items=1)

    def test_an_omission_key_without_a_list_cap_is_allowed(self):
        spec = BoundSpec(max_string_chars=10, omitted_key="_omitted_items")
        assert bound_json([1, 2], spec) == ([1, 2], False)


class TestListCap:
    def test_a_list_over_the_cap_keeps_leading_items_and_names_the_dropped_ones(self):
        spec = BoundSpec(max_string_chars=200, max_items=2, omitted_key="_omitted_items")
        bounded, cut = bound_json(["a", "b", "c", "d", "e"], spec)
        assert bounded == ["a", "b", {"_omitted_items": 3}]
        assert cut is True

    def test_a_list_within_the_cap_is_kept_whole_without_a_marker(self):
        spec = BoundSpec(max_string_chars=200, max_items=3, omitted_key="_omitted_items")
        bounded, cut = bound_json(["a", "b", "c"], spec)
        assert bounded == ["a", "b", "c"]
        assert cut is False

    def test_the_omission_marker_counts_what_the_cap_dropped(self):
        spec = BoundSpec(max_string_chars=200, max_items=1, omitted_key="_omitted_items")
        bounded, _ = bound_json(["a", "b", "c", "d"], spec)
        assert bounded == ["a", {"_omitted_items": 3}]


class TestKeyCap:
    def test_a_dict_over_the_key_cap_keeps_the_leading_keys_and_flags_the_drop(self):
        # Keys the cap drops are content the reader cannot see is missing, so
        # the cut is flagged exactly like a dropped list item (issue #753).
        spec = BoundSpec(max_string_chars=200, max_keys=2)
        bounded, cut = bound_json({"a": 1, "b": 2, "c": 3}, spec)
        assert bounded == {"a": 1, "b": 2}
        assert cut is True

    def test_the_key_cap_slices_lazily(self):
        consumed: list[str] = []

        class CountingDict(dict):
            def items(self):
                for item in dict.items(self):
                    consumed.append(item[0])
                    yield item

        spec = BoundSpec(max_string_chars=200, max_keys=2)
        bound_json(CountingDict({"a": 1, "b": 2, "c": 3}), spec)
        assert consumed == ["a", "b"]


class TestKeyBounding:
    def test_keys_pass_through_uncapped_when_the_spec_does_not_bound_them(self):
        spec = BoundSpec(max_string_chars=4)
        bounded, cut = bound_json({"abcdef": "x"}, spec)
        assert bounded == {"abcdef": "x"}
        assert cut is False

    def test_a_long_key_is_cut_marked_and_flagged_when_the_spec_bounds_keys(self):
        spec = BoundSpec(max_string_chars=4, string_marker="…", bound_keys=True)
        bounded, cut = bound_json({"abcdef": "v"}, spec)
        assert bounded == {"abcd…": "v"}
        assert cut is True

    def test_a_key_under_the_cap_keeps_its_text_and_value(self):
        spec = BoundSpec(max_string_chars=4, string_marker="…", bound_keys=True)
        bounded, cut = bound_json({"abc": "x"}, spec)
        assert bounded == {"abc": "x"}
        assert cut is False

    def test_cut_keys_that_collide_are_named_so_no_field_is_lost(self):
        spec = BoundSpec(max_string_chars=4, string_marker="…", bound_keys=True)
        bounded, cut = bound_json({"abcde one": 1, "abcde two": 2, "abcde three": 3}, spec)
        assert bounded == {"abcd…": 1, "abcd… [duplicate 2]": 2, "abcd… [duplicate 3]": 3}
        assert cut is True

    def test_collision_naming_stays_correct_at_scale(self):
        spec = BoundSpec(max_string_chars=4, string_marker="…", bound_keys=True)
        source = {f"abcde {index}": index for index in range(100)}
        bounded, cut = bound_json(source, spec)
        assert bounded["abcd…"] == 0
        for index in range(2, 101):
            assert bounded[f"abcd… [duplicate {index}]"] == index - 1
        assert cut is True

    def test_a_candidate_name_already_in_the_mapping_is_skipped(self):
        # ``bound_key`` never overwrites a field the mapping under construction
        # already holds, even a literal one spelled like a collision candidate:
        # the search steps past it to the next free suffix.
        from nextdns_mcp.json_bounds import bound_key

        spec = BoundSpec(max_string_chars=4, string_marker="…", bound_keys=True)
        bounded: dict = {"abcd…": "kept", "abcd… [duplicate 2]": "literal"}
        key, cut = bound_key(bounded, "abcde one", spec, {})
        assert key == "abcd… [duplicate 3]"
        assert cut is True

    def test_the_suffix_search_probes_each_candidate_at_most_once(self):
        # The collision counter never moves backwards, so naming n colliding
        # keys costs O(n) membership probes in total; restarting from
        # [duplicate 2] on every collision cost O(n^2) (issue #753).
        from nextdns_mcp.json_bounds import _distinct_key

        class CountingDict(dict):
            def __init__(self) -> None:
                super().__init__()
                self.contains_calls = 0

            def __contains__(self, key):
                self.contains_calls += 1
                return super().__contains__(key)

        bounded = CountingDict()
        bounded["k"] = None
        collisions: dict[str, int] = {}
        for _ in range(200):
            bounded[_distinct_key(bounded, "k", collisions)] = None
        assert bounded.contains_calls == 200

    def test_a_non_string_key_passes_through_without_a_flag(self):
        # ``json`` never decodes a non-string key, but a caller that walks a
        # document it did not write must not fail on a key the string cap
        # cannot be applied to.
        spec = BoundSpec(max_string_chars=4, string_marker="…", bound_keys=True)
        bounded, cut = bound_json({422: "x"}, spec)
        assert bounded == {422: "x"}
        assert cut is False


class TestFloatNormalization:
    @pytest.mark.parametrize("value,expected", [(float("inf"), "inf"), (float("-inf"), "-inf"), (float("nan"), "nan")])
    def test_non_finite_floats_become_strict_json_strings_in_one_walk(self, value, expected):
        spec = BoundSpec(max_string_chars=200)
        assert bound_json(value, spec) == (expected, False)
        assert bound_json({"k": [value]}, spec) == ({"k": [expected]}, False)
        assert bound_json({value: "v"}, spec) == ({expected: "v"}, False)

    def test_a_finite_float_passes_through_unchanged(self):
        spec = BoundSpec(max_string_chars=200)
        assert bound_json(1.5, spec) == (1.5, False)

    def test_a_normalized_float_key_is_capped_and_deduplicated_when_bound_keys_is_set(self):
        spec = BoundSpec(max_string_chars=2, string_marker="…", bound_keys=True)
        assert bound_json({float("inf"): 1, "infinite": 2}, spec) == ({"in…": 1, "in… [duplicate 2]": 2}, True)

    def test_a_normalized_float_key_that_equals_a_literal_key_does_not_overwrite_it(self):
        spec = BoundSpec(max_string_chars=200)
        bounded, cut = bound_json({float("inf"): 1, "inf": 2}, spec)
        assert bounded == {"inf": 1, "inf [duplicate 2]": 2}
        assert cut is False

    def test_a_normalized_float_is_still_cut_by_the_string_cap(self):
        spec = BoundSpec(max_string_chars=2, string_marker="…")
        assert bound_json(float("inf"), spec) == ("in…", True)
        assert bound_json(float("-inf"), spec) == ("-i…", True)

    def test_a_normalized_float_under_a_generous_cap_is_not_flagged_as_cut(self):
        spec = BoundSpec(max_string_chars=200)
        assert bound_json(float("nan"), spec) == ("nan", False)

    def test_positional_construction_keeps_bound_keys_in_its_original_slot(self):
        spec = BoundSpec(10, "", 1, "omitted", 5, 3, True)
        assert spec.bound_keys is True
        assert spec.max_nodes is None


class TestNodeBudget:
    def test_a_wide_list_stops_at_the_node_budget_and_marks_unvisited_items(self):
        spec = BoundSpec(max_string_chars=200, max_nodes=4, omitted_key="_omitted_items")
        bounded, cut = bound_json([10, 20, 30, 40, 50], spec)
        assert bounded == [10, 20, 30, {"_omitted_items": 2}]
        assert cut is True

    def test_a_wide_list_without_an_omission_key_still_flags_the_cut(self):
        spec = BoundSpec(max_string_chars=200, max_nodes=3)
        bounded, cut = bound_json([10, 20, 30, 40], spec)
        assert bounded == [10, 20]
        assert cut is True

    def test_an_exhausted_budget_projects_a_scalar_to_none(self):
        spec = BoundSpec(max_string_chars=200, max_nodes=0)
        assert bound_json(42, spec) == (None, True)

    def test_a_root_scalar_spends_the_whole_budget(self):
        spec = BoundSpec(max_string_chars=200, max_nodes=1)
        assert bound_json(42, spec) == (42, False)

    def test_an_empty_container_spends_only_the_root_node(self):
        spec = BoundSpec(max_string_chars=200, max_nodes=1)
        assert bound_json({}, spec) == ({}, False)
        assert bound_json([], spec) == ([], False)

    def test_a_nested_dict_spends_nodes_on_keys_and_values_and_stops_early(self):
        consumed: list[str] = []

        class CountingDict(dict):
            def items(self):
                for item in dict.items(self):
                    consumed.append(item[0])
                    yield item

        spec = BoundSpec(max_string_chars=200, max_nodes=4)
        source = CountingDict({"a": 1, "b": 2, "c": 3, "d": 4})
        bounded, cut = bound_json(source, spec)
        # Root (1) + key "a" (2) + value 1 (3) + key "b" (4): the value of "b"
        # projects to None, and the loop stops on the next item instead of
        # walking the rest of the mapping.
        assert bounded == {"a": 1, "b": None}
        assert cut is True
        assert consumed == ["a", "b", "c"]

    def test_a_nested_container_respects_the_node_budget_across_levels(self):
        spec = BoundSpec(max_string_chars=200, max_nodes=4)
        bounded, cut = bound_json({"outer": ["x", "y", "z"]}, spec)
        assert bounded == {"outer": ["x"]}
        assert cut is True

    def test_a_depth_cut_charges_each_processed_child_against_the_budget(self):
        spec = BoundSpec(max_string_chars=200, max_depth=0, max_nodes=3)
        bounded, cut = bound_json(["a", "b", "c", "d"], spec)
        assert bounded == [None, None]
        assert cut is True

    def test_a_width_cap_is_sliced_lazily_against_the_budget(self):
        """The capped prefix is pulled item by item, never copied whole.

        Output and omission count are identical whether the cap slices eagerly or
        lazily, so only the source list itself can witness the difference: this
        list records every element the walk pulls and every slice it takes.
        """

        class WitnessList(list):
            def __init__(self, items: list[str]) -> None:
                super().__init__(items)
                self.pulled: list[str] = []
                self.sliced: list[slice] = []

            def __iter__(self):
                for item in list.__iter__(self):
                    self.pulled.append(item)
                    yield item

            def __getitem__(self, index):
                if isinstance(index, slice):
                    self.sliced.append(index)
                return list.__getitem__(self, index)

        spec = BoundSpec(max_string_chars=200, max_items=8, omitted_key="_omitted_items", max_nodes=2)
        source = WitnessList([f"item-{i}" for i in range(12)])
        bounded, cut = bound_json(source, spec)
        assert bounded == ["item-0", {"_omitted_items": 11}]
        assert cut is True
        # Root (1 node) + item-0 (1 node) spends the budget; the walk stops at the
        # next item rather than copying the eight-child prefix the cap allows.
        assert source.sliced == []
        assert source.pulled == ["item-0", "item-1"]


class TestDepthCap:
    def test_a_nesting_past_the_depth_cap_is_projected_to_none(self):
        spec = BoundSpec(max_string_chars=200, max_depth=2)
        bounded, _ = bound_json({"data": {"list": [["deep"]]}}, spec)
        assert bounded == {"data": {"list": [None]}}

    def test_the_depth_offset_is_honored(self):
        spec = BoundSpec(max_string_chars=200, max_depth=1)
        bounded, _ = bound_json([["deep"]], spec, depth=1)
        assert bounded == [None]

    def test_a_depth_cut_is_flagged(self):
        # The None left behind is indistinguishable from a null the document
        # carried, so the cut is flagged like every other drop (issue #753).
        spec = BoundSpec(max_string_chars=200, max_depth=1)
        _, cut = bound_json([["deep"]], spec)
        assert cut is True


class TestCallerSpecs:
    def test_the_error_path_spec_matches_the_module_constants(self):
        from nextdns_mcp.errors import body as errors_body
        from nextdns_mcp.errors.body import _BODY_BOUNDS

        assert _BODY_BOUNDS.max_string_chars == errors.MAX_RESPONSE_BODY_CHARS
        assert _BODY_BOUNDS.string_marker == errors.TRUNCATION_MARKER
        assert _BODY_BOUNDS.max_items == errors_body.MAX_BODY_ITEMS
        assert _BODY_BOUNDS.omitted_key == errors_body.BODY_OMITTED_ITEMS_KEY
        assert _BODY_BOUNDS.max_keys == errors_body.MAX_BODY_KEYS
        assert _BODY_BOUNDS.max_depth == errors_body.MAX_BODY_DEPTH

    def test_the_call_log_spec_matches_the_module_constants(self):
        from nextdns_mcp.call_log.projection import _PROJECTION_BOUNDS

        assert (
            BoundSpec(
                max_string_chars=call_log.PROJECT_MAX_STRING_CHARS,
                max_items=call_log.PROJECT_MAX_ITEMS,
                omitted_key=call_log.OMITTED_ITEMS_KEY,
                max_keys=call_log.PROJECT_MAX_KEYS,
                max_depth=call_log.PROJECT_MAX_DEPTH,
                max_nodes=call_log.PROJECT_MAX_NODES,
            )
            == _PROJECTION_BOUNDS
        )

    def test_the_error_path_spec_bounds_keys_and_the_call_log_one_does_not(self):
        from nextdns_mcp.call_log.projection import _PROJECTION_BOUNDS
        from nextdns_mcp.errors.body import _BODY_BOUNDS

        # The errors caller inlines documents it did not write, so keys are
        # capped there (issue #600); the call log writes its own projection
        # and keeps keys verbatim.
        assert _BODY_BOUNDS.bound_keys is True
        assert _PROJECTION_BOUNDS.bound_keys is False

    def test_the_spec_is_frozen(self):
        from dataclasses import FrozenInstanceError

        spec = BoundSpec(max_string_chars=1)
        with pytest.raises(FrozenInstanceError):
            spec.max_items = 1  # type: ignore[misc]
