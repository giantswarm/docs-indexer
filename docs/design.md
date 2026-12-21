# Design

Each indexer is thought to work on its own index, where all indices use the same schema. This allows for independend indexing lifecycles per content source/type, but also for search queries spanning multiple indexes (e. g. docs and handbook).

For example, for docs content (coming from a HUGO site), we use the `hugo` subcommand and configure it with the right source git repository (giantswarm/docs) to index to an index with a unique name.

The indexers are designed to be executed as recurring batch jobs (Kubernetes Cronjob).

When executed, the first task is to determine what the index already holds.

The `blog` indexer answers that from the index name, which is a static prefix plus the date and time of the last modification seen in blog articles. A name matching the source means there is nothing to do.

The `hugo` indexer keeps that state inside the index instead, in the `_meta` object of its mapping:

    "_meta": {
      "last_indexed_commit": "0e45d8fc48a949604a8c8b2820fb3c61b67d15ae",
      "index_fingerprint": "a3f1c0d9e2b47856"
    }

`last_indexed_commit` is the commit of the source repository the index is current with. `index_fingerprint` is a digest of everything that decides what the index holds: the settings and the mapping it was created with, the way a page is turned into a record, and the repository, branch and content subfolder it was read from. The installed version of each library the extraction depends on is part of it too, because an upgrade of one of those can change what a page becomes as much as our own rules can.

If that commit is the newest one on the source branch, there is nothing to do and the command finishes with a success exit code.

Otherwise the indexer clones the repository and asks git what changed between the two commits. A page that was added or modified is written over the record it had, a page that was deleted loses its record, and nothing else is touched. A one-line fix to one page rewrites one record rather than all of them. The state in `_meta` only moves to the new commit once every change landed, so a run that fails applies the same range again.

Several files lead to one uri, so `foo.md`, `foo/_index.md` and `foo/index.md` all render `/foo/`. Two things follow from that. A page that moves between two of them arrives as a delete and an add of the same uri, and the delete is skipped, because the record it names is the one the add has just written. And a file that is deleted while another one still renders its uri keeps its record: the checkout is asked whether any file still leads there, and that file is read into the index instead.

A page the indexer cannot read loses its record as well, because a full build would leave such a page out and search would otherwise answer with content the page no longer carries. How many records one range may take out is capped at a share of the index, not of the range. A range says nothing about how much of the documentation is missing, and one unreadable page in a one-page commit is the whole range. A single removal is always allowed, since one page is never bulk damage.

Four things send a run to building the whole index instead:

- No index carries the alias yet, which is the first run.
- The index carries no state, which is what an index built before this indexer could update one looks like.
- The fingerprint differs from the one the indexer would give an index today. Settings and mappings cannot be changed on an index that already exists, and a run visits only the pages a commit touched, so neither a schema change nor a change to the extraction rules would otherwise reach the rest of the index. A full build is the only way. Deleting the index the alias points at is no longer needed for that, and costs the source its search results until the run finishes.
- The index is more than a week old. A build creates a new index and an update writes into the one already there, so how old an index is says when the whole source was last read into it. An update visits only the pages a commit touched, so a record that drifted from its page, because a run could not read the file or git named its path in a form the diff parser skips, would stay wrong until somebody edits that page. Reading everything now and then brings the index back to what the source says.

A full build also happens in two cases where an update cannot be trusted with the answer. One is git being unable to compare the two commits, which is what a rewritten history on the source repository looks like from here, or a stored commit that is not a commit id at all. The other is a range that would take more out of the index than the cap allows. A build decides the same question with the whole checkout in hand: pages that really were deleted produce a correct smaller index, while a source that stopped being readable runs into the ceiling on skipped pages that a build already has, and a build that stops there has written nothing into the index that is in service.

A refused update is not quite a no-op, though. Whether a page can be read is only known once it has been tried, so by the time the cap is weighed the pages that could be read have already been written over their old records. What the cap protects is the removals and the state: no record is taken out, `last_indexed_commit` stays where it was, and a later run applies the same range again.

A full build creates an index named after the alias and the commit it was built from, for example

    docs-0e45d8fc48a949604a8c8b2820fb3c61b67d15ae

and writes every page into it. That name says which commit produced the index, not what the index is current with, because later runs write into it in place. `_meta` is the only place the current state lives. When the live index already carries that name, which is the case for a build the fingerprint or the age asked for rather than a new commit, the fingerprint is appended to it, so the build has somewhere to go and the alias switch retires the old one as usual.

Two kinds of failure can happen while an index is being written to, and they are handled differently. A page the indexer cannot turn into a record, such as one whose front matter does not parse or one it cannot read, affects that page only. The run logs it, counts it and carries on, so one broken document does not keep every other page out of search. The page is left out of the index, and an update removes the record it had, because a record no page backs any more would answer searches with content the page no longer carries. A page that carries no front matter at all is not one of these: Hugo renders it, so it keeps its record.

A full build that skips more than a tenth of the pages it found fails instead: that many broken pages is a sign of something systemic, and publishing an index that is missing that much content is worse than leaving the previous index in service until someone looks. No such ceiling applies to an update, which asks what a commit range did rather than what share of the documentation is missing.

Any other failure, such as an OpenSearch write that fails or a connection that drops, says nothing about one page and leaves the whole index untrustworthy. The run reports it and exits non-zero, so the CronJob shows it as failed. Nothing is published: the alias does not move and the state in `_meta` does not advance, so a later run does the same work again. An index a full build was filling carries no alias, which is what a later run collects. No manual cleanup is needed.

A full build finishes by creating an index alias. For example, for the index named `docs-0e45d8fc...` an alias `docs` is created. If an alias with the same name existed before (which should be the normal case), the alias is replaced with one pointing to the new index. Outdated indexes (those without an alias) are finally deleted.

The index aliases are crucial to allow for query API calls to remain unchanged while the index names change frequently.
