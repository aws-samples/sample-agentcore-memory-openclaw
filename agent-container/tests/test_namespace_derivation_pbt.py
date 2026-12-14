"""Property-based tests for per-user memory namespace derivation.

Property: namespace derivation is a unique mapping from user id to namespace.

Exercises the pure :func:`gp_agent.memory.derive_long_term_namespace` function that the
runtime uses to scope every retrieval/persistence call to
the authenticated user (design "Testability"; Req 6.1, 6.2). The properties
below pin down the guarantees the design makes about the derived namespace:

1. Determinism — each unique ``user_id`` maps to exactly one namespace path
   (the function is a well-defined mapping).
2. Injectivity — no two distinct ``user_id`` values produce the same namespace,
   so a query scoped to user A's namespace can never collide with user B's.
3. Pattern — the namespace always matches ``user/{user_id}/memory`` with
   the user id embedded verbatim as the sole variable segment.

Validates: Requirements 6.1, 6.2
"""

from __future__ import annotations

from hypothesis import given, settings
from hypothesis import strategies as st

from gp_agent.memory import (
    MEMORY_SEGMENT,
    NAMESPACE_ROOT,
    user_id_from_namespace,
    derive_long_term_namespace,
)

# Minimum 100 iterations per the design's PBT configuration.
PBT_SETTINGS = settings(max_examples=200)

# The namespace convention embeds the user id
# as a single "/"-delimited path segment, so a well-formed user id never
# contains "/". We model that input space: realistic numeric ids plus arbitrary
# non-"/" text to stress the derivation beyond the happy path.
_NUMERIC_USER_IDS = st.integers(
    min_value=-1_000_000_000_000, max_value=1_000_000_000_000
).map(str)
_TEXT_USER_IDS = st.text(
    alphabet=st.characters(blacklist_characters="/"), min_size=1, max_size=40
)
_USER_IDS = st.one_of(_NUMERIC_USER_IDS, _TEXT_USER_IDS)


@given(user_id=_USER_IDS)
@PBT_SETTINGS
def test_namespace_derivation_is_deterministic(user_id):
    """Property 3a: a user id always maps to exactly one namespace.

    Calling the derivation twice on the same input yields identical output, so
    the mapping is a well-defined function (Req 6.2 "consistent mapping").

    Validates: Requirement 6.2
    """
    assert derive_long_term_namespace(user_id) == derive_long_term_namespace(user_id)


@given(user_id=_USER_IDS)
@PBT_SETTINGS
def test_namespace_matches_pattern(user_id):
    """Property 3c: the namespace always matches ``user/{user_id}/memory``.

    The root and trailing segments are constant and the user id appears verbatim
    as the single variable middle segment.

    Validates: Requirement 6.1
    """
    namespace = derive_long_term_namespace(user_id)

    assert namespace == f"{NAMESPACE_ROOT}/{user_id}/{MEMORY_SEGMENT}"

    parts = namespace.split("/")
    assert parts[0] == NAMESPACE_ROOT
    assert parts[-1] == MEMORY_SEGMENT
    # For a well-formed (no-"/") user id there are exactly three segments and the
    # middle one is the user id itself.
    assert parts[1:-1] == [user_id]
    assert user_id_from_namespace(namespace) == user_id


@given(user_id_a=_USER_IDS, user_id_b=_USER_IDS)
@PBT_SETTINGS
def test_distinct_user_ids_produce_distinct_namespaces(user_id_a, user_id_b):
    """Property 3b: distinct user ids never share a namespace (injectivity).

    This is the isolation guarantee — user A's namespace can never equal user
    B's, so retrieval scoped to one user cannot surface another's records.

    Validates: Requirement 6.2
    """
    namespace_a = derive_long_term_namespace(user_id_a)
    namespace_b = derive_long_term_namespace(user_id_b)

    if user_id_a == user_id_b:
        assert namespace_a == namespace_b
    else:
        assert namespace_a != namespace_b


@given(user_ids=st.lists(_USER_IDS, min_size=0, max_size=50))
@PBT_SETTINGS
def test_no_collisions_across_a_population_of_user_ids(user_ids):
    """Property 3b (set form): the mapping is injective over any population.

    The number of distinct namespaces equals the number of distinct user ids —
    equivalently, the derivation introduces no collisions.

    Validates: Requirement 6.2
    """
    namespaces = {derive_long_term_namespace(cid) for cid in user_ids}
    assert len(namespaces) == len(set(user_ids))
