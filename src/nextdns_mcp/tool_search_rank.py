"""Name- and word-aware ranking machinery for the search transforms.

Split out of ``tool_search`` so the ranking side and the serving side stay
separately readable: the transform overrides sit in ``tool_search``, answer
construction in ``tool_search_answer``, call-shape handling in
``tool_search_shape``. Everything here is a pure function of the catalog's tool names,
descriptions, and parameter schemas: query word folding, morphological
variants, catalog-wide shared-word discounting, and the name-overlap re-rank
that keeps a tool whose name is literally what the caller asked for ahead of
a longer-description BM25 match. The behaviors are pinned by the ranking
regression tests in ``tests/unit/test_tool_search.py``.

SPDX-License-Identifier: MIT
"""

import math
import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from fastmcp.tools.base import Tool

from .tools.dashboard.constants import DASHBOARD_SECTIONS
from .utils import tool_properties

_WORD_SPLIT = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])|[_\W]+")

# Explicit separators only: the boundaries a caller put between words. CamelCase
# transitions are inside one identifier, so they are not boundaries here.
_EXPLICIT_SPLIT = re.compile(r"[_\W]+")


def _fold_word(word: str) -> str:
    """Fold a plural word to its singular stem ('categories' -> 'category', 'profiles' -> 'profile')."""
    if len(word) > 3 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 3 and word.endswith("s"):
        return word[:-1]
    return word


# An all-caps acronym carrying a plural 's': the metric in `getAnalyticsIPsSeries`
# and `replaceSecurityTLDs`. The camel splitter has to choose between "IP"+"s" and
# "I"+"Ps", and it picks the latter, so the word the caller names ('ips') never
# reached the catalog and `plotAnalytics` - whose prose mentions every metric -
# outranked the tool whose name is the requested one. Measured on
# "analytics ips series": plotAnalytics 1, getAnalyticsIPsSeries 0, so a live run
# asked for a time series and was handed the plot tool first.
_ACRONYM_PLURAL = re.compile(r"[A-Z]{2,}s(?![a-z])")


def _acronym_words(name: str) -> set[str]:
    """The folded plural acronyms in a tool name ('IPs' -> 'ips', 'TLDs' -> 'tld')."""
    return {_fold_word(match.casefold()) for match in _ACRONYM_PLURAL.findall(name)}


def _flat_key(name: str) -> str:
    """A name with separators and case removed — the flat-equal comparison key."""
    return _WORD_SPLIT.sub("", name.casefold())


def comparable_words(text: str) -> set[str]:
    """Split a tool name or query into comparable words.

    Trailing 's' is stripped from longer words so the plural of a tool's name
    ('profiles' -> 'profile') matches the caller's wording ('delete profile'),
    and '-ies' folds the same way ('categories' -> 'category') so a plural
    query reaches a tool whose name and prose spell it singular. Both
    sides go through this function, so a crude fold is fine as long as it is
    symmetric: it only needs to make a name and a short query comparable, not
    to parse language.
    """
    return {_fold_word(raw.casefold()) for raw in _WORD_SPLIT.split(text) if raw.casefold()}


def _catalog_name_words(tools: Sequence[Tool]) -> set[str]:
    """The raw casefolded words of every tool NAME — the guard for variants.

    A partner spelling earns a ride in the query only when a tool name is
    actually spelled that way: 'category' names update...CategoryEntry and
    'categories' names get...Categories. Prose-only partners ('adds',
    'deletes' from the 'Adds.../Deletes...' description boilerplate) describe
    every tool and no tool, so they stay out of the expansion.
    """
    words: set[str] = set()
    for tool in tools:
        words.update(w.casefold() for w in _WORD_SPLIT.split(tool.name) if w)
    return words


def _morphological_partners(word: str) -> set[str]:
    """The plural/singular spellings this word could trade places with."""
    partners = {word + "s", word + "es"}
    if word.endswith("ies"):
        partners.add(word[:-3] + "y")
    elif word.endswith("y"):
        partners.add(word[:-1] + "ies")
    if word.endswith("s"):
        partners.add(word[:-1])
    return partners


def _usable_partners(word: str, vocabulary: set[str]) -> set[str]:
    """Partner spellings that are real catalog words and differ from the word itself."""
    return {p for p in _morphological_partners(word) if len(p) > 2 and p in vocabulary and p != word}


def variant_words(query: str, vocabulary: set[str], exclude: set[str] | frozenset[str] = frozenset()) -> set[str]:
    """Plural/singular partners of the query's words that tool names do use.

    bm25 indexes raw text with no stemming, so a query that says 'categories'
    never reaches a tool whose name and prose say 'category' - measured live,
    noun-only queries ('parental categories') left the per-entry update tool
    out of the answer entirely, and the caller bulk-replaced instead. The
    partner spellings ride along as extra query terms, but only when a tool
    name spells them, so the widening adds the missing signal and no guessed
    noise. A word the exclusion names says what every tool is scoped to and
    singles out nothing; widening it only strengthens every tool at once
    ('profiles' made listProfiles outrank deleteProfile for 'delete
    profile'), so it is left alone.
    """
    extra: set[str] = set()
    for raw in _WORD_SPLIT.split(query):
        word = raw.casefold()
        if len(word) < 3 or any(folded in exclude for folded in comparable_words(word)):
            continue
        extra.update(_usable_partners(word, vocabulary))
    return extra


# A word that names what every tool is scoped to, written straight before an
# identifier with a real separator between them: `profile 87c444`,
# `profile_id=87c444`. The separator is what makes the pair a reference; an
# identifier with the word fused into one token (`TEST_PROFILE_20261029`) is a
# name, not a scope mention, and the empty separator keeps it. A bare run of
# hex letters is not an identifier here: English words like `profile added`
# and `profile facade` are made entirely of hex digits, so the hex branch
# requires a decimal digit or an explicit `0x` prefix.
_SCOPE_MENTION = re.compile(
    r"""(?i)\b([a-z][a-z0-9_-]*)([\s :=/#'.\-]{0,3})(?:0x(?:[0-9a-f]{5,}|\d{4,})|(?=[0-9a-f]*\d)[0-9a-f]{5,}|\d{4,})['\"]?"""
)


def _parameter_words(tool: Tool) -> set[str]:
    """The words of one tool's parameter names."""
    words: set[str] = set()
    for parameter in tool_properties(tool):
        words.update(comparable_words(parameter))
    return words


def _scope_words(tools: Sequence[Tool]) -> set[str]:
    """Words naming the object every tool takes, so they single out no tool.

    `profile_id` is a parameter of nearly every tool in this 78-operation
    catalog, and every task states the profile it acts on, so `profile` in a
    query says which account the work is on - not which tool the caller wants.
    """
    if len(tools) < 2:
        return set()
    threshold = max(2, (len(tools) + 1) // 2)
    counts: Counter[str] = Counter()
    for tool in tools:
        counts.update(_parameter_words(tool))
    return {word for word, count in counts.items() if count >= threshold}


def strip_scope_mentions(query: str, scope_words: set[str]) -> str:
    """Take scope references out of a query before anything scores it.

    Only the pair counts: `profile` on its own is a subject ("delete profile"),
    and stays. A word that is not a scope noun stays too, even before an
    identifier, because then the identifier is the thing being asked about.
    The captured token is compared through :func:`comparable_words` because the regex
    keeps a compound spelling whole (`profile_id`) while the scope set holds
    the split folded words (`profile`, `id`); without the split the `=`-mention
    the comment above cites never matched, measured live.
    """

    def _replace(match: re.Match[str]) -> str:
        separator = match.group(2)
        if separator and comparable_words(match.group(1)) & scope_words:
            return " "
        return match.group(0)

    return _SCOPE_MENTION.sub(_replace, query)


def _leading_word(name: str) -> str:
    """The first word of a tool name — the operation that name performs.

    Every ``operationId`` in this document is verb-first (``getX``, ``addX``,
    ``removeX``, ``updateX``, ``plotAnalytics``), so the leading word is the one
    thing that separates two tools over the same object: ``addToDenylist`` and
    ``updateDenylistEntry`` differ in nothing else their name says. It folds
    through :func:`_fold_word` like every other word, so a verb spelled plural
    compares equal to the query's singular.
    """
    for raw in _WORD_SPLIT.split(name):
        word = raw.casefold()
        if word:
            return _fold_word(word)
    return ""


# `section="all"` renders every card at once; as a query word it is a
# quantifier ("list all devices"), not a dashboard subject, so boosting on it
# would pull overviewDashboard ahead of the tool the caller actually named.
_NON_SUBJECT_SECTIONS = frozenset({"all"})
# Words the dashboard renders but no section spells: the widget and card
# vocabulary, plus the two spellings the old hand-written list carried for the
# encrypted-DNS and DNSSEC cards.
_DASHBOARD_VISUAL_WORDS = frozenset({"widget", "card", "visual", "encrypted", "dnssec"})
_DASHBOARD_SECTION_WORDS = _DASHBOARD_VISUAL_WORDS | frozenset(
    word for section in DASHBOARD_SECTIONS if section not in _NON_SUBJECT_SECTIONS for word in comparable_words(section)
)


def _name_words(tools: Sequence[Tool]) -> dict[str, set[str]]:
    """The pure comparable words of each tool's name, plus split-broken acronyms.

    Ranking boosts live apart in :func:`_boost_words` so exact word-set name
    matching (``profile/get`` -> ``getProfile``) compares only words the
    caller actually typed against words the tool's name actually spells.
    """
    return {tool.name: set(comparable_words(tool.name)) | _acronym_words(tool.name) for tool in tools}


_STATIC_TOOL_BOOSTS: Mapping[str, frozenset[str]] = {
    # ``overviewDashboard`` is a composite whose section names never appear in
    # its (camelCase) name, so a caller asking for "security analytics" or
    # "dashboard reasons" never reached it by name. Its sections are its
    # capabilities, and they ride along as ranking words.
    "overviewDashboard": _DASHBOARD_SECTION_WORDS,
    # getSettings is the parent endpoint for logs, blockPage, and performance.
    "getSettings": frozenset(comparable_words("general settings")),
    # getProfile is the primary "get profile" tool ("profile details").
    "getProfile": frozenset(comparable_words("details")),
}


def _boost_words(tools: Sequence[Tool]) -> dict[str, set[str]]:
    """Ranking-only boosts per tool, every token folded through :func:`comparable_words`.

    An unfolded token is dead: the old list spelled "details" and "countries",
    and `comparable_words` folds a query to "detail" and "country", so the
    boost matched nothing it was written for.
    """
    return {tool.name: set(_STATIC_TOOL_BOOSTS.get(tool.name, ())) for tool in tools}


def _accepted_value_words(schema: Any) -> set[str]:
    """The words of a parameter's accepted enum values ('countries' names the analytics `type`)."""
    accepted = schema.get("enum") if isinstance(schema, dict) else None
    if not isinstance(accepted, list):
        return set()
    return {word for value in accepted for word in comparable_words(str(value))}


def _vocabulary_words(tools: Sequence[Tool]) -> dict[str, set[str]]:
    """The words each tool's own contract uses: its parameters and accepted values.

    `countries` is an accepted value of the analytics-destination tools' `type`
    and of nothing else, so a caller that writes "countries" has named that
    family even when it never writes the words the tool's name spells.
    """
    out: dict[str, set[str]] = {}
    for tool in tools:
        words: set[str] = set()
        for parameter, schema in tool_properties(tool).items():
            words.update(comparable_words(parameter))
            words.update(_accepted_value_words(schema))
        out[tool.name] = words
    return out


_SHARED_WORD_SHARE = 0.1


def _word_counts(by_tool: dict[str, set[str]]) -> Counter[str]:
    """How many tools carry each word."""
    counts: Counter[str] = Counter()
    for words in by_tool.values():
        counts.update(words)
    return counts


def _shared_words(by_tool: dict[str, set[str]]) -> set[str]:
    """Words carried by enough of the catalog that they single out no tool.

    The share, not the raw count, is what cancels a word. This rule was written
    against an eight-tool catalog, where "two tools carry it" meant a quarter of
    everything; on the 78-operation document a verb like `remove` (six names) or an
    object like `tld` (four) is carried by a small slice and does say which tool the
    caller means, while `get` (thirty names) and `profile` (every tool) still cancel
    themselves out. Counting any second carrier as shared made almost every verb and
    noun cancel out at this catalog size, which left ties broken by alphabetical
    order: "remove zip from security_tlds" answered `getSecurityTLDs`.
    """
    threshold = max(1, math.ceil(len(by_tool) * _SHARED_WORD_SHARE))
    return {word for word, count in _word_counts(by_tool).items() if count > threshold}


def _shared_word_sets(names: dict[str, set[str]], vocabulary: dict[str, set[str]]) -> tuple[set[str], set[str]]:
    """The words that say nothing about which tool is meant, per side of the comparison.

    Two sides are discounted separately on purpose. A word carried by much of the
    catalog's *prose* ("domain", "settings", "profile") describes what tools talk
    about, not what they do, so it cancels on both sides — unless exactly one tool
    carries it in its NAME, which is a signal no vocabulary can override: `clear`
    belongs to one name here (clearLogs), and a caller writing "clear the logs"
    means that tool whatever the rest of the catalog's prose says.

    The exception on the name side is the leading word. Every ``operationId`` in this
    document is verb-first, so within a family of tools over one object the verb is
    the only difference the names carry: ``addToDenylist`` and ``updateDenylistEntry``
    share "denylist", and only "add"/"update" says which job the caller asked for. The
    verbs are numerous enough to be "shared" by the share rule, and discounting them
    was what made "add entry to denylist" answer the update tool.
    """
    vocab_shared = _shared_words(vocabulary)
    unique_to_one_name = {word for word, count in _word_counts(names).items() if count == 1}
    leading = {_leading_word(name) for name in names}
    name_shared = (_shared_words(names) | (vocab_shared - unique_to_one_name)) - leading
    return name_shared, vocab_shared


def _generic_leading_words(names: dict[str, set[str]]) -> set[str]:
    """Leading words that lead more than one name - verbs, not identities.

    A leading word unique to one name (`doh` in dohLookup, `plot` in
    plotAnalytics) IS that tool's word, and a query saying it names the tool.
    A word leading a dozen names (`get`, `update`, `delete`) says what to do,
    not which tool, so it carries weight only beside a second word the tool
    itself matches - otherwise "get rewrites" reaches getPrivacySettings on
    `get` alone and outranks listRewrites, measured live.
    """
    counts = Counter(_leading_word(name) for name in names)
    return {word for word, count in counts.items() if count > 1}


@dataclass(frozen=True)
class CatalogWords:
    """One catalog's word structures, computed once and reused on every query.

    The catalog is registered at startup and static while the server runs, so
    every structure here is a constant of its tool NAMES; the memos on the
    search transform and the call-shape middleware key on the sorted names,
    and a catalog under a different set of names rebuilds them. FastMCP's
    own content hash still detects re-registered descriptions for the BM25
    index; these memos deliberately key on names only, because names are
    what these structures are keyed by. Passed as one value through the
    ranking chain so interchangeable word sets cannot swap positions.

    ``names`` holds only the words each tool's name actually spells, so exact
    word-set name resolution (``profile/get`` -> ``getProfile``) is unaffected
    by ranking boosts. ``boosts`` holds the ranking-only words, and
    ``scoring_names`` their union for shared-word discounting and named-tool
    rescue.
    """

    names: dict[str, set[str]]
    boosts: dict[str, set[str]]
    scoring_names: dict[str, set[str]]
    vocabulary: dict[str, set[str]]
    leading: dict[str, str]
    generic_verbs: frozenset[str]
    scope: set[str]
    raw_names: set[str]
    name_shared: set[str]
    vocab_shared: set[str]
    flat_names: dict[str, str] = field(default_factory=dict)
    flat_lookup: dict[str, str] = field(default_factory=dict)
    max_name_words: int = 0


def _scoring_names(names: dict[str, set[str]], boosts: dict[str, set[str]]) -> dict[str, set[str]]:
    """The pure name words and ranking boosts together, for scoring and rescue."""
    return {name: words | boosts.get(name, set()) for name, words in names.items()}


def _catalog_words_for(tools: Sequence[Tool]) -> CatalogWords:
    names = _name_words(tools)
    boosts = _boost_words(tools)
    scoring_names = _scoring_names(names, boosts)
    vocabulary = _vocabulary_words(tools)
    name_shared, vocab_shared = _shared_word_sets(scoring_names, vocabulary)
    flat_names = {tool.name: _flat_key(tool.name) for tool in tools}
    return CatalogWords(
        names=names,
        boosts=boosts,
        scoring_names=scoring_names,
        vocabulary=vocabulary,
        leading={name: _leading_word(name) for name in names},
        generic_verbs=frozenset(_generic_leading_words(scoring_names)),
        scope=_scope_words(tools),
        raw_names=_catalog_name_words(tools),
        name_shared=name_shared,
        vocab_shared=vocab_shared,
        flat_names=flat_names,
        flat_lookup={flat: name for name, flat in flat_names.items()},
        max_name_words=max((len(_WORD_SPLIT.split(name)) for name in flat_names), default=0),
    )


def _matches_beyond_verb(
    query_words: set[str],
    name_words: set[str] | None,
    vocabulary_words: set[str] | None,
    leading_word: str,
    catalog: CatalogWords,
) -> bool:
    """Whether the query reaches a tool on an INFORMATIVE word that is not its verb.

    The second word must single the tool out, not just describe every tool:
    "get profile" rides on `profile`, a word every tool's contract carries, and
    says nothing about which tool the caller wants - that is the scope-word rule
    again, so a shared word does not open the gate. A word in the tool's name or
    accepted values that the rest of the catalog does not carry ("privacy" for
    the privacy tools' updater, "performance" for updatePerformanceSettings) is
    the query naming a subject.
    """
    informative = ((name_words or set()) - catalog.name_shared) | ((vocabulary_words or set()) - catalog.vocab_shared)
    return bool((query_words - {leading_word}) & informative)


def _verb_counts(
    query_words: set[str],
    name_words: set[str] | None,
    vocabulary_words: set[str] | None,
    leading_word: str,
    catalog: CatalogWords,
) -> bool:
    """Whether a name's leading word carries weight for this query."""
    if leading_word not in catalog.generic_verbs:
        return True
    return _matches_beyond_verb(query_words, name_words, vocabulary_words, leading_word, catalog)


def _discounted_hits(query_words: set[str], words: set[str] | None, shared: set[str]) -> set[str]:
    """The caller's words this side carries, minus the words too shared to single it out."""
    return query_words & (words - shared) if words else set()


def _words_score(
    query_words: set[str],
    name_words: set[str] | None,
    vocabulary_words: set[str] | None,
    leading_word: str,
    catalog: CatalogWords,
    boost_words: set[str] | None = None,
) -> int:
    """How much of the caller's wording one tool's own words account for.

    A name counts twice a vocabulary or boost word, because a name is what the
    tool is for while prose and ranking boosts are supporting signals. A boost
    counts once, and never doubles a name or vocabulary hit, so a folded section
    boost ("dashboard reasons") lifts ``overviewDashboard`` without tying or
    outranking the dedicated analytics endpoint on a raw query ("analytics
    reasons"). The name's leading word counts once more again: it is the verb,
    and the verb is the only thing two tools over the same object differ on, so
    "add entry to denylist" has to answer ``addToDenylist`` rather than
    ``updateDenylistEntry`` on the strength of the word "add". A verb generic to
    the catalog (`get`, `update`) earns that weight - its name hit and its bonus
    - only when an informative second word also reaches the tool; a query of
    verb plus shared scope word ("update profile") says what to do and where,
    not to what, and must not lift every ``update*`` tool at once.
    """
    name_hits = _discounted_hits(query_words, name_words, catalog.name_shared)
    vocab_hits = _discounted_hits(query_words, vocabulary_words, catalog.vocab_shared)
    boost_hits = _discounted_hits(query_words, boost_words, catalog.name_shared) - name_hits - vocab_hits
    effective_name = (name_words or set()) | (boost_words or set())
    verb_hit = leading_word in query_words
    gate = _verb_counts(query_words, effective_name, vocabulary_words, leading_word, catalog)
    if verb_hit and not gate:
        name_hits -= {leading_word}
        verb_hit = False
    return len(name_hits) * 2 + len(boost_hits) + int(verb_hit) + len(vocab_hits)


def _tool_named_by(
    query_words: set[str],
    name_words: set[str],
    vocabulary_words: set[str] | None,
    leading_word: str,
    catalog: CatalogWords,
) -> bool:
    """Whether the caller's own words name this tool (see named_tools)."""
    if (query_words & name_words) - {leading_word}:
        return True
    verb_match = leading_word in query_words and leading_word in name_words
    return verb_match and _verb_counts(query_words, name_words, vocabulary_words, leading_word, catalog)


def _query_segments(query: str) -> list[str]:
    """Casefolded runs of the query broken only on EXPLICIT separators.

    Whitespace, ``_`` and punctuation end a word; a camelCase transition does
    not. The difference is the whole of the exact-name rule: ``clearLogs`` and
    ``clear logs`` are spellings of a name, while ``clearLogsBackup`` is one
    identifier that happens to contain one, and granting it the exemption let
    a fragment outrank the tool the caller actually named.
    """
    return [raw.casefold() for raw in _EXPLICIT_SPLIT.split(query) if raw]


def _exact_name_at(
    segments: Sequence[str], start: int, max_span: int, flat_lookup: Mapping[str, str]
) -> tuple[str | None, int]:
    """The longest full tool name spelled by whole segments at ``segments[start]``."""
    for end in range(min(len(segments), start + max_span), start, -1):
        name = flat_lookup.get("".join(segments[start:end]))
        if name is not None:
            return name, end
    return None, start + 1


def exact_named_tools(query: str, flat_lookup: Mapping[str, str], max_span: int) -> set[str]:
    """Tools whose own full name the caller spelled in the query.

    A match is a complete identifier or a complete run of explicitly separated
    name words: case and explicit separators do not distinguish a name from
    its spelling (camelCase, snake_case and space-separated forms all match),
    but a name buried inside a longer identifier does not. The longest match at
    each position consumes its segments so ``getAnalyticsIPsSeries`` does not
    also claim ``getAnalyticsIPs``. Matching runs on the caller's raw query so
    a trailing scope identifier (``getProfile 87c444``) cannot strip the name.
    Word-overlap and embedded matches stay with ``named_tools``, which is
    ranked and budgeted normally.
    """
    segments = _query_segments(query)
    found: set[str] = set()
    index = 0
    while index < len(segments):
        name, index = _exact_name_at(segments, index, max_span, flat_lookup)
        if name is not None:
            found.add(name)
    return found


def named_tools(query_words: set[str], catalog: CatalogWords) -> set[str]:
    """Tools the caller's own words reach by name, with the generic-verb gate.

    Inclusion rides on the UNDISCOUNTED name overlap minus the leading verb:
    a tool the caller worded, even with a catalog-shared word ("profile" in
    deleteProfile), is never left out of the answer. A tool reached ONLY by a
    verb generic to the catalog is, unless an informative second word also
    reaches it - that verb reaches a dozen tools at once, and it used to drag
    every ``get*`` tool into the answer for "get rewrites" while listRewrites,
    the tool the query actually named, fought for its place.
    """
    return {
        name
        for name, name_words in catalog.scoring_names.items()
        if _tool_named_by(
            query_words,
            name_words,
            catalog.vocabulary.get(name),
            catalog.leading.get(name, ""),
            catalog,
        )
    }


def _word_scorer(query_words: set[str], catalog: CatalogWords) -> Callable[[str], int]:
    """A scorer for how much of the query each tool's own words account for.

    Binds the catalog-wide word structures once, so ranking callers score by
    tool name alone.
    """
    return lambda name: _words_score(
        query_words,
        catalog.names.get(name),
        catalog.vocabulary.get(name),
        catalog.leading.get(name, ""),
        catalog,
        catalog.boosts.get(name),
    )


def rank_by_name_overlap(
    tools: Sequence[Tool],
    query: str,
    catalog: CatalogWords | None = None,
    query_words: set[str] | None = None,
) -> list[Tool]:
    """Order matched tools by how much of the query their own words account for.

    BM25 ranks by prose similarity, so a long description can outrank the tool whose
    name is literally what the caller asked for: "generate analytics plot" put the
    analytics query tools above ``plotAnalytics``, and "delete profile" put four other
    tools above ``deleteProfile``. Ties keep the underlying ranking.

    A word much of the catalog carries is not counted, and a name counts for more than
    a parameter or an accepted value; see :func:`_shared_word_sets` for which words
    those are, and for the verb-first exception that keeps a family of tools over one
    object sortable by what the caller asked to *do* to it.

    A tie on the weighted score breaks on the UNDISCOUNTED name overlap - how many
    of the caller's words the tool's name simply contains - before falling through
    to the underlying rank: the shared-word discount made "delete profile" score
    equal for deleteProfile and deleteRewrite (both match on the verb "delete",
    "profile" is discounted), and only the raw name overlap says the caller also
    spelled deleteProfile itself. Pass `catalog` to reuse the memoized catalog
    word structures instead of rebuilding them on every query, and
    `query_words` to reuse the caller's already-folded query words instead of
    folding the same query again.
    """
    if catalog is None:
        catalog = _catalog_words_for(tools)
    if query_words is None:
        query_words = comparable_words(query)
    if not query_words:
        return list(tools)
    scorer = _word_scorer(query_words, catalog)

    def _key(pair: tuple[int, Tool]) -> tuple[int, int, int]:
        index, tool = pair
        raw_overlap = len(query_words & catalog.names.get(tool.name, set()))
        return (-scorer(tool.name), -raw_overlap, index)

    indexed = sorted(enumerate(tools), key=_key)
    return [tool for _, tool in indexed]


class CatalogWordMemos:
    """The two-level word memo shared by the disclosure paths.

    ``by_order`` is the hot-path key: the catalog's tool names in the order
    they arrived, built without a sort on every call. ``by_names`` is the
    canonical store, keyed on the sorted names, so orderings of one catalog
    share one build. A holder (the transform instance, the middleware
    instance) owns one of these; the tables are not module state.
    """

    def __init__(self) -> None:
        self.by_order: dict[tuple[str, ...], CatalogWords] = {}
        self.by_names: dict[tuple[str, ...], CatalogWords] = {}


def catalog_words_memo(memos: CatalogWordMemos, tools: Sequence[Tool]) -> CatalogWords:
    """One catalog's word structures, shared by the search and call-shape paths.

    The transform's query ranking and the middleware's unknown-name matching
    and suggestions all read the same constants of a static catalog, and
    building them costs ~1.9 ms at the shipped 81-tool catalog - far more than
    the key that finds them. The ordered-names tuple is the hot-path key:
    built without a sort, it still changes exactly when the effective
    catalog's names change. The sorted-names store it falls back to keeps one
    memo shared across orderings of the same catalog, so only a name-set
    never seen pays the sort and the build.
    """
    order_key = tuple(tool.name for tool in tools)
    memo = memos.by_order.get(order_key)
    if memo is not None:
        return memo
    key = tuple(sorted(order_key))
    memo = memos.by_names.get(key)
    if memo is None:
        memo = _catalog_words_for(tools)
        memos.by_names[key] = memo
    memos.by_order[order_key] = memo
    return memo


# Compatibility aliases for tool_search_shape's private imports.
_words = comparable_words
_catalog_words_memo = catalog_words_memo
_CatalogWords = CatalogWords
_CatalogWordMemos = CatalogWordMemos
