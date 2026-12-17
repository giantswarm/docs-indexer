from bs4 import BeautifulSoup
from datetime import datetime, timedelta, timezone
from opensearchpy import OpenSearch
from opensearchpy.exceptions import NotFoundError
from markdown import markdown
from subprocess import call, CalledProcessError, check_output, DEVNULL, STDOUT
import hashlib
import json
import logging
import os
import re
import shutil
import sys
import time
import urllib3
import yaml
from random import uniform
from typing import Any, Literal

try:
    from yaml import CLoader as Loader
except ImportError:
    print("WARNING: Using pure python YAML without accelaration of C libraries")
    from yaml import Loader

from common import html2text
from common import index_is_complete as _index_is_complete
from common import index_may_be_in_flight
from common import index_settings
from common import PageError
from common import prune_incomplete_indices as _prune_incomplete_indices
from common import switch_alias as _switch_alias
from common import too_many_skipped

OPENSEARCH_ENDPOINT = os.getenv("OPENSEARCH_ENDPOINT")
REPOSITORY_BRANCH = os.getenv("REPOSITORY_BRANCH", "main")
REPOSITORY_SUBFOLDER = os.getenv("REPOSITORY_SUBFOLDER")
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN")
BASE_URL = os.getenv("BASE_URL")
REPOSITORY_HANDLE = os.getenv("REPOSITORY_HANDLE")
INDEX_NAME = os.getenv("INDEX_NAME")
TYPE_LABEL = os.getenv("TYPE_LABEL")
WORKDIR = os.getenv("WORKDIR", "/home/indexer")

# Path to markdown files
SOURCE_PATH = f"{WORKDIR}/gitcache"

with open("mappings/hugo.json", "rb") as f:
    DOCS_INDEX_MAPPING = json.load(f)

REPOSITORY_URL = f"https://github.com/{REPOSITORY_HANDLE}.git"
if GITHUB_TOKEN is not None:
    REPOSITORY_URL = f"https://user:{GITHUB_TOKEN}@github.com/{REPOSITORY_HANDLE}.git"


# The date to use if the source does not provide a document
# published/last modified date
DEFAULT_DATE = datetime(1900, 1, 1, 0, 0, 0)

# Matches Hugo shortcode tags in both delimiter styles: {{< ... >}} and
# {{% ... %}}, including opening, closing (with leading /) and parameterized
# forms. Only the tag itself is matched, so any content it wraps is kept.
SHORTCODE_RE = re.compile(r"\{\{[<%]/?.*?[%>]\}\}")


def make_github_api_request(
    url: str,
    token: str | None = None,
    max_retries: int = 3,
    base_delay: float = 1.0,
) -> tuple[bool, dict[str, Any] | None, int]:
    """
    Make a GitHub API request with retry logic and proper error handling.

    Args:
        url: The API endpoint URL
        token: GitHub token for authentication (optional)
        max_retries: Maximum number of retry attempts
        base_delay: Base delay for exponential backoff in seconds

    Returns:
        tuple: (success: bool, response_data: dict or None, status_code: int)
    """
    http = urllib3.PoolManager()
    headers = {}

    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
        logging.info(f"Making authenticated GitHub API request to {url}")
    else:
        logging.info(f"Making unauthenticated GitHub API request to {url}")

    for attempt in range(max_retries + 1):
        try:
            req = http.request("GET", url, headers=headers)

            if req.status == 200:
                data = json.loads(req.data.decode())
                return True, data, req.status
            elif req.status == 403:
                # Check if it's a rate limit issue
                reset_time = req.headers.get("X-RateLimit-Reset")
                remaining = req.headers.get("X-RateLimit-Remaining", "0")

                if remaining == "0" and reset_time:
                    reset_timestamp = int(reset_time)
                    current_time = int(time.time())
                    wait_time = reset_timestamp - current_time + 1

                    if (
                        wait_time > 0 and wait_time < 3600
                    ):  # Don't wait more than 1 hour
                        logging.warning(
                            f"GitHub API rate limit exceeded. Waiting {wait_time} seconds until reset."
                        )
                        time.sleep(wait_time)
                        continue

                logging.error("GitHub API returned 403 Forbidden. This might indicate:")
                logging.error("- Invalid or expired GitHub token")
                logging.error("- Insufficient permissions for the repository")
                logging.error(f"- Rate limit exceeded (remaining: {remaining})")

                if attempt < max_retries:
                    delay = base_delay * (2**attempt) + uniform(0, 1)
                    logging.info(
                        f"Retrying in {delay:.2f} seconds... (attempt {attempt + 1}/{max_retries})"
                    )
                    time.sleep(delay)
                    continue

                return False, None, req.status
            elif req.status >= 500:
                # Server errors - retry with exponential backoff
                if attempt < max_retries:
                    delay = base_delay * (2**attempt) + uniform(0, 1)
                    logging.warning(
                        f"GitHub API server error (status {req.status}). Retrying in {delay:.2f} seconds... (attempt {attempt + 1}/{max_retries})"
                    )
                    time.sleep(delay)
                    continue

                logging.error(
                    f"GitHub API server error (status {req.status}) after {max_retries} retries"
                )
                return False, None, req.status
            else:
                # Other client errors (4xx) - don't retry
                logging.error(f"GitHub API client error (status {req.status})")
                return False, None, req.status

        except Exception as e:
            if attempt < max_retries:
                delay = base_delay * (2**attempt) + uniform(0, 1)
                logging.warning(
                    f"GitHub API request failed with exception: {e}. Retrying in {delay:.2f} seconds... (attempt {attempt + 1}/{max_retries})"
                )
                time.sleep(delay)
                continue
            else:
                logging.error(
                    f"GitHub API request failed after {max_retries} retries: {e}"
                )
                return False, None, 0

    return False, None, 0


def clone_repo(repo_url: str, branch: str, target_path: str) -> str | Literal[False]:
    """
    Create a clone with complete history of a git repository using a certain branch/tag in
    a given target folder. If the target folder exists, it will be removed
    first and then created again.
    """
    logging.info(f"Cloning git repository to {target_path}")

    # repo name from URL
    (reponame, _) = os.path.basename(repo_url).split(".")

    if os.path.exists(target_path):
        shutil.rmtree(target_path)

    os.makedirs(target_path, exist_ok=True)

    cmd = ["git", "clone", "-q", "-b", branch, repo_url, target_path]
    returncode = call(cmd)

    # check success
    if returncode > 0:
        return False

    # Get the commit SHA we checked out
    sha = check_output(
        ["git", "-C", f"{target_path}/.git", "rev-parse", "HEAD"],
        stderr=STDOUT,
        shell=False,
    )

    return sha.decode().strip()


def get_last_modified(path: str) -> dict[str, datetime]:
    """
    Traverses a git repository clone under the given path and
    returns a dict of last modified dates, based on the last
    commit to each Markdown file. This requires a git repo clone
    with full history (no shallow clone).
    """
    out: dict[str, datetime] = {}

    logging.info(f"Path is {path}")

    # One walk of the history, newest commit first, so the first time a file
    # appears is its last modification. Asking git per file costs a full history
    # walk each time, which does not finish in the job's deadline.
    log = check_output(
        [
            "git",
            "-C",
            path,
            "-c",
            "core.quotepath=false",
            "log",
            "--no-renames",
            "--name-only",
            "--format=%x00%ct",
        ],
        shell=False,
    ).decode(errors="replace")

    # %x00 starts each record, so a record is a commit timestamp followed by the
    # paths that commit touched. Merge commits contribute no paths.
    for record in log.split("\0"):
        lines = record.strip("\n").split("\n")
        if not lines[0]:
            continue

        committed_date = datetime.fromtimestamp(int(lines[0]))
        for file_path in lines[1:]:
            if file_path.endswith(".md") and file_path not in out:
                out[file_path] = committed_date

    return out


# Directories HUGO renders no pages from. The walk below prunes them, and
# is_page() applies the same rule to the paths a commit range names.
PRUNED_DIRS = (".git", "img")


def page_record(content_path: str, file_path: str) -> dict[str, Any]:
    """
    The record describing one Markdown file under content_path:

        path: list of logical uri path elements
        uri: URI of the final rendered page as string
        file_path: physical path of the file, as valid from within this script

    A page a commit deleted has to carry the uri it was indexed under, and the
    file itself is gone by then, so the uri is derived from the path alone and
    both callers go through here.
    """
    segments = file_path[len(content_path) + 1 :].split(os.sep)
    filename = segments.pop()

    if filename not in ("index.md", "_index.md"):
        # append name of file (without suffix) as last uri segment
        segments.append(filename[:-3])

    uri = "/" + "/".join(segments) + "/"
    uri = uri.replace("//", "/")

    # HUGO converts mixed case file and folder names to lowercase
    return {"path": segments, "uri": uri.lower(), "file_path": file_path}


def is_page(content_path: str, file_path: str) -> bool:
    """
    Whether get_pages() would return this file, decided from the path alone.
    """
    if not file_path.endswith(".md"):
        return False
    if not file_path.startswith(content_path + os.sep):
        return False

    directories = file_path[len(content_path) + 1 :].split(os.sep)[:-1]
    return not any(directory in PRUNED_DIRS for directory in directories)


def get_pages(root_path: str) -> list[dict[str, Any]]:
    """
    Reads the HUGO content folder structure and returns a list of records, one
    per page, as page_record() describes them.
    """
    logging.info("Getting pages from %s" % root_path)
    pages = []
    for root, dirs, files in os.walk(root_path):
        for pruned in PRUNED_DIRS:
            if pruned in dirs:
                dirs.remove(pruned)

        for filename in files:
            if filename.endswith(".md"):
                pages.append(page_record(root_path, root + os.sep + filename))

    return pages


def changed_pages(
    repo_path: str, content_path: str, old_sha: str, new_sha: str
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]] | None:
    """
    What one commit range did to the pages, as (changed, removed) records.
    Changed covers added and modified pages, removed the deleted ones.

    Returns None when git cannot compare the two commits, which is what a
    rewritten history on the source repository looks like from here. The caller
    builds the index again from scratch then.
    """
    try:
        diff = check_output(
            [
                "git",
                "-C",
                repo_path,
                "-c",
                "core.quotepath=false",
                "diff",
                "--no-renames",
                "--name-status",
                f"{old_sha}..{new_sha}",
            ],
            stderr=DEVNULL,
            shell=False,
        ).decode(errors="replace")
    except CalledProcessError:
        return None

    changed: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []

    # A rename reaches this as a delete and an add, because --no-renames keeps
    # the two apart, and the old uri has to be removed either way.
    for line in diff.splitlines():
        status, _, relative = line.partition("\t")
        file_path = repo_path + os.sep + relative
        if not is_page(content_path, file_path):
            continue

        record = page_record(content_path, file_path)
        if status.startswith("D"):
            removed.append(record)
        else:
            changed.append(record)

    return changed, removed


def markdown_to_html(markdown_text: str) -> str:
    """expects markdown unicode"""
    # Strip Hugo shortcode tags (e.g. {{< tabs >}}, {{% steps %}}) before
    # conversion so they don't leak into the indexed text. Content wrapped
    # by a shortcode is preserved and parsed as regular Markdown.
    markdown_text = SHORTCODE_RE.sub("", markdown_text)

    # Extensions:
    # - 'fenced_code' parses triple-backtick code blocks, so a language
    #   indicator (e.g. ```nohighlight) ends up as a CSS class on the <code>
    #   element instead of leaking into the text.
    # - 'tables' parses Markdown tables into <table> markup, so the cell
    #   separators (| and ---) don't leak into the indexed text.
    # - 'attr_list' parses explicit heading anchors (e.g. ## Title {#types})
    #   into an id attribute, so the {#...} syntax doesn't leak into the text.
    return markdown(markdown_text, extensions=["fenced_code", "tables", "attr_list"])


def markdown_to_text(markdown_text: str) -> str:
    """expects markdown unicode"""
    return html2text(markdown_to_html(markdown_text))


# The heading levels that get their own field. H1 is left out because HUGO
# renders the front matter title as the page's H1, and that is already indexed
# as 'title'. H4 and below are left out because they are mostly parameter and
# field names, which are worth what the body around them is worth.
HEADING_TAGS = ["h2", "h3"]

# Matches the ordinal prefix of a heading in a walkthrough, as in
# "Step 2: Configure ...". It says nothing about what the step does and it
# repeats across the documentation, so it only dilutes the field.
STEP_PREFIX_RE = re.compile(r"^step\s+\d+\s*[:.)]\s*", re.IGNORECASE)

# Headings that name a section's role in the page rather than its subject.
# They repeat across the documentation, so indexing them would make every page
# carrying one a match for a query about any of them, which is the dilution
# this field exists to avoid. What such a section is about is in the page title
# and in the body either way. Compared against the whole heading, lowercased,
# so a heading that qualifies one of these words is kept.
GENERIC_HEADINGS = {
    "background",
    "conclusion",
    "example",
    "examples",
    "faq",
    "frequently asked questions",
    "further reading",
    "introduction",
    "more information",
    "next steps",
    "notes",
    "overview",
    "prerequisites",
    "references",
    "related topics",
    "requirements",
    "see also",
    "steps",
    "summary",
    "usage",
}


def extract_headings(markdown_text: str) -> list[str]:
    """
    Return the page's section headings, in the order they appear.

    Read from the rendered HTML rather than the Markdown source, so that a '#'
    inside a fenced code block is not mistaken for a heading, and the explicit
    anchor syntax ('## Title {#anchor}') has already become an id attribute.
    """
    soup = BeautifulSoup(markdown_to_html(markdown_text), features="html.parser")

    headings: list[str] = []
    for element in soup.find_all(HEADING_TAGS):
        heading = " ".join(element.get_text().split())
        heading = STEP_PREFIX_RE.sub("", heading).strip()
        if heading and heading.lower() not in GENERIC_HEADINGS:
            headings.append(heading)

    return headings


def get_front_matter(
    source_text: str, path: str
) -> tuple[dict[str, Any] | None, str | None, list[str] | None]:
    """
    Tries to find front matter in the beginning of the document and
    then returns a tuple (frontmatter (dict), text, headings). The headings
    are read here because this is where the body is separated from the front
    matter, which otherwise parses as Markdown of its own.

    Returns (None, None, None) for a page that carries no front matter at all,
    which Hugo renders all the same. Raises PageError when front matter is
    there but does not parse.
    """
    data = {"title": ""}

    # Try YAML front matter
    matches = list(re.finditer(r"(---)\n", source_text))
    if len(matches) >= 2:
        front_matter_start = matches[0].start(1)
        front_matter_end = matches[1].start(1)
        try:
            data = yaml.load(
                source_text[(front_matter_start + 3) : front_matter_end], Loader=Loader
            )
        except Exception as e:
            raise PageError(f"front matter of {path} does not parse: {e}") from e

        body = source_text[(front_matter_end + 3) :]
        text = markdown_to_text(body)
        headings = extract_headings(body)

        # use description as fall back for body on otherwise empty pages
        if text.strip() == "" and "description" in data:
            text = data["description"]

        return (data, text.strip(), headings)

    return (None, None, None)


def index_page(
    es: OpenSearch,
    root_path: str,
    path: str,
    breadcrumb: list[str],
    uri: str,
    index: str,
    last_modified: dict[str, datetime],
) -> None:
    """
    Send one HUGO page to opensearch. Arguments:

    es:         opensearchpy.OpenSearch client instance
    root_path:  Root path of the content repository
    path:       File path
    breadcrumb: structured path (list of segments)
    uri:        The URI
    index:      OpenSearch index to write to

    Raises PageError when the page itself cannot be turned into a record. An
    OpenSearch failure propagates, because it says nothing about this page.
    """
    try:
        with open(path, "r") as file_handler:
            source_text_unicode = file_handler.read()
    except OSError as e:
        raise PageError(f"{path} cannot be read: {e}") from e

    try:
        data, text, headings = get_front_matter(source_text_unicode, path)
    except PageError:
        raise
    except Exception as e:
        raise PageError(f"{path} cannot be parsed: {e}") from e

    if data is None:
        # No front matter at all. Hugo renders the page, so it keeps its record
        # with what the path gives, which is what it had before.
        data = {}

    if BASE_URL is None:
        raise RuntimeError("Environment variable BASE_URL must be set")

    data["type"] = TYPE_LABEL
    data["uri"] = uri
    data["url"] = BASE_URL + uri
    data["breadcrumb"] = breadcrumb
    data["body"] = text
    data["headings"] = headings or []

    relative_path = path[len(root_path + "/") :]
    data["date"] = last_modified.get(relative_path, DEFAULT_DATE.isoformat() + "+00:00")

    # catch-all text field
    data["text"] = ""
    if "title" in data:
        data["text"] = data["title"]

    if text is not None:
        data["text"] += " " + text

    data["text"] += " " + uri
    data["text"] += " " + " ".join(breadcrumb)

    # set main/sub categories "breadcrumb_<i>"
    for i in range(1, len(breadcrumb) + 1):
        data["breadcrumb_%d" % i] = breadcrumb[i - 1]

    es.index(index=index, id=uri, body=data)


def read_crd(path: str) -> Any:
    with open(path, "rb") as crdfile:
        crd = yaml.load(crdfile, Loader=Loader)
        return crd


def collect_properties_text(schema_dict: dict[str, Any]) -> list[str]:
    """
    Recurses into an OpenAPIv3 hierarchy and returns property data valueable for full text indexing.
    That's mainly the property name and a description, if present.
    """
    ret = []
    if "description" in schema_dict:
        ret.append(schema_dict["description"])
    if "properties" in schema_dict:
        for prop in schema_dict["properties"].keys():
            ret.append(prop)
            ret.extend(collect_properties_text(schema_dict["properties"][prop]))
    return ret


def index_is_complete(es: OpenSearch, index_name: str) -> bool:
    return _index_is_complete(es, str(INDEX_NAME), index_name)


def check_index(es: OpenSearch, index_name: str) -> None:
    """
    Exit without indexing if the index for this commit is already complete.
    An incomplete index is deleted, so this run indexes into a fresh one.
    """
    if not es.indices.exists(index=index_name):
        return

    if index_is_complete(es, index_name):
        logging.info(f"Index {index_name} already exists and is complete.")
        sys.exit()

    if index_may_be_in_flight(es, index_name):
        logging.info(
            f"Index {index_name} was created recently, so another run is "
            "probably still filling it. Leaving it alone."
        )
        sys.exit()

    logging.warning(
        f"Index {index_name} exists but no {INDEX_NAME} alias points at it, "
        "so it is incomplete. Deleting it and indexing again."
    )
    es.indices.delete(index=index_name)


def ensure_index(es: OpenSearch, index_name: str) -> None:
    es.indices.create(
        index=index_name,
        body={"settings": index_settings, "mappings": DOCS_INDEX_MAPPING},
    )


# Indices this indexer creates are named after the alias plus the commit they
# were built from. That commit is not what the index is current with, because
# later runs write changes into it in place. _meta carries the current state.
# A build that cannot use that name, because the live index already has it,
# appends the fingerprint, so pruning has to recognise both forms.
INDEX_SUFFIX_PATTERN = r"[0-9a-f]{40}(?:-[0-9a-f]{16})?"


def prune_incomplete_indices(es: OpenSearch, keep: str) -> None:
    _prune_incomplete_indices(es, str(INDEX_NAME), INDEX_SUFFIX_PATTERN, keep)


def switch_alias(es: OpenSearch, index_name: str) -> None:
    _switch_alias(es, str(INDEX_NAME), index_name)


# Bump this when the way a page becomes a record changes: the shortcode or
# heading rules, the Markdown conversion, the fields index_page() writes. A run
# visits only the pages a commit touched, so nothing else would carry such a
# change to the rest of the index.
EXTRACTION_VERSION = 1


def index_fingerprint() -> str:
    """
    A digest of everything that decides what an index holds: the settings and
    mappings it is created with, and the way a page is turned into a record.

    A run writes into the live index rather than building a new one, so a
    change to any of these would otherwise reach only the pages some later
    commit happens to touch. An index whose fingerprint differs is built again,
    which is the only way such a change reaches the whole of search.
    """
    canonical = json.dumps(
        {
            "settings": index_settings,
            "mappings": DOCS_INDEX_MAPPING,
            "extraction": EXTRACTION_VERSION,
            "base_url": BASE_URL,
            "type_label": TYPE_LABEL,
        },
        sort_keys=True,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()[:16]


def live_index(es: OpenSearch) -> str | None:
    """
    The index the alias points at, or None before the first run finished.
    """
    if not es.indices.exists_alias(name=str(INDEX_NAME)):
        return None

    return next(iter(es.indices.get_alias(name=str(INDEX_NAME))), None)


def read_meta(es: OpenSearch, index_name: str) -> dict[str, Any]:
    mapping: dict[str, Any] = es.indices.get_mapping(index=index_name)
    meta: dict[str, Any] = mapping[index_name]["mappings"].get("_meta", {})
    return meta


def write_meta(es: OpenSearch, index_name: str, meta: dict[str, Any]) -> None:
    """
    Store the index state. The whole object is replaced rather than merged, so
    the caller passes the one it read, changed.
    """
    es.indices.put_mapping(index=index_name, body={"_meta": meta})


# How long an index may go without being built in full. An update visits only
# the pages a commit touched, so a record that drifted from its page, because
# a run could not read the file or git named its path in a form the diff
# parser skips, would stay wrong for as long as nobody edits that page. A build
# every so often brings the whole index back to what the source says.
REBUILD_AFTER = timedelta(days=7)


def last_full_build(meta: dict[str, Any]) -> datetime | None:
    """
    When this index was last built in full, or None when it does not say.
    """
    stamp = meta.get("last_full_build")
    if not stamp:
        return None

    try:
        built = datetime.fromisoformat(str(stamp))
    except ValueError:
        logging.warning(f"Cannot read last_full_build {stamp!r} as a date.")
        return None

    # A stamp this indexer wrote carries an offset. One that does not came
    # from somewhere else, and UTC is the reading that cannot be early.
    if built.tzinfo is None:
        built = built.replace(tzinfo=timezone.utc)

    return built


def indexed_state(es: OpenSearch, index_name: str) -> str | None:
    """
    The commit this index is current with, or None when it cannot be brought up
    to date in place and has to be built again.
    """
    meta = read_meta(es, index_name)

    if "index_fingerprint" not in meta:
        logging.info(
            f"Index {index_name} carries no state, which is what an index "
            "built before this indexer could update one looks like. It has to "
            "be built again."
        )
        return None

    if meta["index_fingerprint"] != index_fingerprint():
        logging.info(
            f"Index {index_name} was built with different settings, mappings "
            "or extraction rules, so it has to be built again."
        )
        return None

    built = last_full_build(meta)
    if built is None:
        logging.info(
            f"Index {index_name} does not say when it was last built in full, "
            "so it is built again."
        )
        return None

    age = datetime.now(timezone.utc) - built
    if age > REBUILD_AFTER:
        logging.info(
            f"Index {index_name} was last built in full {age.days} days ago, "
            "so it is built again to pick up whatever an update missed."
        )
        return None

    commit = meta.get("last_indexed_commit")
    return str(commit) if commit else None


def delete_page(es: OpenSearch, index_name: str, uri: str) -> None:
    """
    Remove a page's record. A page that was skipped when it was added has no
    record to remove, which is not a failure.
    """
    try:
        es.delete(index=index_name, id=uri)
    except NotFoundError:
        logging.info(f"No record to remove for {uri}")


def index_pages(
    es: OpenSearch,
    index_name: str,
    repo_path: str,
    pages: list[dict[str, Any]],
    last_modified: dict[str, datetime],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """
    Write these pages to the index and return (written, skipped). A skipped
    page is one the indexer could not turn into a record. Any other failure
    says the index cannot be trusted and is left to the caller.
    """
    written: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    for page in pages:
        try:
            index_page(
                es,
                repo_path,
                page["file_path"],
                page["path"],
                page["uri"],
                index_name,
                last_modified,
            )
        except PageError as e:
            logging.warning(f"Skipping page {page['uri']}: {e}")
            skipped.append(page)
        else:
            written.append(page)

    return written, skipped


def build_index(
    es: OpenSearch,
    sha: str,
    repo_path: str,
    pages: list[dict[str, Any]],
    last_modified: dict[str, datetime],
    live: str | None = None,
) -> None:
    """
    Build the whole index and put the alias on it. This is what the first run
    does, and what any later run falls back to when the live index cannot be
    brought up to date in place.
    """
    index_name = f"{INDEX_NAME}-{sha}"

    if index_name == live:
        # The live index was built from this very commit, and a build is the
        # only way to apply what changed, so it cannot be skipped as complete.
        # Build beside it under a name the alias switch retires afterwards.
        index_name = f"{index_name}-{index_fingerprint()}"

    check_index(es, index_name)
    ensure_index(es, index_name)

    written, skipped = index_pages(es, index_name, repo_path, pages, last_modified)
    logging.info(f"Indexed {len(written)} pages, skipped {len(skipped)}")

    if too_many_skipped(len(skipped), len(pages)):
        logging.error(
            f"Skipped {len(skipped)} of {len(pages)} pages, more than the "
            "ceiling allows. Leaving the previous index in service."
        )
        sys.exit(1)

    # The state is written before the alias moves, so an index that search can
    # reach always says what it holds.
    write_meta(
        es,
        index_name,
        {
            "last_indexed_commit": sha,
            "index_fingerprint": index_fingerprint(),
            "last_full_build": datetime.now(timezone.utc).isoformat(),
        },
    )
    switch_alias(es, index_name)


def update_index(
    es: OpenSearch,
    index_name: str,
    sha: str,
    repo_path: str,
    changed: list[dict[str, Any]],
    removed: list[dict[str, Any]],
    last_modified: dict[str, datetime],
) -> None:
    """
    Apply one commit range to the live index. The state only moves once every
    change landed, so a run that fails applies the same range again.

    No ceiling applies here. It asks what share of the documentation is
    missing, and a commit range says nothing about that.
    """
    written, skipped = index_pages(es, index_name, repo_path, changed, last_modified)

    # Several files lead to one uri, so a page that moved between two of them,
    # foo.md becoming foo/_index.md for instance, arrives as a delete and an
    # add of the same uri. Removing what was just written would lose the page.
    live_uris = {page["uri"] for page in written}

    # A page the indexer cannot read would otherwise keep the record it had
    # before, and search would answer with content the page no longer carries.
    # A rebuild leaves such a page out, so this does too.
    deleted = 0
    for page in removed + skipped:
        if page["uri"] in live_uris:
            continue
        delete_page(es, index_name, page["uri"])
        deleted += 1

    logging.info(f"Wrote {len(written)} pages to {index_name} and removed {deleted}")

    meta = read_meta(es, index_name)
    meta["last_indexed_commit"] = sha
    write_meta(es, index_name, meta)


def run() -> None:
    """
    Main function executing docs and api-spec indexing
    """
    url = (
        f"https://api.github.com/repos/{REPOSITORY_HANDLE}/commits/{REPOSITORY_BRANCH}"
    )

    # Make GitHub API request with retry logic
    success, data, status_code = make_github_api_request(url, GITHUB_TOKEN)

    if not success or data is None:
        logging.error(
            f"Failed to get last commit SHA from GitHub API after retries. Status: {status_code}"
        )
        logging.error(f"Repository: {REPOSITORY_HANDLE}, Branch: {REPOSITORY_BRANCH}")
        if GITHUB_TOKEN is None:
            logging.error(
                "Consider setting GITHUB_TOKEN environment variable for authenticated requests"
            )
        sys.exit(1)

    logging.info(f"Last {REPOSITORY_HANDLE} commit SHA is {data['sha']}")

    if OPENSEARCH_ENDPOINT is None:
        logging.error("OPENSEARCH_ENDPOINT isn't configured.")
        sys.exit(1)

    # give opensearch some time
    time.sleep(3)

    es = OpenSearch(hosts=[OPENSEARCH_ENDPOINT])

    # Leftovers of runs that never reached the alias switch. The index a build
    # would create is kept, so this cannot collect one a build is filling.
    prune_incomplete_indices(es, keep=f"{INDEX_NAME}-{data['sha']}")

    live = live_index(es)
    last_indexed = indexed_state(es, live) if live is not None else None

    if last_indexed == data["sha"]:
        logging.info(f"Index {live} is up to date with {data['sha']}.")
        return

    # repo name from URL
    (reponame, _) = os.path.basename(REPOSITORY_URL).split(".")
    main_path = SOURCE_PATH + os.sep + reponame

    cloned_sha = clone_repo(REPOSITORY_URL, REPOSITORY_BRANCH, main_path)
    if cloned_sha is False:
        logging.error("ERROR: Could not clone docs repository.")
        logging.error(f"Repository URL: {REPOSITORY_URL}")
        logging.error(f"Branch: {REPOSITORY_BRANCH}")
        logging.error(f"Target path: {main_path}")
        if GITHUB_TOKEN is None:
            logging.error(
                "Note: No GitHub token configured. Private repositories require authentication."
            )
        sys.exit(1)

    content_path = main_path
    if REPOSITORY_SUBFOLDER is not None:
        content_path += os.sep + REPOSITORY_SUBFOLDER

    # The clone can carry a newer commit than the API reported a moment ago.
    if last_indexed == cloned_sha:
        logging.info(f"Index {live} is up to date with {cloned_sha}.")
        return

    # Only needed from here on, and it walks the whole history.
    last_modified = get_last_modified(main_path)

    try:
        if live is not None and last_indexed is not None:
            changes = changed_pages(main_path, content_path, last_indexed, cloned_sha)
            if changes is not None:
                changed, removed = changes
                update_index(
                    es, live, cloned_sha, main_path, changed, removed, last_modified
                )
                return

            logging.warning(
                f"Cannot read what changed between {last_indexed} and "
                f"{cloned_sha}, which is what a rewritten history looks like "
                "from here. Building the index again."
            )

        build_index(
            es, cloned_sha, main_path, get_pages(content_path), last_modified, live
        )
    except Exception as e:
        logging.error(f"Indexing failed: {e}")
        logging.error(
            "Nothing was published: the alias has not moved and the indexed "
            "state has not advanced, so a later run does this work again."
        )
        sys.exit(1)
