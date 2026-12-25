"""The business logo a supplier may upload when registering, shown on the desktop app's sign-in page.

Same contract in every GodaamPe service (and in the client's GodaamPe.Portals.BusinessLogo): a PNG or JPEG of
1 byte to LOGO_MAX_BYTES (512 KB), sent as {"contentType": "image/png" | "image/jpeg", "data": "<base64>"}. The bytes
are kept on the supplier row as uploaded and served by GET /api/supplier/profile/logo; they never appear in JSON.
"""

import binascii
from base64 import b64decode
from io import BytesIO

from flask import current_app
from PIL import Image, UnidentifiedImageError
from pydantic import BaseModel as Schema, ConfigDict


PNG = "image/png"
JPEG = "image/jpeg"
NOT_AN_IMAGE = "The logo must be a PNG or JPEG image."
NOT_BASE64 = "The logo's data must be base64."
SHAPE = 'logo must be {"contentType": "image/png" or "image/jpeg", "data": "<base64>"}.'

# contentType -> (the formats Pillow may report, leading magic bytes). A JPEG carrying extra pictures, as phones save
# "Ultra HDR" photos, is reported as MPO; it is still a JPEG to anything that shows it.
_FORMATS = {
    PNG: ({"PNG"}, b"\x89PNG\r\n\x1a\n"),
    JPEG: ({"JPEG", "MPO"}, b"\xff\xd8\xff"),
}


class Logo(Schema):
    """A validated logo: the decoded bytes and their content type."""

    model_config = ConfigDict(frozen=True)

    data: bytes
    content_type: str


def too_large_message() -> str:
    return f"The logo must be {current_app.config['LOGO_MAX_BYTES'] // 1024} KB or smaller."


def parse_logo(value: object) -> Logo | None:
    """The request's "logo" field as a Logo, None when null. A ValueError says why it isn't a valid one; in a
    request schema (auth/schemas.py) that becomes a 400 with the message."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError(SHAPE)
    content_type, data = value.get("contentType"), value.get("data")
    if not isinstance(content_type, str) or not isinstance(data, str):
        raise ValueError(SHAPE)
    if content_type not in _FORMATS:
        raise ValueError(NOT_AN_IMAGE)

    limit = current_app.config["LOGO_MAX_BYTES"]
    # Base64 is 4 characters per 3 bytes: refuse a far larger string before decoding it.
    if len(data) > (limit + 2) // 3 * 4 + 4:
        raise ValueError(too_large_message())
    try:
        decoded = b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError(NOT_BASE64) from None
    if not decoded:
        raise ValueError(NOT_AN_IMAGE)
    if len(decoded) > limit:
        raise ValueError(too_large_message())

    image_formats, signature = _FORMATS[content_type]
    if not decoded.startswith(signature):
        raise ValueError(NOT_AN_IMAGE)
    _check_decodes(decoded, image_formats)
    return Logo(data=decoded, content_type=content_type)


def _check_decodes(data: bytes, expected_formats: set[str]) -> None:
    """Decodes the whole image, as product images are (catalogue/images.py), so truncated or corrupt files fail."""
    try:
        with Image.open(BytesIO(data)) as image:
            image_format, (width, height) = image.format, image.size
            if image_format in expected_formats and width * height <= current_app.config["MAX_IMAGE_PIXELS"]:
                image.load()
    except (OSError, UnidentifiedImageError, Image.DecompressionBombError, SyntaxError, ValueError):
        raise ValueError(NOT_AN_IMAGE) from None
    if image_format not in expected_formats:
        raise ValueError(NOT_AN_IMAGE)
    if width * height > current_app.config["MAX_IMAGE_PIXELS"]:
        raise ValueError("The logo's dimensions are too large.")
