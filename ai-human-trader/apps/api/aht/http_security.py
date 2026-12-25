import hashlib
import hmac

from fastapi import HTTPException, Request


def signature(key: str, message: bytes) -> str:
    return hmac.new(key.encode(), message, hashlib.sha256).hexdigest()


async def bounded_body(request: Request, limit: int) -> bytes:
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > limit:
            raise HTTPException(413, "Payload exceeds limit")
        data.extend(chunk)
    return bytes(data)
