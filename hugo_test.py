import os
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from typing import Any, cast
from unittest import mock

import hugo
from common import PageError
from fakes import FakeOpenSearch, fake_client
from hugo import (
    changed_pages,
    collect_properties_text,
    extract_headings,
    get_front_matter,
    get_last_modified,
    get_pages,
    is_page,
    markdown_to_text,
)
from opensearchpy import OpenSearch

doc_with_yaml_front_matter = """---
title: Node Pools
description: A general description of node pools as a concept, it's benefits, and some details you should be aware of.
date: 2019-12-19
weight: 130
type: page
categories: ["basics"]
---

This is the YAML example's text
"""

doc_without_front_matter = """# Headline 1

The _Giant Swarm App Catalog_ refers to a set of features and concepts that allow
you to browse, install and manage the configurations of apps (such as prometheus)
from a single place; the Control Plane.
"""

doc_with_headings = """---
title: Install the CLI
---

Intro text.

## Step 1: Install the binary {#install}

Do this.

### Verify the installation

Check it.
"""


class TestFrontMatter(unittest.TestCase):
    def test_get_front_matter_yaml(self) -> None:
        data, text, headings = get_front_matter(doc_with_yaml_front_matter, "yamlpath")
        assert data is not None
        self.assertEqual(data["title"], "Node Pools")
        self.assertEqual(text, "This is the YAML example's text")
        self.assertEqual(headings, [])

    def test_get_front_matter_none(self) -> None:
        data, text, headings = get_front_matter(doc_without_front_matter, "nonepath")
        self.assertIs(data, None)
        self.assertIs(headings, None)

    def test_get_front_matter_headings(self) -> None:
        # the front matter must not reach the heading parser: a line of '---'
        # under another line is Markdown for a heading of its own
        _, _, headings = get_front_matter(doc_with_headings, "headingspath")
        self.assertEqual(headings, ["Install the binary", "Verify the installation"])


class TestMarkdownToText(unittest.TestCase):
    def test_fenced_code_language_indicator_stripped(self) -> None:
        md = "Intro text.\n\n```nohighlight\nkubectl get pods\n```\n\nAfter text."
        text = markdown_to_text(md)
        self.assertNotIn("nohighlight", text)
        self.assertIn("kubectl get pods", text)

    def test_table_separators_stripped(self) -> None:
        md = (
            "Intro.\n\n"
            "| Name | Role |\n"
            "| ---- | ---- |\n"
            "| Alice | Admin |\n"
            "| Bob | User |\n\n"
            "Outro."
        )
        text = markdown_to_text(md)
        self.assertNotIn("|", text)
        self.assertNotIn("---", text)
        for cell in ("Name", "Role", "Alice", "Admin", "Bob", "User"):
            self.assertIn(cell, text)

    def test_heading_anchor_stripped(self) -> None:
        md = (
            "## Resource types {#types}\n\nSome content.\n\n### Flags {#flags}\n\nMore."
        )
        text = markdown_to_text(md)
        self.assertNotIn("{#types}", text)
        self.assertNotIn("{#flags}", text)
        self.assertIn("Resource types", text)
        self.assertIn("Flags", text)

    def test_shortcodes_stripped(self) -> None:
        md = (
            "Install manually.\n\n"
            "{{< tabs >}}\n"
            '{{< tab name="Krew" >}}\n'
            "Pull the image.\n"
            "{{< /tab >}}\n"
            "{{< /tabs >}}\n\n"
            "{{% steps %}}\n"
            "Do the thing.\n"
            "{{% /steps %}}\n"
        )
        text = markdown_to_text(md)
        self.assertNotIn("{{", text)
        self.assertNotIn("}}", text)
        self.assertNotIn("tabs", text)
        self.assertNotIn("steps", text)
        self.assertIn("Pull the image.", text)
        self.assertIn("Do the thing.", text)


class TestExtractHeadings(unittest.TestCase):
    def test_h2_and_h3_in_document_order(self) -> None:
        md = (
            "Intro.\n\n"
            "## Install the CLI\n\nText.\n\n"
            "### Verify the installation\n\nMore.\n\n"
            "## Uninstall\n\nEnd.\n"
        )
        self.assertEqual(
            extract_headings(md),
            ["Install the CLI", "Verify the installation", "Uninstall"],
        )

    def test_page_without_headings(self) -> None:
        self.assertEqual(extract_headings("Just a paragraph.\n"), [])

    def test_heading_anchor_stripped(self) -> None:
        md = (
            "## Resource types {#types}\n\nSome content.\n\n### Flags {#flags}\n\nMore."
        )
        self.assertEqual(extract_headings(md), ["Resource types", "Flags"])

    def test_h1_and_deep_headings_left_out(self) -> None:
        # the H1 repeats the page title, which is indexed as 'title'; H4 and
        # below are mostly parameter names
        md = (
            "# Page title\n\nIntro.\n\n"
            "## Section\n\nText.\n\n"
            "#### replicas\n\nA field.\n"
        )
        self.assertEqual(extract_headings(md), ["Section"])

    def test_step_prefix_dropped(self) -> None:
        md = (
            "## Step 2: Configure the cluster role identity {#crid}\n\nText.\n\n"
            "## Steps to take\n\nMore.\n"
        )
        self.assertEqual(
            extract_headings(md),
            ["Configure the cluster role identity", "Steps to take"],
        )

    def test_heading_that_is_only_an_ordinal_is_dropped(self) -> None:
        self.assertEqual(extract_headings("## Step 4:\n\nText.\n"), [])

    def test_generic_headings_are_dropped(self) -> None:
        md = (
            "## Introduction\n\nText.\n\n"
            "## Prerequisites\n\nText.\n\n"
            "### Create the cluster\n\nText.\n\n"
            "## Further reading\n\nText.\n"
        )
        self.assertEqual(extract_headings(md), ["Create the cluster"])

    def test_generic_heading_match_is_on_the_whole_heading(self) -> None:
        # a generic word that qualifies something names a subject again
        md = "## Prerequisites for GitOps\n\nText.\n\n### Overview of CRs\n\nText.\n"
        self.assertEqual(
            extract_headings(md),
            ["Prerequisites for GitOps", "Overview of CRs"],
        )

    def test_hash_in_a_code_block_is_not_a_heading(self) -> None:
        md = "## Real heading\n\n```yaml\n## not a heading\nkey: value\n```\n"
        self.assertEqual(extract_headings(md), ["Real heading"])

    def test_inline_markup_is_flattened(self) -> None:
        md = "## Using `kubectl gs` with [the CLI](https://example.com)\n\nText.\n"
        self.assertEqual(extract_headings(md), ["Using kubectl gs with the CLI"])

    def test_shortcode_in_a_heading_is_stripped(self) -> None:
        md = '## Install {{< param "cli" >}} locally\n\nText.\n'
        self.assertEqual(extract_headings(md), ["Install locally"])


class TestGetPages(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tempfile.mkdtemp()

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def _write(self, *parts: str) -> str:
        """Create a file (and its parent dirs) at root/parts, with dummy content."""
        path = os.path.join(self.root, *parts)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write("content")
        return path

    def test_uris_and_index_handling(self) -> None:
        self._write("index.md")
        self._write("basics", "_index.md")
        self._write("basics", "nodepools.md")

        pages = get_pages(self.root)
        by_uri = {p["uri"]: p for p in pages}

        # top-level index.md maps to the root URI
        self.assertIn("/", by_uri)
        # _index.md yields the directory URI, without a file segment
        self.assertIn("/basics/", by_uri)
        # a regular page appends its filename (without .md) as the last segment
        self.assertIn("/basics/nodepools/", by_uri)

        nodepools = by_uri["/basics/nodepools/"]
        self.assertEqual(nodepools["path"], ["basics", "nodepools"])
        self.assertEqual(
            nodepools["file_path"],
            os.path.join(self.root, "basics", "nodepools.md"),
        )

    def test_uri_is_lowercased(self) -> None:
        self._write("Advanced", "MyPage.md")

        pages = get_pages(self.root)
        by_uri = {p["uri"]: p for p in pages}

        self.assertIn("/advanced/mypage/", by_uri)
        # the URI is lowercased, but the path segments keep their original case
        self.assertEqual(by_uri["/advanced/mypage/"]["path"], ["Advanced", "MyPage"])

    def test_non_markdown_and_pruned_dirs_ignored(self) -> None:
        self._write("notes.txt")
        self._write("img", "diagram.md")
        self._write(".git", "config.md")
        self._write("real.md")

        pages = get_pages(self.root)
        uris = {p["uri"] for p in pages}

        self.assertEqual(uris, {"/real/"})


class TestCollectPropertiesText(unittest.TestCase):
    def test_empty_schema(self) -> None:
        self.assertEqual(collect_properties_text({}), [])

    def test_description_only(self) -> None:
        self.assertEqual(collect_properties_text({"description": "top"}), ["top"])

    def test_nested_properties_recursion(self) -> None:
        schema = {
            "description": "top",
            "properties": {
                "spec": {
                    "description": "spec desc",
                    "properties": {
                        "replicas": {"description": "number of replicas"},
                        "name": {},  # no description, no children
                    },
                },
                "status": {"description": "status desc"},
            },
        }
        self.assertEqual(
            collect_properties_text(schema),
            [
                "top",
                "spec",
                "spec desc",
                "replicas",
                "number of replicas",
                "name",
                "status",
                "status desc",
            ],
        )


class GitRepoTestCase(unittest.TestCase):
    """
    A real git repository under self.root. Both the last modified dates and the
    commit range are read with git, so a double would prove nothing.
    """

    # The test repos must not inherit the caller's git config: a global
    # commit.gpgsign=true without a signer would fail every commit.
    GIT_ENV = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}

    def setUp(self) -> None:
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.init_repo()

    def init_repo(self) -> None:
        """Set self.root up as a repository. Called for you by setUp()."""
        self._git("init", "-q", "-b", "main")
        self._git("config", "user.email", "indexer@example.com")
        self._git("config", "user.name", "Indexer")
        self._git("config", "commit.gpgsign", "false")

    def _git(self, *args: str, env: dict[str, str] | None = None) -> None:
        subprocess.run(
            ["git", "-C", self.root, *args],
            check=True,
            env={**os.environ, **self.GIT_ENV, **(env or {})},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def _head(self) -> str:
        head = subprocess.check_output(
            ["git", "-C", self.root, "rev-parse", "HEAD"],
            env={**os.environ, **self.GIT_ENV},
        )
        return head.decode().strip()

    def _write(self, relative: str, content: str) -> str:
        """Write content to a path given with '/' separators, under self.root."""
        path = os.path.join(self.root, *relative.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as handle:
            handle.write(content)
        return path

    def _commit_all(self, message: str = "change") -> None:
        self._git("add", "-A")
        self._git("commit", "-q", "-m", message)

    def _commit(self, date: str, *paths: str) -> None:
        """Write and commit the given paths, with date as the commit date."""
        for rel in paths:
            path = os.path.join(self.root, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "a") as f:
                f.write("content\n")
        self._git("add", "-A")
        self._git(
            "commit",
            "-q",
            "-m",
            f"commit {date}",
            env={"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date},
        )


class TestGetLastModified(GitRepoTestCase):
    @staticmethod
    def _expected(date: str) -> datetime:
        """The naive local datetime get_last_modified reports for a commit date."""
        return datetime.fromtimestamp(datetime.fromisoformat(date).timestamp())

    def test_last_commit_per_file(self) -> None:
        self._commit("2026-01-01T00:00:00+00:00", "a.md", "deep/nested/b.md")
        self._commit("2026-02-02T00:00:00+00:00", "deep/nested/b.md")

        last_modified = get_last_modified(self.root)

        self.assertEqual(
            last_modified["a.md"], self._expected("2026-01-01T00:00:00+00:00")
        )
        # the later commit wins for the file it touched, the earlier one does not
        self.assertEqual(
            last_modified["deep/nested/b.md"],
            self._expected("2026-02-02T00:00:00+00:00"),
        )

    def test_paths_are_relative_to_the_repo_root(self) -> None:
        self._commit("2026-01-01T00:00:00+00:00", "src/content/page.md")

        self.assertIn("src/content/page.md", get_last_modified(self.root))

    def test_non_markdown_files_are_ignored(self) -> None:
        self._commit("2026-01-01T00:00:00+00:00", "a.md", "notes.txt", "img/x.png")

        last_modified = get_last_modified(self.root)

        self.assertEqual(list(last_modified), ["a.md"])

    def test_merge_commit_does_not_claim_the_files(self) -> None:
        self._commit("2026-01-01T00:00:00+00:00", "base.md")
        self._git("checkout", "-q", "-b", "side")
        self._commit("2026-02-02T00:00:00+00:00", "side.md")
        self._git("checkout", "-q", "main")
        self._commit("2026-03-03T00:00:00+00:00", "main.md")
        self._git("merge", "-q", "--no-ff", "-m", "merge side", "side")

        last_modified = get_last_modified(self.root)

        # the merge commit's own date must not overwrite the real edit dates
        self.assertEqual(last_modified["side.md"].month, 2)
        self.assertEqual(last_modified["main.md"].month, 3)
        self.assertEqual(last_modified["base.md"].month, 1)


@mock.patch.object(hugo, "INDEX_NAME", "docs")
class TestCheckIndex(unittest.TestCase):
    def test_missing_index_proceeds(self) -> None:
        es, indices = fake_client()

        hugo.check_index(es, "docs-abc")

        self.assertEqual(indices.deleted, [])

    def test_aliased_index_exits(self) -> None:
        es, indices = fake_client(indices=["docs-abc"], aliases={"docs": ["docs-abc"]})

        with self.assertRaises(SystemExit) as cm:
            hugo.check_index(es, "docs-abc")

        # a complete index is nothing to do, not a failure
        self.assertIn(cm.exception.code, (None, 0))
        self.assertEqual(indices.deleted, [])

    def test_unaliased_index_is_deleted(self) -> None:
        # what a run killed before the alias switch leaves behind
        es, indices = fake_client(
            indices=["docs-abc", "docs-old"], aliases={"docs": ["docs-old"]}
        )

        hugo.check_index(es, "docs-abc")

        self.assertEqual(indices.deleted, ["docs-abc"])
        self.assertNotIn("docs-abc", indices.indices)

    def test_in_flight_index_is_left_alone(self) -> None:
        # a concurrent run is probably still filling it; deleting it would make
        # that run recreate it by auto-create with dynamic mappings
        es, indices = fake_client(
            indices=["docs-abc"],
            created={"docs-abc": datetime.now(timezone.utc) - timedelta(minutes=2)},
        )

        with self.assertRaises(SystemExit) as cm:
            hugo.check_index(es, "docs-abc")

        self.assertIn(cm.exception.code, (None, 0))
        self.assertEqual(indices.deleted, [])

    def test_unaliased_index_without_any_alias_is_deleted(self) -> None:
        es, indices = fake_client(indices=["docs-abc"])

        hugo.check_index(es, "docs-abc")

        self.assertEqual(indices.deleted, ["docs-abc"])


@mock.patch.object(hugo, "INDEX_NAME", "docs")
class TestSwitchAlias(unittest.TestCase):
    def test_first_run_adds_alias(self) -> None:
        es, indices = fake_client(indices=["docs-abc"])

        hugo.switch_alias(es, "docs-abc")

        self.assertEqual(indices.aliases["docs"], ["docs-abc"])
        self.assertEqual(indices.deleted, [])

    def test_previous_index_is_replaced_and_deleted(self) -> None:
        es, indices = fake_client(
            indices=["docs-abc", "docs-old"], aliases={"docs": ["docs-old"]}
        )

        hugo.switch_alias(es, "docs-abc")

        self.assertEqual(indices.aliases["docs"], ["docs-abc"])
        self.assertEqual(indices.deleted, ["docs-old"])

    def test_multiple_previous_indices_are_replaced_and_deleted(self) -> None:
        es, indices = fake_client(
            indices=["docs-abc", "docs-old", "docs-older"],
            aliases={"docs": ["docs-old", "docs-older"]},
        )

        hugo.switch_alias(es, "docs-abc")

        self.assertEqual(indices.aliases["docs"], ["docs-abc"])
        self.assertEqual(sorted(indices.deleted), ["docs-old", "docs-older"])

    def test_new_index_is_never_deleted(self) -> None:
        es, indices = fake_client(indices=["docs-abc"], aliases={"docs": ["docs-abc"]})

        hugo.switch_alias(es, "docs-abc")

        self.assertEqual(indices.aliases["docs"], ["docs-abc"])
        self.assertEqual(indices.deleted, [])

    def test_undeletable_previous_index_does_not_fail_the_run(self) -> None:
        es, indices = fake_client(
            indices=["docs-abc", "docs-old"], aliases={"docs": ["docs-old"]}
        )
        indices.delete = mock.Mock(side_effect=RuntimeError("boom"))  # type: ignore[method-assign]

        hugo.switch_alias(es, "docs-abc")

        self.assertEqual(indices.aliases["docs"], ["docs-abc"])


@mock.patch.object(hugo, "INDEX_NAME", "docs")
class TestPruneIncompleteIndices(unittest.TestCase):
    def setUp(self) -> None:
        self.new = f"docs-{'a' * 40}"
        self.live = f"docs-{'b' * 40}"
        self.orphan = f"docs-{'c' * 40}"

    def test_unaliased_indices_are_deleted(self) -> None:
        es, indices = fake_client(
            indices=[self.new, self.live, self.orphan],
            aliases={"docs": [self.live]},
        )

        hugo.prune_incomplete_indices(es, keep=self.new)

        self.assertEqual(indices.deleted, [self.orphan])

    def test_kept_index_survives(self) -> None:
        # the index for the commit being handled is the caller's business
        es, indices = fake_client(indices=[self.new])

        hugo.prune_incomplete_indices(es, keep=self.new)

        self.assertEqual(indices.deleted, [])

    def test_aliased_index_survives(self) -> None:
        es, indices = fake_client(indices=[self.live], aliases={"docs": [self.live]})

        hugo.prune_incomplete_indices(es, keep=self.new)

        self.assertEqual(indices.deleted, [])

    def test_indices_outside_our_naming_scheme_survive(self) -> None:
        es, indices = fake_client(indices=["docs-archive", "docs-2026-08-28"])

        hugo.prune_incomplete_indices(es, keep=self.new)

        self.assertEqual(indices.deleted, [])

    def test_other_index_sets_survive(self) -> None:
        es, indices = fake_client(indices=[f"handbook-{'c' * 40}"])

        hugo.prune_incomplete_indices(es, keep=self.new)

        self.assertEqual(indices.deleted, [])

    def test_a_build_beside_the_live_index_is_collected(self) -> None:
        # a build the fingerprint asked for appends it to the commit name
        orphan = f"{self.orphan}-{'1' * 16}"
        es, indices = fake_client(indices=[orphan])

        hugo.prune_incomplete_indices(es, keep=self.new)

        self.assertEqual(indices.deleted, [orphan])

    def test_undeletable_index_does_not_fail_the_run(self) -> None:
        es, indices = fake_client(indices=[self.orphan])
        indices.delete = mock.Mock(side_effect=RuntimeError("boom"))  # type: ignore[method-assign]

        hugo.prune_incomplete_indices(es, keep=self.new)


class TestIndexCompletenessRoundTrip(unittest.TestCase):
    @mock.patch.object(hugo, "INDEX_NAME", "docs")
    def test_index_counts_as_complete_only_after_the_alias_switch(self) -> None:
        es, indices = fake_client(indices=["docs-abc"])

        self.assertFalse(hugo.index_is_complete(es, "docs-abc"))

        hugo.switch_alias(es, "docs-abc")

        self.assertTrue(hugo.index_is_complete(es, "docs-abc"))


class EngineDown(Exception):
    """Stands in for an OpenSearch that is not answering."""


broken_front_matter = """---
title: "Node Pools
weight: [1, 2
---

Text.
"""


class TestIndexPage(unittest.TestCase):
    def setUp(self) -> None:
        self.index = "docs-" + "a" * 40
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.fake = FakeOpenSearch(indices=[self.index])
        self.es = cast(OpenSearch, self.fake)
        patcher = mock.patch.object(hugo, "BASE_URL", "https://docs.example.com")
        patcher.start()
        self.addCleanup(patcher.stop)

    def _write(self, source: str) -> str:
        path = os.path.join(self.dir, "page.md")
        with open(path, "w") as file_handler:
            file_handler.write(source)
        return path

    def _index(self, path: str) -> None:
        hugo.index_page(
            self.es, self.dir, path, ["guides"], "/guides/page/", self.index, {}
        )

    def test_a_page_is_indexed_under_its_uri(self) -> None:
        self._index(self._write(doc_with_yaml_front_matter))

        document = self.fake.documents[f"{self.index}//guides/page/"]
        self.assertEqual(document["title"], "Node Pools")
        self.assertEqual(document["url"], "https://docs.example.com/guides/page/")

    def test_front_matter_that_does_not_parse_is_a_page_error(self) -> None:
        with self.assertRaises(PageError):
            self._index(self._write(broken_front_matter))

    def test_a_page_without_front_matter_is_still_indexed(self) -> None:
        # Hugo renders such a page, and the handbook carries a few. Leaving
        # them out would count them as skipped and could fail the run.
        self._index(self._write(doc_without_front_matter))

        document = self.fake.documents[f"{self.index}//guides/page/"]
        self.assertEqual(document["url"], "https://docs.example.com/guides/page/")

    def test_a_file_that_cannot_be_read_is_a_page_error(self) -> None:
        with self.assertRaises(PageError):
            self._index(os.path.join(self.dir, "gone.md"))

    def test_an_opensearch_failure_is_not_a_page_error(self) -> None:
        # it says nothing about this page, so the run has to hear about it
        self.fake.index_error = EngineDown("connection refused")

        with self.assertRaises(EngineDown):
            self._index(self._write(doc_with_yaml_front_matter))


class TestRun(unittest.TestCase):
    """
    run() against the fake client, with the GitHub API and the clone mocked
    away. This is where skipping a page and failing a run part company.
    """

    sha = "a" * 40

    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.new = f"docs-{self.sha}"
        self.live = "docs-" + "b" * 40
        self.fake = FakeOpenSearch(indices=[self.live], aliases={"docs": [self.live]})
        self.es = cast(OpenSearch, self.fake)

        for name, value in (
            ("INDEX_NAME", "docs"),
            ("TYPE_LABEL", "Documentation"),
            ("BASE_URL", "https://docs.example.com"),
            ("OPENSEARCH_ENDPOINT", "http://localhost:9200"),
        ):
            patcher = mock.patch.object(hugo, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _page(self, name: str, source: str) -> dict[str, Any]:
        path = os.path.join(self.dir, f"{name}.md")
        with open(path, "w") as file_handler:
            file_handler.write(source)
        return {"path": ["guides", name], "uri": f"/guides/{name}/", "file_path": path}

    def _pages(self, good: int, broken: int) -> list[dict[str, Any]]:
        pages = [self._page(f"ok{i}", doc_with_yaml_front_matter) for i in range(good)]
        pages += [self._page(f"bad{i}", broken_front_matter) for i in range(broken)]
        return pages

    def _run(self, pages: list[dict[str, Any]]) -> None:
        with (
            mock.patch.object(
                hugo,
                "make_github_api_request",
                return_value=(True, {"sha": self.sha}, 200),
            ),
            mock.patch.object(hugo, "OpenSearch", return_value=self.es),
            mock.patch.object(hugo, "clone_repo", return_value=self.sha),
            mock.patch.object(hugo, "get_last_modified", return_value={}),
            mock.patch.object(hugo, "get_pages", return_value=pages),
            mock.patch.object(hugo.time, "sleep"),
        ):
            hugo.run()

    def test_successful_run_moves_the_alias(self) -> None:
        self._run(self._pages(good=2, broken=0))

        self.assertEqual(self.fake.indices.aliases["docs"], [self.new])
        self.assertIn(self.live, self.fake.indices.deleted)
        self.assertEqual(len(self.fake.documents), 2)

    def test_a_page_that_cannot_be_read_is_skipped_and_the_alias_moves(self) -> None:
        self._run(self._pages(good=10, broken=1))

        self.assertEqual(self.fake.indices.aliases["docs"], [self.new])
        self.assertEqual(len(self.fake.documents), 10)

    def test_too_many_skipped_pages_fail_the_run(self) -> None:
        with self.assertRaises(SystemExit) as caught:
            self._run(self._pages(good=1, broken=2))

        self.assertEqual(caught.exception.code, 1)
        self.assertEqual(self.fake.indices.aliases["docs"], [self.live])

    def test_an_opensearch_failure_leaves_the_alias_where_it_is(self) -> None:
        self.fake.index_error = EngineDown("connection refused")

        with self.assertRaises(SystemExit) as caught:
            self._run(self._pages(good=1, broken=0))

        self.assertEqual(caught.exception.code, 1)
        self.assertEqual(self.fake.indices.aliases["docs"], [self.live])

    def test_a_later_run_recovers_what_a_failed_one_left(self) -> None:
        self.fake.index_error = EngineDown("connection refused")
        with self.assertRaises(SystemExit):
            self._run(self._pages(good=1, broken=0))

        # old enough that no run could still be filling it
        self.fake.indices.created[self.new] = datetime.now(timezone.utc) - timedelta(
            days=1
        )
        self.fake.index_error = None

        self._run(self._pages(good=1, broken=0))

        self.assertEqual(self.fake.indices.aliases["docs"], [self.new])
        self.assertEqual(set(self.fake.indices.indices), {self.new})

    def test_a_build_records_the_commit_and_the_mapping(self) -> None:
        self._run(self._pages(good=1, broken=0))

        meta = self.fake.indices.meta[self.new]
        self.assertEqual(meta["last_indexed_commit"], self.sha)
        self.assertEqual(meta["index_fingerprint"], hugo.index_fingerprint())

    def test_a_build_records_when_it_was_built(self) -> None:
        self._run(self._pages(good=1, broken=0))

        built = hugo.last_full_build(self.fake.indices.meta[self.new])
        assert built is not None
        self.assertLess(datetime.now(timezone.utc) - built, timedelta(minutes=1))


class TestLastFullBuild(unittest.TestCase):
    def test_a_stamp_this_indexer_wrote(self) -> None:
        built = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)

        self.assertEqual(
            hugo.last_full_build({"last_full_build": built.isoformat()}), built
        )

    def test_an_index_that_does_not_say(self) -> None:
        self.assertIsNone(hugo.last_full_build({}))

    def test_a_stamp_that_is_not_a_date(self) -> None:
        self.assertIsNone(hugo.last_full_build({"last_full_build": "last tuesday"}))

    def test_a_stamp_without_an_offset_is_read_as_utc(self) -> None:
        self.assertEqual(
            hugo.last_full_build({"last_full_build": "2026-12-01T09:00:00"}),
            datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc),
        )


class TestIsPage(unittest.TestCase):
    content = os.path.join("repo", "content")

    def test_a_markdown_file_under_the_content_path(self) -> None:
        self.assertTrue(is_page(self.content, os.path.join(self.content, "a.md")))

    def test_a_file_outside_the_content_path(self) -> None:
        self.assertFalse(is_page(self.content, os.path.join("repo", "README.md")))

    def test_a_file_that_is_not_markdown(self) -> None:
        self.assertFalse(is_page(self.content, os.path.join(self.content, "a.txt")))

    def test_a_file_in_a_pruned_directory(self) -> None:
        self.assertFalse(
            is_page(self.content, os.path.join(self.content, "img", "a.md"))
        )
        self.assertFalse(
            is_page(self.content, os.path.join(self.content, "deep", "img", "a.md"))
        )

    def test_a_directory_whose_name_only_begins_with_a_pruned_one(self) -> None:
        self.assertTrue(
            is_page(self.content, os.path.join(self.content, "images", "a.md"))
        )


class TestChangedPages(GitRepoTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.content = os.path.join(self.root, "content")

    def _changed(self, old: str) -> tuple[list[str], list[str]]:
        """The uris a commit range changed and removed, both sorted."""
        result = changed_pages(self.root, self.content, old, self._head())
        assert result is not None
        changed, removed = result
        return sorted(p["uri"] for p in changed), sorted(p["uri"] for p in removed)

    def test_added_and_modified_pages_are_changed(self) -> None:
        self._write("content/a.md", "one")
        self._commit_all()
        first = self._head()

        self._write("content/a.md", "one, revised")
        self._write("content/b.md", "two")
        self._commit_all()

        self.assertEqual(self._changed(first), (["/a/", "/b/"], []))

    def test_a_deleted_page_is_removed(self) -> None:
        self._write("content/a.md", "one")
        self._write("content/b.md", "two")
        self._commit_all()
        first = self._head()

        os.remove(os.path.join(self.content, "b.md"))
        self._commit_all()

        self.assertEqual(self._changed(first), ([], ["/b/"]))

    def test_an_index_page_carries_the_uri_of_its_directory(self) -> None:
        self._write("content/basics/_index.md", "section")
        self._commit_all()
        first = self._head()

        os.remove(os.path.join(self.content, "basics", "_index.md"))
        self._commit_all()

        self.assertEqual(self._changed(first), ([], ["/basics/"]))

    def test_files_that_are_not_pages_are_ignored(self) -> None:
        self._write("content/a.md", "one")
        self._commit_all()
        first = self._head()

        self._write("README.md", "outside the content path")
        self._write("content/notes.txt", "not markdown")
        self._write("content/img/diagram.md", "a pruned directory")
        self._commit_all()

        self.assertEqual(self._changed(first), ([], []))

    def test_a_rename_removes_the_old_uri_and_adds_the_new_one(self) -> None:
        self._write("content/old.md", "same content either way")
        self._commit_all()
        first = self._head()

        os.rename(
            os.path.join(self.content, "old.md"),
            os.path.join(self.content, "new.md"),
        )
        self._commit_all()

        self.assertEqual(self._changed(first), (["/new/"], ["/old/"]))

    def test_a_page_that_becomes_a_section_keeps_one_uri(self) -> None:
        # the add and the delete name the same uri, which update_index has to
        # tell apart from a plain delete
        self._write("content/foo.md", "a leaf page")
        self._commit_all()
        first = self._head()

        os.remove(os.path.join(self.content, "foo.md"))
        self._write("content/foo/_index.md", "now a section")
        self._commit_all()

        self.assertEqual(self._changed(first), (["/foo/"], ["/foo/"]))

    def test_a_commit_that_is_not_there_cannot_be_compared(self) -> None:
        # what a rewritten history looks like from here
        self._write("content/a.md", "one")
        self._commit_all()

        self.assertIsNone(
            changed_pages(self.root, self.content, "0" * 40, self._head())
        )


@mock.patch.object(hugo, "INDEX_NAME", "docs")
@mock.patch.object(hugo, "TYPE_LABEL", "Documentation")
@mock.patch.object(hugo, "BASE_URL", "https://docs.example.com")
@mock.patch.object(hugo, "OPENSEARCH_ENDPOINT", "http://localhost:9200")
@mock.patch.object(hugo, "REPOSITORY_SUBFOLDER", "content")
@mock.patch.object(hugo, "REPOSITORY_URL", "https://github.com/giantswarm/docs.git")
class TestIncrementalRun(GitRepoTestCase):
    """
    run() over a real repository, which is the only way to see what a commit
    range does to the live index.
    """

    PAGE = "---\ntitle: {title}\n---\n\nBody of {title}.\n"

    def setUp(self) -> None:
        # run() derives the clone path from SOURCE_PATH and the repository
        # name, so the repository has to sit where it would look for it.
        self.source = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.source, True)
        self.root = os.path.join(self.source, "docs")
        os.makedirs(self.root)
        self.init_repo()

        self.fake = FakeOpenSearch()
        self.es = cast(OpenSearch, self.fake)

        patcher = mock.patch.object(hugo, "SOURCE_PATH", self.source)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _page(self, relative: str, title: str) -> None:
        self._write(f"content/{relative}", self.PAGE.format(title=title))

    def _run(self) -> None:
        head = self._head()
        with (
            mock.patch.object(
                hugo, "make_github_api_request", return_value=(True, {"sha": head}, 200)
            ),
            mock.patch.object(hugo, "OpenSearch", return_value=self.es),
            # the repository is already where a clone would put it
            mock.patch.object(hugo, "clone_repo", return_value=head),
            mock.patch.object(hugo.time, "sleep"),
        ):
            hugo.run()

    def _live(self) -> str:
        return self.fake.indices.aliases["docs"][0]

    def test_first_run_builds_the_index_and_records_its_state(self) -> None:
        self._page("guides/one.md", "One")
        self._page("guides/two.md", "Two")
        self._commit_all()

        self._run()

        live = self._live()
        self.assertEqual(
            set(self.fake.documents),
            {f"{live}//guides/one/", f"{live}//guides/two/"},
        )
        self.assertEqual(
            self.fake.indices.meta[live]["last_indexed_commit"], self._head()
        )

    def test_a_run_at_the_indexed_commit_writes_nothing(self) -> None:
        self._page("guides/one.md", "One")
        self._commit_all()
        self._run()
        live = self._live()

        self.fake.documents.clear()
        self._run()

        self.assertEqual(self.fake.documents, {})
        self.assertEqual(self.fake.indices.aliases["docs"], [live])
        self.assertEqual(self.fake.indices.deleted, [])

    def test_a_changed_page_is_the_only_one_written(self) -> None:
        self._page("guides/one.md", "One")
        self._page("guides/two.md", "Two")
        self._commit_all()
        self._run()
        live = self._live()

        self.fake.documents.clear()
        self._page("guides/two.md", "Two, revised")
        self._commit_all()
        self._run()

        self.assertEqual(set(self.fake.documents), {f"{live}//guides/two/"})
        self.assertEqual(
            self.fake.documents[f"{live}//guides/two/"]["title"], "Two, revised"
        )
        # the alias still points at the index the first run built
        self.assertEqual(self.fake.indices.aliases["docs"], [live])

    def test_a_deleted_page_loses_its_record(self) -> None:
        self._page("guides/one.md", "One")
        self._page("guides/two.md", "Two")
        self._commit_all()
        self._run()
        live = self._live()

        os.remove(os.path.join(self.root, "content", "guides", "two.md"))
        self._commit_all()
        self._run()

        self.assertEqual(set(self.fake.documents), {f"{live}//guides/one/"})

    def test_a_page_that_stops_parsing_loses_its_record(self) -> None:
        self._page("guides/one.md", "One")
        self._commit_all()
        self._run()

        self._write("content/guides/one.md", '---\ntitle: "One\nweight: [1, 2\n---\n')
        self._commit_all()
        self._run()

        # a rebuild would leave the page out, so an update does not keep the
        # record it had before, which no longer says what the page says
        self.assertEqual(self.fake.documents, {})

    def test_a_failed_update_applies_the_same_range_again(self) -> None:
        self._page("guides/one.md", "One")
        self._commit_all()
        self._run()
        live = self._live()
        indexed = self.fake.indices.meta[live]["last_indexed_commit"]

        self._page("guides/two.md", "Two")
        self._commit_all()
        self.fake.index_error = EngineDown("connection refused")
        with self.assertRaises(SystemExit) as caught:
            self._run()

        self.assertEqual(caught.exception.code, 1)
        self.assertEqual(self.fake.indices.meta[live]["last_indexed_commit"], indexed)

        self.fake.index_error = None
        self._run()

        self.assertIn(f"{live}//guides/two/", self.fake.documents)
        self.assertEqual(
            self.fake.indices.meta[live]["last_indexed_commit"], self._head()
        )

    def test_a_mapping_change_builds_the_index_again(self) -> None:
        self._page("guides/one.md", "One")
        self._commit_all()
        self._run()
        first = self._live()

        self._page("guides/two.md", "Two")
        self._commit_all()
        with mock.patch.object(
            hugo, "DOCS_INDEX_MAPPING", {"properties": {"title": {"type": "text"}}}
        ):
            self._run()

        # nothing applies a mapping to an index that exists, so the whole index
        # is built again rather than updated in place
        second = self._live()
        self.assertNotEqual(second, first)
        self.assertIn(first, self.fake.indices.deleted)
        self.assertEqual(
            set(self.fake.documents),
            {f"{second}//guides/one/", f"{second}//guides/two/"},
        )

    def test_a_mapping_change_with_no_new_commit_builds_the_index_again(self) -> None:
        # the live index is named after the commit it was built from, so with
        # no commit since, a build lands on that very name and must not take
        # the name as a sign that there is nothing to do
        self._page("guides/one.md", "One")
        self._commit_all()
        self._run()
        first = self._live()

        with mock.patch.object(
            hugo, "DOCS_INDEX_MAPPING", {"properties": {"title": {"type": "text"}}}
        ):
            self._run()

        second = self._live()
        self.assertNotEqual(second, first)
        self.assertIn(first, self.fake.indices.deleted)
        self.assertEqual(set(self.fake.documents), {f"{second}//guides/one/"})

    def test_an_extraction_change_builds_the_index_again(self) -> None:
        # a run visits only the pages a commit touched, so a change to the way
        # a page becomes a record reaches the rest of the index only this way
        self._page("guides/one.md", "One")
        self._commit_all()
        self._run()
        first = self._live()

        with mock.patch.object(hugo, "EXTRACTION_VERSION", 99):
            self._run()

        self.assertNotEqual(self._live(), first)

    def test_a_page_that_becomes_a_section_keeps_its_record(self) -> None:
        # guides/one.md and guides/one/_index.md are the same uri, so this
        # arrives as a delete and an add of /guides/one/
        self._page("guides/one.md", "One")
        self._commit_all()
        self._run()
        live = self._live()

        os.remove(os.path.join(self.root, "content", "guides", "one.md"))
        self._page("guides/one/_index.md", "One, now a section")
        self._commit_all()
        self._run()

        self.assertEqual(set(self.fake.documents), {f"{live}//guides/one/"})
        self.assertEqual(
            self.fake.documents[f"{live}//guides/one/"]["title"], "One, now a section"
        )

    def test_a_history_rewrite_builds_the_index_again(self) -> None:
        self._page("guides/one.md", "One")
        self._commit_all()
        self._run()
        first = self._live()

        self.fake.indices.meta[first]["last_indexed_commit"] = "0" * 40
        self._page("guides/two.md", "Two")
        self._commit_all()
        self._run()

        second = self._live()
        self.assertNotEqual(second, first)
        self.assertEqual(
            set(self.fake.documents),
            {f"{second}//guides/one/", f"{second}//guides/two/"},
        )

    def test_an_index_not_built_for_a_week_is_built_again(self) -> None:
        # an update visits only what a commit touched, so the whole index is
        # read again now and then to pick up whatever drifted from its page
        self._page("guides/one.md", "One")
        self._commit_all()
        self._run()
        first = self._live()

        stale = datetime.now(timezone.utc) - hugo.REBUILD_AFTER - timedelta(days=1)
        self.fake.indices.meta[first]["last_full_build"] = stale.isoformat()
        self._run()

        self.assertNotEqual(self._live(), first)

    def test_an_update_leaves_the_build_date_alone(self) -> None:
        self._page("guides/one.md", "One")
        self._commit_all()
        self._run()
        live = self._live()
        built = self.fake.indices.meta[live]["last_full_build"]

        self._page("guides/two.md", "Two")
        self._commit_all()
        self._run()

        self.assertEqual(self.fake.indices.aliases["docs"], [live])
        self.assertEqual(self.fake.indices.meta[live]["last_full_build"], built)


if __name__ == "__main__":
    unittest.main()
