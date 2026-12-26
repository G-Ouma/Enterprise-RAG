"""Refuse a body that is far too large before it is read, whoever sends it."""
from app.config import MAX_FILE_BYTES
from app.errors import error_response

MAX_BODY = MAX_FILE_BYTES + 1024 * 1024  # room for the form around the file


class BodyTooLarge(Exception):
    pass


class BodyLimit:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        refusal = error_response(413, "file_too_large", f"Files can be up to {MAX_FILE_BYTES // 1024 // 1024} MB.")
        declared = dict(scope["headers"]).get(b"content-length", b"")
        if declared.isdigit() and int(declared) > MAX_BODY:
            return await refusal(scope, receive, send)

        received = 0

        async def counted():
            """A body sent in pieces doesn't declare its size, so count it as it arrives."""
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if received > MAX_BODY:
                raise BodyTooLarge  # stops the reading; FastAPI turns it into a 400, which is replaced below
            return message

        async def corrected(message):
            if received <= MAX_BODY:
                await send(message)
            elif message["type"] == "http.response.start":
                await refusal(scope, receive, send)

        await self.app(scope, counted, corrected)
