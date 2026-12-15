"""The web gateway for the explicit, read-only saved-room archive."""

import asyncio
import pathlib

from starlette.requests import Request
from starlette.responses import Response

from ouroboros.gateway._helpers import json_error
from ouroboros.room_archive import ArchiveCursorError, ArchiveRoomUnknown, archive_page
from ouroboros.store import StoreError, StoreMigrating
from ouroboros.utils import json_dumps_utf8


def make_chat_archive_endpoint(data_dir: pathlib.Path):
    def error(message: str, status: int, reason: str) -> Response:
        response = json_error(message, status, reason_code=reason)
        response.headers["Cache-Control"] = "no-store"
        return response

    async def api_chat_archive(request: Request) -> Response:
        params = request.query_params
        if set(params) - {"room", "before"} or any(len(params.getlist(name)) > 1 for name in params):
            return error("Invalid archive query", 400, "archive_query_invalid")
        try:
            page = await asyncio.to_thread(archive_page, data_dir, params.get("room", "main"), params.get("before"))
        except ArchiveCursorError as exc:
            return error("This archive page cannot be opened", exc.status, exc.reason)
        except ArchiveRoomUnknown:
            return error("No saved room can be identified", 404, "archive_room_unknown")
        except (OSError, StoreError) as exc:
            reason = "migrating" if isinstance(exc, StoreMigrating) else "archive_source_unavailable"
            return error("Saved dialogue is unavailable", 503, reason)
        return Response(json_dumps_utf8(page, ensure_ascii=False).encode(), media_type="application/json",
                        headers={"Cache-Control": "no-store"})

    return api_chat_archive
