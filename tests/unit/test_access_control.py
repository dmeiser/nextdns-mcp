import os

import pytest

from nextdns_mcp.clients import extract_profile_id_from_url
from nextdns_mcp.config import (
    can_read_profile,
    can_write_profile,
    get_readable_profiles,
    get_writable_profiles,
    parse_profile_list,
)
from nextdns_mcp.constants import is_write_operation
from nextdns_mcp.utils import is_safe_profile_id


@pytest.fixture
def clean_env(monkeypatch):
    for key in list(os.environ.keys()):
        monkeypatch.delenv(key, raising=False)
    return monkeypatch.setenv


class TestParseProfileList:
    def test_parse_empty_string(self):
        result = parse_profile_list("")
        assert result is None

    def test_parse_whitespace_only(self):
        result = parse_profile_list("   ")
        assert result is None

    def test_parse_all_uppercase(self):
        result = parse_profile_list("ALL")
        assert result == set()

    def test_parse_all_lowercase(self):
        result = parse_profile_list("all")
        assert result == set()

    def test_parse_all_mixed_case(self):
        result = parse_profile_list("All")
        assert result == set()

    def test_parse_all_with_whitespace(self):
        result = parse_profile_list("  ALL  ")
        assert result == set()

    def test_parse_single_profile(self):
        result = parse_profile_list("abc123")
        assert result == {"abc123"}

    def test_parse_multiple_profiles(self):
        result = parse_profile_list("abc123,def456,ghi789")
        assert result == {"abc123", "def456", "ghi789"}

    def test_parse_with_whitespace(self):
        result = parse_profile_list(" abc123 , def456 , ghi789 ")
        assert result == {"abc123", "def456", "ghi789"}

    def test_parse_ignores_empty_items(self):
        result = parse_profile_list("abc123,,def456,  ,ghi789")
        assert result == {"abc123", "def456", "ghi789"}

    def test_parse_normalizes_to_lowercase(self):
        result = parse_profile_list("2F4A9B,AbC123,DEF456")
        assert result == {"2f4a9b", "abc123", "def456"}


class TestGetReadableProfiles:
    def test_empty_returns_none(self, clean_env):
        result = get_readable_profiles()
        assert result is None

    def test_all_returns_empty_set(self, clean_env):
        clean_env("NEXTDNS_READABLE_PROFILES", "ALL")
        result = get_readable_profiles()
        assert result == set()

    def test_returns_readable_profiles(self, clean_env):
        clean_env("NEXTDNS_READABLE_PROFILES", "abc123,def456")
        result = get_readable_profiles()
        assert result == {"abc123", "def456"}

    def test_writable_does_not_affect_readable(self, clean_env):
        clean_env("NEXTDNS_WRITABLE_PROFILES", "ghi789")
        result = get_readable_profiles()
        assert result is None

    def test_combines_readable_and_writable(self, clean_env):
        clean_env("NEXTDNS_READABLE_PROFILES", "abc123")
        clean_env("NEXTDNS_WRITABLE_PROFILES", "def456,ghi789")
        result = get_readable_profiles()
        assert result == {"abc123"}

    def test_readable_without_writable(self, clean_env):
        clean_env("NEXTDNS_READABLE_PROFILES", "abc123")
        result = get_readable_profiles()
        assert result == {"abc123"}


class TestGetWritableProfiles:
    def test_empty_returns_none(self, clean_env):
        result = get_writable_profiles()
        assert result is None

    def test_all_returns_empty_set(self, clean_env):
        clean_env("NEXTDNS_WRITABLE_PROFILES", "ALL")
        result = get_writable_profiles()
        assert result == set()

    def test_returns_writable_profiles(self, clean_env):
        clean_env("NEXTDNS_WRITABLE_PROFILES", "abc123,def456")
        result = get_writable_profiles()
        assert result == {"abc123", "def456"}

    def test_read_only_returns_none(self, clean_env):
        clean_env("NEXTDNS_READ_ONLY", "true")
        clean_env("NEXTDNS_WRITABLE_PROFILES", "abc123,def456")
        result = get_writable_profiles()
        assert result is None


class TestCanReadProfile:
    def test_denies_all_when_empty(self, clean_env):
        assert can_read_profile("abc123") is False
        assert can_read_profile("xyz999") is False

    def test_allows_all_when_set_to_all(self, clean_env):
        clean_env("NEXTDNS_READABLE_PROFILES", "ALL")
        assert can_read_profile("abc123") is True
        assert can_read_profile("xyz999") is True

    def test_allows_only_listed_profiles(self, clean_env):
        clean_env("NEXTDNS_READABLE_PROFILES", "abc123,def456")
        assert can_read_profile("abc123") is True
        assert can_read_profile("def456") is True
        assert can_read_profile("xyz999") is False

    def test_writable_is_readable(self, clean_env):
        clean_env("NEXTDNS_READABLE_PROFILES", "abc123")
        clean_env("NEXTDNS_WRITABLE_PROFILES", "ghi789")
        assert can_read_profile("abc123") is True
        assert can_read_profile("ghi789") is True
        assert can_read_profile("xyz999") is False

    def test_writable_implies_readable_when_readable_unset(self, clean_env):
        clean_env("NEXTDNS_WRITABLE_PROFILES", "abc123")
        assert can_read_profile("abc123") is True
        assert can_read_profile("xyz999") is False

    def test_uppercase_config_lowercase_query(self, clean_env):
        """Regression test for #168."""
        clean_env("NEXTDNS_READABLE_PROFILES", "2F4A9B")
        assert can_read_profile("2f4a9b") is True

    def test_lowercase_config_uppercase_query(self, clean_env):
        clean_env("NEXTDNS_READABLE_PROFILES", "2f4a9b")
        assert can_read_profile("2F4A9B") is True

    def test_mixed_case_round_trips(self, clean_env):
        clean_env("NEXTDNS_READABLE_PROFILES", "2F4a9B")
        assert can_read_profile("2f4a9b") is True
        assert can_read_profile("2F4A9B") is True
        assert can_read_profile("2F4a9B") is True
        assert can_read_profile("2f4A9b") is True
        assert can_read_profile("xyz999") is False

    def test_uppercase_writable_implies_readable_lowercase_query(self, clean_env):
        clean_env("NEXTDNS_WRITABLE_PROFILES", "2F4A9B")
        assert can_read_profile("2f4a9b") is True


class TestCanWriteProfile:
    def test_denies_all_when_empty(self, clean_env):
        assert can_write_profile("abc123") is False
        assert can_write_profile("xyz999") is False

    def test_allows_all_when_set_to_all(self, clean_env):
        clean_env("NEXTDNS_WRITABLE_PROFILES", "ALL")
        assert can_write_profile("abc123") is True
        assert can_write_profile("xyz999") is True

    def test_allows_only_listed_profiles(self, clean_env):
        clean_env("NEXTDNS_WRITABLE_PROFILES", "abc123,def456")
        assert can_write_profile("abc123") is True
        assert can_write_profile("def456") is True
        assert can_write_profile("xyz999") is False

    def test_read_only_denies_all(self, clean_env):
        clean_env("NEXTDNS_READ_ONLY", "true")
        clean_env("NEXTDNS_WRITABLE_PROFILES", "abc123,def456")
        assert can_write_profile("abc123") is False
        assert can_write_profile("def456") is False
        assert can_write_profile("xyz999") is False

    def test_uppercase_config_lowercase_query(self, clean_env):
        """Regression test for #168."""
        clean_env("NEXTDNS_WRITABLE_PROFILES", "2F4A9B")
        assert can_write_profile("2f4a9b") is True

    def test_lowercase_config_uppercase_query(self, clean_env):
        clean_env("NEXTDNS_WRITABLE_PROFILES", "2f4a9b")
        assert can_write_profile("2F4A9B") is True

    def test_mixed_case_round_trips(self, clean_env):
        clean_env("NEXTDNS_WRITABLE_PROFILES", "2F4a9B")
        assert can_write_profile("2f4a9b") is True
        assert can_write_profile("2F4A9B") is True
        assert can_write_profile("2F4a9B") is True
        assert can_write_profile("2f4A9b") is True
        assert can_write_profile("xyz999") is False


class TestProtectedProfiles:
    """NEXTDNS_PROTECTED_PROFILES: a write denylist that overrides even ALL."""

    def test_unset_protects_nothing(self, clean_env):
        clean_env("NEXTDNS_WRITABLE_PROFILES", "ALL")
        assert can_write_profile("abc123") is True

    def test_protected_denies_write_even_when_all_writable(self, clean_env):
        clean_env("NEXTDNS_WRITABLE_PROFILES", "ALL")
        clean_env("NEXTDNS_PROTECTED_PROFILES", "aa11aa")
        assert can_write_profile("aa11aa") is False
        assert can_write_profile("abc123") is True

    def test_protected_denies_write_even_when_explicitly_writable(self, clean_env):
        clean_env("NEXTDNS_WRITABLE_PROFILES", "aa11aa,abc123")
        clean_env("NEXTDNS_PROTECTED_PROFILES", "aa11aa")
        assert can_write_profile("aa11aa") is False
        assert can_write_profile("abc123") is True

    def test_protected_is_case_insensitive(self, clean_env):
        clean_env("NEXTDNS_WRITABLE_PROFILES", "ALL")
        clean_env("NEXTDNS_PROTECTED_PROFILES", "2F4A9B")
        assert can_write_profile("2f4a9b") is False
        assert can_write_profile("2F4A9B") is False

    def test_reads_are_unaffected(self, clean_env):
        clean_env("NEXTDNS_READABLE_PROFILES", "ALL")
        clean_env("NEXTDNS_PROTECTED_PROFILES", "aa11aa")
        assert can_read_profile("aa11aa") is True

    def test_multiple_protected_ids(self, clean_env):
        clean_env("NEXTDNS_WRITABLE_PROFILES", "ALL")
        clean_env("NEXTDNS_PROTECTED_PROFILES", "aa11aa, ff66ff ,")
        assert can_write_profile("aa11aa") is False
        assert can_write_profile("ff66ff") is False
        assert can_write_profile("abc123") is True


class TestExtractProfileIdFromUrl:
    def test_extracts_from_settings_url(self):
        result = extract_profile_id_from_url("/profiles/abc123/settings")
        assert result == "abc123"

    def test_extracts_from_profile_url(self):
        result = extract_profile_id_from_url("/profiles/def456")
        assert result == "def456"

    def test_extracts_from_nested_url(self):
        result = extract_profile_id_from_url("/profiles/ghi789/privacy/blocklists")
        assert result == "ghi789"

    def test_extracts_without_leading_slash(self):
        result = extract_profile_id_from_url("profiles/jkl012/logs")
        assert result == "jkl012"

    def test_returns_none_for_absolute_url(self):
        result = extract_profile_id_from_url("https://evil.example/profiles/abc123/settings")
        assert result is None

    def test_returns_none_for_authority_url(self):
        result = extract_profile_id_from_url("//evil.example/profiles/abc123/settings")
        assert result is None

    def test_returns_none_for_list_profiles(self):
        result = extract_profile_id_from_url("/profiles")
        assert result is None

    def test_returns_none_for_non_profile_url(self):
        result = extract_profile_id_from_url("/analytics/status")
        assert result is None


class TestIsWriteOperation:
    def test_get_is_not_write(self):
        assert is_write_operation("GET") is False
        assert is_write_operation("get") is False

    def test_post_is_write(self):
        assert is_write_operation("POST") is True
        assert is_write_operation("post") is True

    def test_put_is_write(self):
        assert is_write_operation("PUT") is True
        assert is_write_operation("put") is True

    def test_patch_is_write(self):
        assert is_write_operation("PATCH") is True
        assert is_write_operation("patch") is True

    def test_delete_is_write(self):
        assert is_write_operation("DELETE") is True
        assert is_write_operation("delete") is True


class TestSafeIdValidation:
    def test_is_safe_profile_id_accepts_api_ids(self):
        for profile_id in ("abc123", "ab12xyz", "ab12xyz0", "ab12xyz01", "52547adaed"):
            assert is_safe_profile_id(profile_id) is True

    def test_is_safe_profile_id_rejects_non_api_ids(self):
        assert is_safe_profile_id("abc12") is False
        assert is_safe_profile_id("abc123def01") is False
        assert is_safe_profile_id("abc123\n") is False
        assert is_safe_profile_id("AbC123") is False
        assert is_safe_profile_id("ABCDEF") is False
        assert is_safe_profile_id("abc_def") is False
        assert is_safe_profile_id("abc-def") is False
        assert is_safe_profile_id("abc.def") is False

    def test_is_safe_profile_id_rejects_path_traversal(self):
        assert is_safe_profile_id("abc/../def") is False
        assert is_safe_profile_id("abc/def") is False
        assert is_safe_profile_id("") is False

    # The entry-id traversal guard lives where the value is used: the generated tool
    # refuses an id that could address another endpoint (spec_arguments._UNSAFE_PATH_VALUE),
    # which is the only place an entry id is ever put into a URL. See
    # tests/unit/test_spec_tools.py for that guard's cases.


class TestExtractProfileIdFromUrlValidation:
    def test_returns_none_for_path_traversal_profile_id(self):
        result = extract_profile_id_from_url("/profiles/allowed123/../../profiles/denied456/settings")
        assert result is None

    def test_returns_none_for_invalid_profile_id_characters(self):
        result = extract_profile_id_from_url("/profiles/abc.def/settings")
        assert result is None

    def test_returns_none_for_overlong_profile_id(self):
        # 40-char IDs previously passed local validation then 404ed upstream.
        result = extract_profile_id_from_url("/profiles/" + "a" * 40 + "/settings")
        assert result is None

    def test_returns_none_for_mixed_case_profile_id(self):
        result = extract_profile_id_from_url("/profiles/AbC123/settings")
        assert result is None

    def test_returns_none_for_profile_id_with_underscore(self):
        result = extract_profile_id_from_url("/profiles/abc_def/settings")
        assert result is None

    def test_returns_none_for_percent_encoded_trailing_newline(self):
        # httpx decodes the path while parsing, so this segment is "abc123\n".
        # ``$`` matched before that newline and handed the ACL an id no
        # NEXTDNS_PROTECTED_PROFILES entry can equal (issue #747).
        result = extract_profile_id_from_url("/profiles/abc123%0a/settings")
        assert result is None

    def test_returns_none_for_url_with_a_literal_control_character(self):
        # An unparseable URL has no classifiable path: it must report no id
        # rather than raising httpx.InvalidURL out of the access-control layer.
        result = extract_profile_id_from_url("/profiles/abc123\n/settings")
        assert result is None
