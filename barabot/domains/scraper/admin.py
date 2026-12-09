"""One-off scraper command: dump recent messages of a chat.

Barabot reads only the chats subscriptions name; this reads any chat the
scraper account can, to design subscriptions and benches. tgmux allows one
connection per integration, so stop barabot.service first.
"""

from __future__ import annotations

import json
from pathlib import Path

from barabot.core.config import Config
from barabot.domains.scraper.service import connect_client, make_client, to_seen


async def sample(cfg: Config, chat: str | int, limit: int, out: Path) -> int:
    """Write the last `limit` messages of a chat as JSON lines, to design subscriptions and benches."""
    client = make_client(cfg)
    await connect_client(cfg, client)
    written = 0
    try:
        entity = await client.get_entity(chat)
        if isinstance(entity, list):
            raise ValueError(f"{chat} resolved to several entities")
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open("w", encoding="utf-8") as stream:
            async for msg in client.iter_messages(entity, limit=limit):
                seen = to_seen(msg)
                if seen is None:
                    continue
                stream.write(
                    json.dumps(
                        {
                            "chat_id": seen.chat_id,
                            "msg_id": seen.msg_id,
                            "grouped_id": seen.grouped_id,
                            "date": seen.date.isoformat(),
                            "text": seen.text,
                            "media": seen.media,
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
                written += 1
    finally:
        await client.disconnect()  # pyright: ignore[reportGeneralTypeIssues]  # a coroutine inside a running loop
    return written
