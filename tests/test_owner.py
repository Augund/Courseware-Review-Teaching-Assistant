"""Phase 2 · Owner initialization and Owner Key tests.

Run: python -m tests.test_owner

Coverage: first-time initialization, Owner Key hash storage, Key verification, wrong Key, Key rotation.
"""

from __future__ import annotations

import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from auth import owner_manager  # noqa: E402
from auth.tokens import (  # noqa: E402
    generate_owner_key,
    hash_token,
    looks_like_owner_key,
    mask_secret,
)
from config.settings import get_settings  # noqa: E402
from tests.harness import Harness, cleanup_owner, require_stage2_schema  # noqa: E402


def main() -> int:
    h = Harness("Phase 2 · Owner initialization and Owner Key")
    settings = get_settings()
    settings.assert_ready()

    if not require_stage2_schema():
        return 2

    created_owners: list[str] = []
    owner_id: str | None = None
    owner_key: str | None = None

    try:
        # ------------------------------------------------------------------
        h.section("[1/5] First-time initialization")
        existing = owner_manager.count_owners()
        print(f"       Current owners count: {existing}")

        if existing == 0:
            bootstrap_key = settings.auth_bootstrap_key or None
            result = h.check(
                "bootstrap_owner() creates an Owner on an empty database",
                lambda: owner_manager.bootstrap_owner(bootstrap_key),
            )
            if result:
                owner_id = result["owner"]["owner_id"]
                owner_key = result["owner_key"]
                created_owners.append(owner_id)
                h.assert_that(
                    "Returned owner_id is in UUID form",
                    lambda: _assert_uuid(owner_id),
                )
                h.assert_that(
                    "Returned Owner Key format is valid (ok_ prefix)",
                    lambda: _assert_true(looks_like_owner_key(owner_key)),
                )
                again = h.check(
                    "Calling bootstrap_owner() again does not create duplicates",
                    lambda: owner_manager.bootstrap_owner(bootstrap_key),
                )
                h.assert_that("Second call returns None", lambda: _assert_none(again))
        else:
            h.skip(
                "bootstrap_owner() first-time initialization",
                f"Database already has {existing} owner(s) (possibly your real data); skipping to avoid impact",
            )
            pair = h.check("Create a test Owner directly", lambda: owner_manager.create_owner())
            if pair:
                owner, owner_key = pair
                owner_id = owner["owner_id"]
                created_owners.append(owner_id)

        if not owner_id or not owner_key:
            return h.summary()

        # ------------------------------------------------------------------
        h.section("[2/5] Database stores only hashes")
        row = h.check("Read owners row", lambda: owner_manager.get_owner(owner_id))
        if row is not None:
            h.assert_that(
                "owner_key_hash is 64 hex characters",
                lambda: _assert_hash_len(row.get("owner_key_hash")),
            )
            h.assert_that(
                "No plaintext Owner Key exists in the database",
                lambda: _assert_true(row.get("owner_key_hash") != owner_key),
            )
            h.assert_that(
                "owner_key_hash == sha256(plaintext)",
                lambda: _assert_equal(row.get("owner_key_hash"), hash_token(owner_key)),
            )
            print(f"       Key fingerprint: {mask_secret(owner_key)}")

        # ------------------------------------------------------------------
        h.section("[3/5] Owner Key verification")
        found = h.check(
            "Correct Key locates the same owner",
            lambda: owner_manager.verify_owner_key(owner_key),
        )
        if found is not None:
            h.assert_that(
                "Returned owner_id matches", lambda: _assert_equal(found["owner_id"], owner_id)
            )

        h.assert_that(
            "Wrong Key returns None",
            lambda: _assert_none(owner_manager.verify_owner_key(generate_owner_key())),
        )
        h.assert_that(
            "Malformed Key returns None",
            lambda: _assert_none(owner_manager.verify_owner_key("not-a-key")),
        )
        h.assert_that(
            "Empty Key returns None",
            lambda: _assert_none(owner_manager.verify_owner_key("")),
        )

        # ------------------------------------------------------------------
        h.section("[4/5] Owner Key rotation")
        old_key = owner_key
        new_key = h.check("rotate_owner_key() generates a new Key", lambda: owner_manager.rotate_owner_key(owner_id))
        if new_key:
            h.assert_that("New Key differs from old Key", lambda: _assert_true(new_key != old_key))
            h.assert_that("New Key format is valid", lambda: _assert_true(looks_like_owner_key(new_key)))
            h.assert_that(
                "Old Key is invalidated immediately",
                lambda: _assert_none(owner_manager.verify_owner_key(old_key)),
            )
            h.assert_that(
                "New Key works",
                lambda: _assert_true(owner_manager.verify_owner_key(new_key) is not None),
            )
            owner_key = new_key

    finally:
        # ------------------------------------------------------------------
        h.section("[5/5] Cleanup")
        h.check("Delete test Owner", lambda: _cleanup(created_owners))

    return h.summary()


# ---------------------------------------------------------------------------
# Assertion helpers
# ---------------------------------------------------------------------------
def _assert_true(value: object) -> None:
    assert bool(value), f"Expected True, got {value!r}"


def _assert_none(value: object) -> None:
    assert value is None, f"Expected None, got {value!r}"


def _assert_equal(actual: object, expected: object) -> None:
    assert actual == expected, f"Expected {expected!r}, got {actual!r}"


def _assert_uuid(value: str) -> None:
    import uuid

    uuid.UUID(str(value))


def _assert_hash_len(value: object) -> None:
    text = str(value or "")
    assert len(text) == 64, f"Hash length should be 64, got {len(text)}"
    assert all(c in "0123456789abcdef" for c in text), "Hash must be hexadecimal"


def _cleanup(owner_ids: list[str]) -> None:
    for owner_id in owner_ids:
        cleanup_owner(owner_id)
        assert owner_manager.get_owner(owner_id) is None, "owner was not cleaned up"


if __name__ == "__main__":
    sys.exit(main())
