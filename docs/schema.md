# Search index schema

This indexers create OpenSearch indices with the mappings defined in the files `/mappings/*.json`.

Here is some additional information on the index fields:

- `type`: Document type in a user-friendly spelling, used for filtering.
- `url`: Full URL of the resource.
- `breadcrumb`: List field for breadcrumb items. For a page with `URL = "https://example.com/foo/bar/"` this will be `["foo", "bar"]`.
- `breadcrumb_1` to `breadcrumb_n`: Individual fields for the first, second, third, ... nth breadcrumb item.
- `title`: The title of the document, as intended for representation as a main headline of a search result item. If a document provides several titles, this is supposed to be what users would consider the main headline of the article, or what contains the most valuable content to search for.
- `body`: All text from the main page, excluding the first headline (which is expected to resemble the `title` content).
- `title.prefix` and `body.prefix`: Word prefixes of `title` and `body`, so that a partial word matches while a reader is still typing. Indexed with the `edge_ngram_index` analyzer and searched with the `standard` analyzer, so the query itself is not expanded into n-grams. Prefixes start at three characters, so a fragment of one or two characters matches nothing on these fields. The whole word is kept as well, so a word longer than 15 characters still matches in full.
- `description` and `user_questions`: Taken from a HUGO page's front matter. They say what the page answers, often in the words a reader searches with, so that the search gateway can boost them. Analyzed with the `english` analyzer, the same as `title` and `body`, so "configuring" matches "configure". Unlike those two they have no `prefix` sub-field, so a partial word doesn't match them. Other front matter keys are indexed with dynamic mappings.
- `headings`: The page's own section headings, one list entry each, in the order they appear. A heading names a task in the author's words, which are often close to the reader's, so the search gateway can weigh it above the body text it sits in. Only H2 and H3 are taken. The page title is left out, because HUGO renders it as the H1 and it is already in `title`, and H4 and below are left out, because they are mostly parameter and field names. An ordinal prefix such as "Step 2: " is dropped. A heading that names a section's role in the page rather than its subject, such as "Introduction", "Prerequisites" or "Further reading", is left out entirely: it repeats across the documentation and says nothing about what the page is about. The match is on the whole heading, so "Prerequisites for GitOps" is kept, and the list is `GENERIC_HEADINGS` in `hugo.py`. Analyzed like `description` and `user_questions`, so no partial word matches it. The same text is also part of `body`, which is what the field is meant to be weighed against.
- `text`: catch-all field. Used for generic search queries where no specific field is selected for a match.
- `date`: Publish date or last modification date for the entry.
- `image_uri`: URL of an image for the entry (optional).
- `uri`: (deprecated)
