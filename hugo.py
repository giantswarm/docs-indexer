from bs4 import BeautifulSoup
from datetime import datetime
from opensearchpy import OpenSearch
from markdown import markdown
from subprocess import call, check_output, STDOUT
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


def get_pages(root_path: str) -> list[dict[str, Any]]:
    """
    Reads the HUGO content folder structure and returns a list of dicts, one per page.
    Each page dict has these keys:

        path: list of logical uri path elements
        uri: URI of the final rendered page as string
        file_path: physical path of the file, as valid from within this script

    Won't return anything for the home page and other index pages.
    """
    logging.info("Getting pages from %s" % root_path)
    num_root_elements = len(root_path.split(os.sep))
    pages = []
    for root, dirs, files in os.walk(root_path):
        if ".git" in dirs:
            dirs.remove(".git")
        if "img" in dirs:
            dirs.remove("img")
        for filename in files:
            if not filename.endswith(".md"):
                continue

            path = root.split(os.sep)[num_root_elements:]
            file_path = root + os.sep + filename
            if filename not in ("index.md", "_index.md"):
                # append name of file (without suffix) as last uri segment
                segment = filename[:-3]
                path.append(segment)

            uri = "/" + "/".join(path) + "/"
            uri = uri.replace("//", "/")

            # HUGO converts mixed case file and folder names to lowercase
            uri = uri.lower()

            record = {"path": path, "uri": uri, "file_path": file_path}

            pages.append(record)
    return pages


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


# Indices this indexer creates are named after the alias plus the commit SHA.
INDEX_SUFFIX_PATTERN = r"[0-9a-f]{40}"


def prune_incomplete_indices(es: OpenSearch, keep: str) -> None:
    _prune_incomplete_indices(es, str(INDEX_NAME), INDEX_SUFFIX_PATTERN, keep)


def switch_alias(es: OpenSearch, index_name: str) -> None:
    _switch_alias(es, str(INDEX_NAME), index_name)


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

    index_name = f"{INDEX_NAME}-{data['sha']}"

    # Leftovers of earlier commits. The index for this commit is kept, so the
    # check below stays the only place deciding what to do about it.
    prune_incomplete_indices(es, keep=index_name)

    # Check index existence, exit if complete
    check_index(es, index_name)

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

    last_modified = get_last_modified(main_path)

    # Check again with cloned SHA whether index exist
    # (just in case we got a different SHA than before)
    full_index_name = f"{INDEX_NAME}-{cloned_sha}"
    check_index(es, full_index_name)

    path = main_path

    # get page data
    if REPOSITORY_SUBFOLDER is not None:
        path += os.sep + REPOSITORY_SUBFOLDER
    pages = get_pages(path)

    # create new index
    ensure_index(es, full_index_name)

    # index docs pages
    skipped = 0
    for page in pages:
        try:
            index_page(
                es,
                main_path,
                page["file_path"],
                page["path"],
                page["uri"],
                full_index_name,
                last_modified,
            )
        except PageError as e:
            logging.warning(f"Skipping page {page['uri']}: {e}")
            skipped += 1
        except Exception as e:
            logging.error(f"Indexing page {page['uri']} failed: {e}")
            logging.error(
                f"Leaving alias {INDEX_NAME} where it is, so search keeps "
                "serving the previous index. A later run collects "
                f"{full_index_name}."
            )
            sys.exit(1)

    logging.info(f"Indexed {len(pages) - skipped} pages, skipped {skipped}")

    if too_many_skipped(skipped, len(pages)):
        logging.error(
            f"Skipped {skipped} of {len(pages)} pages, more than the ceiling "
            "allows. Leaving the previous index in service."
        )
        sys.exit(1)

    # mark this index as the complete one and retire its predecessors
    switch_alias(es, full_index_name)
