"""File-based CI cache pollution sample (the new tracing feature demo).

Story
-----
A small billing feature trusts a JSON cache file under ``cache/ci_cache.json``
in the working directory.  In CI the cache is supposed to start empty, but
earlier test steps and even a test fixture leave stale bytes behind:

* ``test_fc_01_cache_miss_writes_clean`` runs on a fresh workdir: the cache
  is absent, so it writes a *clean* cache with ``accounts = 0``;
* ``test_fc_02_legacy_step_leaves_stale_account`` simulates an older CI step
  that cached one account and never cleans up (``accounts = 1``);
* ``TestFixtureSeededCache.test_fc_03_fixture_seeds_stale_cache`` has a
  ``setUp`` fixture that overwrites the cache with a seed payload
  (``accounts = 2``) and deliberately does not remove it afterwards -- this
  is the classic "a fixture left the stale file" case;
* ``test_fc_04_deletes_cache`` is an optional cleanup demonstration: it
  deletes the file, which makes the target pass again;
* the target ``test_fc_05_target_reads_ci_cache`` expects the fresh CI cache
  to report zero accounts and fails on the stable assertion below whenever a
  stale payload survives.

Recommended job settings (the index page has a one-click loader):

* prefix order: fc_01 -> fc_02 -> fc_03
* target:       test_fc_05_target_reads_ci_cache
* watch file:   cache/ci_cache.json
* body budget:  e.g. 65536 bytes (lower values such as 12 demonstrate the
  "digest only, body not saved" rule)

Every read/write goes through :mod:`tests.filecache` against the same relative
path, so the checkpoint timeline shows exactly which execution span changed
the file and lets you download the body as it existed at each checkpoint.
"""
import unittest

from . import filecache


class TestCacheLifecycle(unittest.TestCase):
    """Cases that create and then pollute the cache through normal test code."""

    def test_fc_01_cache_miss_writes_clean(self):
        """fresh workdir: cache missing -> write the clean empty-account cache"""
        self.assertIsNone(filecache.load_cache())
        filecache.save_cache({
            "schema": 1,
            "accounts": 0,
            "source": "fresh-run",
        })
        cache = filecache.load_cache()
        self.assertIsNotNone(cache)
        self.assertEqual(cache["accounts"], 0)

    def test_fc_02_legacy_step_leaves_stale_account(self):
        """an older CI step caches one account and leaves the file behind"""
        filecache.save_cache({
            "schema": 1,
            "accounts": 1,
            "source": "legacy-ci-step",
        })
        cache = filecache.load_cache()
        self.assertEqual(cache["source"], "legacy-ci-step")
        self.assertEqual(cache["accounts"], 1)


class TestFixtureSeededCache(unittest.TestCase):
    """Demonstrates pollution performed inside a ``setUp`` fixture."""

    def setUp(self):
        # Fixture seeds a deterministic cache for every test in this class.
        # It intentionally has no matching tearDown cleanup, so the seeded
        # file leaks into whatever runs after this class in the same process.
        filecache.save_cache({
            "schema": 1,
            "accounts": 2,
            "source": "fixture-seed",
        })

    def test_fc_03_fixture_seeds_stale_cache(self):
        """the fixture-produced cache is visible inside the test body"""
        cache = filecache.load_cache()
        self.assertEqual(cache["source"], "fixture-seed")
        self.assertEqual(cache["accounts"], 2)


class TestCacheCleanup(unittest.TestCase):
    """Optional experiment: a case that removes the watched file."""

    def test_fc_04_deletes_cache(self):
        """cleanup step deletes the cache; the next target then sees a miss"""
        filecache.save_cache({"schema": 1, "accounts": 9, "source": "about-to-delete"})
        self.assertTrue(filecache.cache_path().is_file())
        filecache.delete_cache()
        self.assertFalse(filecache.cache_path().exists())
        self.assertIsNone(filecache.load_cache())


class TestBillingFromCache(unittest.TestCase):
    """Target: billing must treat the CI cache as a fresh zero-account cache."""

    def test_fc_05_target_reads_ci_cache(self):
        """target reads the cache and asserts there are no stale accounts"""
        cache = filecache.load_cache()
        account_count = 0 if cache is None else int(cache["accounts"])

        # --- original failing assertion (line kept stable for fingerprints) ---
        self.assertEqual(
            account_count, 0,
            "CI cache must not contain stale accounts left by earlier steps",
        )


if __name__ == "__main__":
    unittest.main()
