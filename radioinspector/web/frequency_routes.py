"""Session routes for archived frequency history and bookmark sets."""

from ..contracts import api_payload

POST_BODY_LIMITS = {
    "frequency-history": 24576,
    "frequency-bookmarks": 8192,
}


def get(handler, parts: list[str], query: dict) -> bool:
    if len(parts) != 5 or parts[:3] != ["api", "v1", "sessions"] or parts[4] != "frequency-bookmarks":
        return False
    if query:
        raise ValueError("Наборы частот не принимают параметры запроса")
    handler._send_json(api_payload(handler.sessions.list_frequency_bookmarks(parts[3])))
    return True


def post(handler, parts: list[str], payload: dict) -> bool:
    if len(parts) != 5 or parts[:3] != ["api", "v1", "sessions"]:
        return False
    session_id, resource = parts[3:]
    if resource == "frequency-history":
        handler._send_json(api_payload(handler.sessions.frequency_history(session_id, payload)))
    elif resource == "frequency-bookmarks":
        handler._send_json(api_payload(handler.sessions.save_frequency_bookmarks(session_id, payload)), 201)
    else:
        return False
    return True
