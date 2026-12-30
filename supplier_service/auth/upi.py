"""UPI setup for receiving payments. Never persist the uploaded screenshot or an amount."""
import binascii
import re
from base64 import b64decode, b64encode
from io import BytesIO
from urllib.parse import parse_qs, quote, urlencode, urlsplit

import qrcode
import zxingcpp
from PIL import Image
from pydantic import Field, field_validator

from supplier_service.common.errors import ApiError
from supplier_service.common.http import RequestSchema, Text

MAX_BYTES = 2 * 1024 * 1024
INVALID_QR = "Choose a PNG or JPEG showing one UPI payment QR code."
INVALID_ID = "Enter a UPI ID such as myshop@okaxis."
VPA = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}@[a-zA-Z0-9][a-zA-Z0-9.-]{1,63}")


class UpiSetup(RequestSchema):
    upi_id: Text
    merchant_name: Text = Field(min_length=1, max_length=30)

    @field_validator("upi_id")
    @classmethod
    def valid_id(cls, value):
        if not VPA.fullmatch(value):
            raise ValueError(INVALID_ID)
        return value

    @field_validator("merchant_name")
    @classmethod
    def printable_name(cls, value):
        if not value.isprintable():
            raise ValueError("Enter a merchant name without control characters.")
        return value


class QrUpload(RequestSchema):
    data: str = Field(min_length=1, max_length=((MAX_BYTES + 2) // 3) * 4)


def read_qr(data: str) -> dict:
    """Only extract payee details. Reject unrelated/multiple codes and never follow an uploaded URL."""
    try:
        raw = b64decode(data, validate=True)
        if len(raw) > MAX_BYTES:
            raise ValueError
        with Image.open(BytesIO(raw), formats=("PNG", "JPEG")) as image:
            if image.width * image.height > 12_000_000:
                raise ValueError
            codes = zxingcpp.read_barcodes(image.convert("L"), formats=zxingcpp.BarcodeFormat.QRCode)
        if len(codes) != 1:
            raise ValueError
        link = urlsplit(codes[0].text)
        if link.scheme != "upi" or link.netloc.lower() != "pay" or link.path not in ("", "/"):
            raise ValueError
        query = parse_qs(link.query, keep_blank_values=True, max_num_fields=64, errors="strict")
        [address] = query["pa"]
        [name] = query.get("pn", [""])
        if not VPA.fullmatch(address) or query.get("cu", ["INR"]) != ["INR"]:
            raise ValueError
        return {"upiId": address, "merchantName": name if name.isprintable() and len(name) <= 30 else ""}
    except (binascii.Error, ValueError, KeyError, OSError, RuntimeError, SyntaxError, Image.DecompressionBombError):
        raise ApiError(400, INVALID_QR) from None


def details(supplier) -> dict:
    if not supplier.upi_id:
        return {"upiId": "", "merchantName": "", "qrPng": ""}
    params = {"pa": supplier.upi_id, "pn": supplier.upi_merchant_name, "cu": "INR"}
    link = "upi://pay?" + urlencode(params, quote_via=quote)
    output = BytesIO()
    qrcode.make(link, box_size=8, border=4).save(output, format="PNG")
    return {"upiId": supplier.upi_id, "merchantName": supplier.upi_merchant_name,
            "qrPng": b64encode(output.getvalue()).decode("ascii")}
