import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from bs4 import BeautifulSoup
from opensearchpy import OpenSearch

# Common settings for all opensearch indexes
index_settings = {
    "index": {
        "number_of_shards": 1,
        "analysis": {
            "analyzer": {
                # 'trigram' and 'reverse' analyzers needed for phrase suggester. See mappings/hugo.json.
                "trigram": {
                    "type": "custom",
                    "tokenizer": "standard",
                    "filter": ["lowercase", "shingle"],
                },
                "reverse": {
                    "type": "custom",
                    "tokenizer": "standard",
                    "filter": ["lowercase", "reverse"],
                },
                # 'edge_ngram_index' indexes word prefixes for partial-word search.
                # See the 'prefix' sub-field in mappings/hugo.json and mappings/blog.json.
                "edge_ngram_index": {
                    "type": "custom",
                    "tokenizer": "standard",
                    "filter": ["lowercase", "edge_ngram_3_15"],
                },
            },
            "filter": {
                # 'shingle' filter needed by 'trigram' analyzer.
                "shingle": {
                    "type": "shingle",
                    "min_shingle_size": 2,
                    "max_shingle_size": 3,
                },
                # 'edge_ngram_3_15' filter needed by 'edge_ngram_index' analyzer.
                # preserve_original keeps the whole token so a word longer than
                # max_gram still matches exactly on the prefix field.
                "edge_ngram_3_15": {
                    "type": "edge_ngram",
                    "min_gram": 3,
                    "max_gram": 15,
                    "preserve_original": True,
                },
            },
        },
    }
}


def html2text(html: str) -> str:
    """
    Return the plain text (UTF-8) representation of the given HTML
    """
    parser = BeautifulSoup(html, features="html.parser")
    return "".join(parser.find_all(string=True))


class PageError(Exception):
    """
    One page could not be turned into a record, because of the page itself: a
    file that cannot be read, front matter that does not parse. It affects that
    page only, so a run skips it and carries on, and one broken document does
    not keep every other page out of search.

    Every other failure, such as an OpenSearch write that fails or a connection
    that drops, says nothing about one page. The index cannot be trusted after
    it, so the run fails before it moves the alias.
    """


# Skipping a page is normal. Skipping a large share of them is not: whatever is
# wrong is systemic, and publishing an index that is missing that much content
# is worse than leaving the previous one in service until someone looks.
MAX_SKIPPED_SHARE = 0.1


def too_many_skipped(skipped: int, total: int) -> bool:
    """
    Report whether a run skipped more of the pages it found than the ceiling
    allows. A run that found nothing skipped nothing.
    """
    return skipped > total * MAX_SKIPPED_SHARE


def too_many_removed(removed: int, live_total: int) -> bool:
    """
    Report whether an update would take more out of the live index than the
    ceiling allows.

    The share is of the index, not of the commit range. A range says nothing
    about how much of the documentation is missing, and one unreadable page in
    a one-page commit is the whole range, so failing on that would wedge the
    indexer. A change that makes a large part of the source unreadable is a
    different thing, and this is what catches it.

    One removal is always allowed, because a single page is never bulk damage
    and a small source would otherwise be wedged by one broken page.
    """
    return removed > max(1, live_total * MAX_SKIPPED_SHARE)


# An index carries no alias until the very last step of a run, so "unaliased" on
# its own cannot tell a leftover from an index a run is still filling. The jobs
# are capped at 600s (activeDeadlineSeconds), so nothing older than this can
# still be in flight.
IN_FLIGHT_GRACE = timedelta(minutes=15)


def index_created_at(entry: dict[str, Any]) -> datetime:
    """
    Creation date from an index entry as returned by indices.get().
    """
    return datetime.fromtimestamp(
        int(entry["settings"]["index"]["creation_date"]) / 1000, tz=timezone.utc
    )


def index_may_be_in_flight(es: OpenSearch, index_name: str) -> bool:
    """
    Report whether another run may still be filling this index. Deleting one
    that is in flight is destructive out of proportion to the gain: the run that
    owns it keeps writing, OpenSearch recreates it by auto-create with dynamic
    mappings and default settings, and that run then puts the live alias on it.
    """
    entry = es.indices.get(index=index_name)[index_name]
    return datetime.now(timezone.utc) - index_created_at(entry) < IN_FLIGHT_GRACE


def index_is_complete(es: OpenSearch, alias: str, index_name: str) -> bool:
    """
    Report whether the index is complete. The alias is moved as the very last
    step of a run, so an index that no alias points at is one an unfinished run
    left behind, however many documents it holds.
    """
    return bool(es.indices.exists_alias(name=alias, index=index_name))


def switch_alias(es: OpenSearch, alias: str, index_name: str) -> None:
    """
    Move alias to index_name in one atomic step, then delete the indices it
    pointed at before. Removing and adding separately would leave the alias
    missing entirely if the run is killed in between.
    """
    previous: list[str] = []
    if es.indices.exists_alias(name=alias):
        previous = [i for i in es.indices.get_alias(name=alias) if i != index_name]

    actions: list[dict[str, Any]] = [
        {"remove": {"index": i, "alias": alias}} for i in previous
    ]
    actions.append({"add": {"index": index_name, "alias": alias}})

    logging.info(f"Moving alias {alias} to index {index_name}")
    es.indices.update_aliases(body={"actions": actions})

    for old_index in previous:
        logging.info(f"Deleting previous index {old_index}")
        try:
            es.indices.delete(index=old_index)
        except Exception:
            logging.error(f"Could not delete index {old_index}")


def prune_incomplete_indices(
    es: OpenSearch, alias: str, suffix_pattern: str, keep: str
) -> None:
    """
    Delete indices of this index set that no alias points at, except keep. Each
    one is a leftover of a run that never reached the alias switch. suffix_pattern
    matches what an indexer appends to alias, so deletion cannot reach an index
    created by anything else, and indices young enough to still be in flight are
    left alone.
    """
    own = re.compile(rf"{re.escape(alias)}-{suffix_pattern}")
    indices = es.indices.get(index=f"{alias}-*", ignore_unavailable=True)
    now = datetime.now(timezone.utc)

    for name, entry in indices.items():
        if name == keep or entry.get("aliases") or not own.fullmatch(name):
            continue

        if now - index_created_at(entry) < IN_FLIGHT_GRACE:
            logging.info(f"Leaving {name} alone, a run may still be filling it")
            continue

        logging.warning(f"Deleting incomplete index {name} left by an earlier run")
        try:
            es.indices.delete(index=name)
        except Exception:
            logging.error(f"Could not delete index {name}")
