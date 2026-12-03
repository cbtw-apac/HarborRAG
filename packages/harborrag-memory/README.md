# harborrag-memory

The conversation use cases of [HarborRAG](https://github.com/cbtw-apac/HarborRAG) chat:
per-turn message records, titles, turn locks, model-usage records, the conversation
directory, and the inspection and erasure of what one user left behind. The contracts live
in `harborrag-core` and the durable stores in `harborrag-adapters`.

## Install

```bash
pip install harborrag-memory
```

`harborrag-runtime` and `harborrag-app` depend on this package, so every install of the
[`harborrag`](https://pypi.org/project/harborrag/) facade already includes it.

## Quick start

This example needs only this package: the bounded in-memory conversation store ships in
`harborrag_memory.tiers.in_memory`. Any `ConversationRepository` works in its place.

```python
import asyncio

from harborrag_memory import ConversationIdentity, ConversationTurn
from harborrag_memory.tiers.in_memory import InMemoryConversationMemory


async def main() -> None:
    identity = ConversationIdentity("tenant-1", "user-1", "session-1", "user-1")
    store = InMemoryConversationMemory()
    await store.create(identity)

    await store.append(identity, ConversationTurn("Who owns ingestion?", "Dana Lee."))
    print(await store.recent(identity, limit=3))


asyncio.run(main())
```

It prints the stored turn:

```text
(ConversationTurn(user_content='Who owns ingestion?', assistant_content='Dana Lee.'),)
```

## What a chat turn remembers

Each chat turn replays the latest three complete exchanges of its session, as a
`MemoryContext`: the replayed `messages`, oldest first, and the `standalone_query` that
retrieval searches, which is the question as asked. There are no rolling summaries, query
rewriting, long-term recall or fact extraction. See
[Conversation memory](https://github.com/cbtw-apac/HarborRAG/blob/main/docs/users/chat/memory.md)
for the window, persistence, titles and erasure.

## Contributing

See [CONTRIBUTING](https://github.com/cbtw-apac/HarborRAG/blob/main/CONTRIBUTING.md).
Where the code lives:

- `context/result.py`: `MemoryContext`, the window one chat turn replays.
- `messages.py`: the question and answer records of one exchange, stored together.
- `titles.py`: the automatic title a session gets from its first question.
- `locks.py`: per-session turn serialization and the session-busy errors.
- `directory.py`: listing, reading and renaming the conversations one user owns.
- `projects.py`: project validation for a new session.
- `usage.py`: per-turn model-usage records, written best effort.
- `access.py`: `MemoryAccess`, the authenticated caller's own isolation key.
- `administration.py` and `erasure.py`: `MemoryAdministrationService`, which inspects and
  erases what one user left behind, including memories earlier releases stored, and the
  durable deletion intents behind it.
- `presenters.py`: public projections of conversation rows and stored memories.
- `tiers/in_memory.py`: a bounded process-local conversation store for tests and local
  checks.

Tests for this package live in `packages/harborrag-memory/tests/`. Run them from the
repository root:

```bash
uv run pytest packages/harborrag-memory/tests
```

## License

Apache License 2.0.
