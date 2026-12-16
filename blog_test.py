import unittest
from datetime import datetime, timedelta, timezone
from typing import cast
from unittest import mock

import blog
from blog import full_index_name, parse_date
from fakes import FakeOpenSearch, fake_client


class EngineDown(Exception):
    """Stands in for an OpenSearch that is not answering."""


class TestFullIndexName(unittest.TestCase):
    def test_name_carries_a_timestamp(self) -> None:
        dt = datetime(2026, 8, 20, 8, 51, 12)

        self.assertEqual(full_index_name(dt), "blog-2026-08-20-08-51-12")

    def test_name_matches_the_pattern_pruning_is_scoped_to(self) -> None:
        # the two must agree, or pruning silently stops collecting leftovers
        import re

        name = full_index_name(datetime(2026, 8, 20, 8, 51, 12))
        pattern = rf"{blog.INDEX_NAME_PREFIX}-{blog.INDEX_SUFFIX_PATTERN}"

        self.assertIsNotNone(re.fullmatch(pattern, name))


class TestParseDate(unittest.TestCase):
    def test_fine_and_coarse_formats(self) -> None:
        self.assertEqual(
            parse_date("2026-08-20T08:51:12.123Z").replace(tzinfo=None),
            datetime(2026, 8, 20, 8, 51, 12, 123000),
        )
        self.assertEqual(
            parse_date("2026-08-20T08:51:12Z").replace(tzinfo=None),
            datetime(2026, 8, 20, 8, 51, 12),
        )


class TestPruneIncompleteIndices(unittest.TestCase):
    def setUp(self) -> None:
        self.new = "blog-2026-09-04-08-51-19"
        self.live = "blog-2026-09-03-08-51-01"
        self.orphan = "blog-2026-08-20-08-51-12"

    def test_unaliased_index_is_deleted(self) -> None:
        es, indices = fake_client(
            indices=[self.live, self.orphan], aliases={"blog": [self.live]}
        )

        blog.prune_incomplete_indices(es, keep=self.new)

        self.assertEqual(indices.deleted, [self.orphan])

    def test_live_and_kept_indices_survive(self) -> None:
        es, indices = fake_client(
            indices=[self.new, self.live], aliases={"blog": [self.live]}
        )

        blog.prune_incomplete_indices(es, keep=self.new)

        self.assertEqual(indices.deleted, [])

    def test_other_index_sets_survive(self) -> None:
        es, indices = fake_client(indices=[f"docs-{'a' * 40}"])

        blog.prune_incomplete_indices(es, keep=self.new)

        self.assertEqual(indices.deleted, [])


class TestSetIndexAlias(unittest.TestCase):
    def test_alias_moves_and_predecessor_is_deleted(self) -> None:
        es, indices = fake_client(
            indices=["blog-2026-09-04-08-51-19", "blog-2026-09-03-08-51-01"],
            aliases={"blog": ["blog-2026-09-03-08-51-01"]},
        )

        blog.set_index_alias(es, "blog-2026-09-04-08-51-19")

        self.assertEqual(indices.aliases["blog"], ["blog-2026-09-04-08-51-19"])
        self.assertEqual(indices.deleted, ["blog-2026-09-03-08-51-01"])

    def test_first_run_adds_the_alias(self) -> None:
        es, indices = fake_client(indices=["blog-2026-09-04-08-51-19"])

        blog.set_index_alias(es, "blog-2026-09-04-08-51-19")

        self.assertEqual(indices.aliases["blog"], ["blog-2026-09-04-08-51-19"])
        self.assertEqual(indices.deleted, [])


@mock.patch.object(blog, "HUBSPOT_ACCESS_TOKEN", "token")
@mock.patch.object(blog, "OPENSEARCH_ENDPOINT", "http://opensearch:9200")
@mock.patch.object(blog, "sleep", lambda _seconds: None)
class TestRun(unittest.TestCase):
    """
    run() end to end against the fake client, which is where the leftover
    behaviour actually lives.
    """

    def setUp(self) -> None:
        self.orphan = "blog-2026-08-20-08-51-12"
        self.live = "blog-2026-09-03-08-51-01"
        self.es, self.indices = fake_client(
            indices=[self.live, self.orphan], aliases={"blog": [self.live]}
        )
        patcher = mock.patch.object(blog, "OpenSearch", return_value=self.es)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _post(self, id: str) -> dict:
        return {
            "id": id,
            "state": "PUBLISHED",
            "url": f"https://www.giantswarm.io/blog/{id}",
            "created": "2026-09-04T08:00:00Z",
            "htmlTitle": f"<h1>Post {id}</h1>",
            "postBody": "<p>Body</p>",
            "featuredImage": "https://example.com/i.png",
        }

    def test_successful_run_prunes_switches_and_retires(self) -> None:
        with mock.patch.object(
            blog, "get_blog_posts", return_value=iter([self._post("1")])
        ):
            blog.run()

        # the orphan is collected, the new index takes the alias, the previous
        # one is retired, and nothing unaliased is left behind
        self.assertIn(self.orphan, self.indices.deleted)
        self.assertIn(self.live, self.indices.deleted)
        aliased = self.indices.aliases["blog"]
        self.assertEqual(len(aliased), 1)
        self.assertEqual(set(self.indices.indices), set(aliased))

    def test_run_without_posts_leaves_no_empty_index(self) -> None:
        with mock.patch.object(blog, "get_blog_posts", return_value=iter([])):
            blog.run()

        # the previous index stays in service and the empty one is not kept
        self.assertEqual(self.indices.aliases["blog"], [self.live])
        self.assertEqual(set(self.indices.indices), {self.live})

    def _interrupt(self) -> str:
        """Run and blow up mid-index; returns the leftover index name."""

        class Boom(Exception):
            pass

        with mock.patch.object(blog, "get_blog_posts", side_effect=Boom):
            with self.assertRaises(Boom):
                blog.run()

        # the alias never moved, so search is unaffected
        self.assertEqual(self.indices.aliases["blog"], [self.live])
        leftovers = [
            i for i in self.indices.indices if i not in (self.live, self.orphan)
        ]
        self.assertEqual(len(leftovers), 1)
        return leftovers[0]

    def _age(self, index_name: str) -> None:
        """Make an index old enough that no run could still be filling it."""
        self.indices.created[index_name] = datetime.now(timezone.utc) - timedelta(
            days=1
        )

    def _index_one_post(self) -> None:
        with mock.patch.object(
            blog, "get_blog_posts", return_value=iter([self._post("1")])
        ):
            blog.run()

    def test_a_leftover_still_in_flight_is_left_alone(self) -> None:
        # an overlapping run must not delete the index the first run is filling:
        # that run would keep writing, OpenSearch would recreate it by
        # auto-create with dynamic mappings, and it would then take the alias
        names = iter(["blog-2026-09-04-08-51-19", "blog-2026-09-05-08-51-22"])
        with mock.patch.object(blog, "full_index_name", lambda _dt: next(names)):
            leftover = self._interrupt()
            self._index_one_post()

        self.assertNotIn(leftover, self.indices.deleted)
        self.assertIn(leftover, self.indices.indices)

    def test_interrupted_run_leaves_a_leftover_a_later_run_collects(self) -> None:
        names = iter(["blog-2026-09-04-08-51-19", "blog-2026-09-05-08-51-22"])
        with mock.patch.object(blog, "full_index_name", lambda _dt: next(names)):
            leftover = self._interrupt()
            self._age(leftover)
            self._index_one_post()

        self.assertIn(leftover, self.indices.deleted)
        self.assertEqual(len(self.indices.aliases["blog"]), 1)
        self.assertEqual(set(self.indices.indices), set(self.indices.aliases["blog"]))

    def test_leftover_under_the_same_name_is_replaced_once_it_is_old(self) -> None:
        # two runs in the same second produce the same index name, which pruning
        # spares because it is the name the second run is about to use
        with mock.patch.object(
            blog, "full_index_name", lambda _dt: "blog-2026-09-04-08-51-19"
        ):
            leftover = self._interrupt()
            self._age(leftover)
            self._index_one_post()

        self.assertIn(leftover, self.indices.deleted)
        self.assertEqual(self.indices.aliases["blog"], ["blog-2026-09-04-08-51-19"])
        self.assertEqual(set(self.indices.indices), {"blog-2026-09-04-08-51-19"})

    def test_same_name_index_still_in_flight_is_left_alone(self) -> None:
        with mock.patch.object(
            blog, "full_index_name", lambda _dt: "blog-2026-09-04-08-51-19"
        ):
            leftover = self._interrupt()
            self._index_one_post()

        self.assertNotIn(leftover, self.indices.deleted)
        self.assertEqual(self.indices.aliases["blog"], [self.live])

    def test_complete_index_under_the_same_name_is_not_recreated(self) -> None:
        # a run that finished in this same second already holds the alias;
        # create_index would raise resource_already_exists_exception
        with mock.patch.object(
            blog, "full_index_name", lambda _dt: "blog-2026-09-04-08-51-19"
        ):
            self._index_one_post()
            live = self.indices.aliases["blog"][:]

            self._index_one_post()

        self.assertEqual(self.indices.aliases["blog"], live)
        self.assertEqual(live, ["blog-2026-09-04-08-51-19"])

    def _broken_post(self, id: str) -> dict:
        post = self._post(id)
        del post["postBody"]
        return post

    def test_a_post_that_cannot_be_parsed_is_skipped(self) -> None:
        posts = [self._post(str(i)) for i in range(10)] + [self._broken_post("broken")]

        with mock.patch.object(blog, "get_blog_posts", return_value=iter(posts)):
            blog.run()

        # the alias moved, and the ten posts that parsed are in the new index
        self.assertNotEqual(self.indices.aliases["blog"], [self.live])
        self.assertEqual(len(cast(FakeOpenSearch, self.es).documents), 10)

    def test_too_many_skipped_posts_fail_the_run(self) -> None:
        posts = [self._post("1"), self._broken_post("a"), self._broken_post("b")]

        with mock.patch.object(blog, "get_blog_posts", return_value=iter(posts)):
            with self.assertRaises(SystemExit) as caught:
                blog.run()

        self.assertEqual(caught.exception.code, 1)
        self.assertEqual(self.indices.aliases["blog"], [self.live])

    def test_an_opensearch_failure_leaves_the_alias_where_it_is(self) -> None:
        es, indices = fake_client(
            indices=[self.live],
            aliases={"blog": [self.live]},
            index_error=EngineDown("connection refused"),
        )

        with (
            mock.patch.object(blog, "OpenSearch", return_value=es),
            mock.patch.object(
                blog, "get_blog_posts", return_value=iter([self._post("1")])
            ),
            self.assertRaises(SystemExit) as caught,
        ):
            blog.run()

        self.assertEqual(caught.exception.code, 1)
        self.assertEqual(indices.aliases["blog"], [self.live])


if __name__ == "__main__":
    unittest.main()
