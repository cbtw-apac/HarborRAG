# Confluence canonical normalization

This package turns one Confluence page into HarborRAG's canonical `Document`, keeping
the page's structure, macros and tables. Read it before you change how Confluence
pages are represented; the Confluence connector's `document_transform.py` is the only
caller of the page normalizer, and `discovery.py` uses `schemas.space_identity`.

## Entry point

`ConfluencePageNormalizer.normalize(page)` in `page.py` is a pure transformation from a
`ConfluencePageInput` (`schemas.py`) to the core `Document` contract. It tries the
page's body representations in this order, moving on when one is missing or fails to
parse:

1. ADF, the Atlassian Document Format (`adf.py`).
2. Storage format (`markup.py`).
3. Rendered HTML (`markup.py`).

The document's provenance records the representation used (`body_representation`) and
any recoverable warnings (`parser_warnings`).

## Ownership and upgrades

Cloud pages use the current owner from `history.ownedBy`. If the response omits
ownership, `page_owner` stays unset on chunks. Publisher display names are trimmed
and deduplicated in API order. Text, table and code chunks carry the publisher list.

Transferring a Cloud page does not change its version, so discovery (`discovery.py`) also
puts the owner's account ID in the change key. The next run then reads the page again.
If the owner's name cannot be looked up because of a temporary error, that read fails and
is retried, and the published version stays active until it succeeds.
Blog posts and Data Center pages have no owner.

Fetch existing pages again from Confluence before running connector-free reindexing.
Older canonical pages lack `page_contributors`, and their saved API responses may
lack the required expansions. Reindexing skips those pages until their next scan
replaces them. An empty list on a freshly normalized page is valid.

## Page structure

The canonical block tree keeps headings, sections, tabs, expands, panels, macros,
links, media references and table references (`hierarchy.py`).

- A heading that skips a level attaches to the nearest preceding shallower heading.
  No synthetic section is created for the missing level.
- Tab titles are part of a section's identity, so equal headings in sibling tabs stay
  separate sections.

## Macros and includes

`ConfluenceMacroHandlerRegistry` (`macros.py`) picks a handler for each macro key.

- A storage-format `code` or `noformat` macro becomes a code block with no children, like
  an ADF `codeBlock`. Its text comes from the CDATA section of `ac:plain-text-body`, and
  its parameters, such as the language, are left out. The plain-text body of any other
  macro is source, such as the markup of an `html` macro, and is not indexed.
- An unknown macro keeps its safe key, identifier, filtered display parameters and
  visible children, and adds a warning.
- Only allowlisted display parameters are kept. A parameter whose name looks like a
  credential, such as `token`, `password` or `signature`, is dropped.
- A URL in a macro parameter or in the title of an expand, panel or tab loses its user
  name, password, query string and fragment, which removes signed URL queries.
- A link target keeps its fragment and loses its user name, password and query string.
  A target that is not a valid web address is dropped, and the link text stays.
- Native include macros and the common `localtabgroup` and `localtab` aliases keep
  their navigation structure.
- An include becomes a reference, not recursively inlined content. This holds for
  title-only targets that expose no stable page ID too (`include_handlers.py`).
- A one-cell table that holds only an include is treated as a layout wrapper, not a
  data table.

## Tables

Tables are kept separately as immutable `TableArtifact` values from `harborrag-core`
(`tables.py`).

- Source cells keep their row and column spans, while the logical grid marks the slots
  a merged cell covers.
- A nested table gets its own identity and a locator for the parent cell that holds it.
