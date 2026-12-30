import tomllib
from base64 import b64decode, b64encode
from io import BytesIO
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import qrcode
import zxingcpp
from PIL import Image

from conftest import login, registration, verify_email

PATH = "/api/supplier/profile/upi"


def test_qr_dependencies_match_the_runtime_image():
    root = Path(__file__).resolve().parents[1]
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    runtime = (root / "requirements.txt").read_text(encoding="utf-8").splitlines()
    for package in ("qrcode", "zxing-cpp"):
        pins = [line for line in runtime if line.startswith(f"{package}==")]
        assert len(pins) == 1
        assert pins[0] in project["dependencies"]


def qr(text):
    image = BytesIO()
    qrcode.make(text).save(image, format="PNG")
    return b64encode(image.getvalue()).decode("ascii")


def test_currency_mandatory_and_persisted(client):
    body = registration()
    del body["tradingCurrency"]
    assert client.post("/api/auth/register", json=body).status_code == 400
    for invalid in ("", None, "ZZZ", "US", 1):
        assert client.post("/api/auth/register", json=dict(body, tradingCurrency=invalid)).status_code == 400
    assert client.post("/api/auth/register", json=dict(body, tradingCurrency="AED")).status_code == 201
    verify_email(client)
    owner = login(client)
    assert owner.supplier["tradingCurrency"] == "AED"
    assert owner.get("/api/supplier/profile").json["tradingCurrency"] == "AED"


def test_upi_review_generation_isolated_and_clearable(api, other_api):
    assert not api.get(PATH).json["upiId"]
    read = api.post(PATH + "/read", {"data": qr("upi://pay?pa=shop@okaxis&pn=A%20%26%20B&am=999&cu=INR")})
    assert read.json == {"upiId": "shop@okaxis", "merchantName": "A & B"}
    assert not api.get(PATH).json["upiId"]
    saved = api.put(PATH, read.json)
    assert saved.status_code == 200
    with Image.open(BytesIO(b64decode(saved.json["qrPng"]))) as image:
        [code] = zxingcpp.read_barcodes(image.convert("L"))
    uri = urlsplit(code.text)
    assert (uri.scheme, uri.netloc) == ("upi", "pay")
    assert parse_qs(uri.query) == {"pa": ["shop@okaxis"], "pn": ["A & B"], "cu": ["INR"]}
    assert api.get(PATH).json == saved.json
    assert not other_api.get(PATH).json["upiId"]
    assert "upiId" not in api.get("/api/supplier/profile").json
    assert api.delete(PATH).status_code == 204
    assert not api.get(PATH).json["qrPng"]


def test_rejects_invalid_and_ambiguous_data(api):
    for value in ("invalid", "abc@@okaxis", "shop@x&am=100", "shop name@bank"):
        assert api.put(PATH, {"upiId": value, "merchantName": "Shop"}).status_code == 400
    for name in ("", " ", "x" * 31, "A\nB"):
        assert api.put(PATH, {"upiId": "test@axis", "merchantName": name}).status_code == 400
    for data in ("bad!", qr("https://example.com"), qr("upi://pay?pa=a@ab&pa=b@cd"), qr("upi://pay?pa=x@abc&cu=USD")):
        assert api.post(PATH + "/read", {"data": data}).status_code == 400


def test_upi_is_owner_only(api, client):
    api.post("/api/users", {"displayName": "User", "email": "user@acme.example", "role": "Manager",
                            "password": "User1234"})
    staff = login(client, "user@acme.example", "User1234")
    assert staff.get(PATH).status_code == 403
    assert staff.put(PATH, {"upiId": "shop@pay", "merchantName": "Shop"}).status_code == 403
    assert staff.post(PATH + "/read", {"data": "bad"}).status_code == 403
    assert staff.delete(PATH).status_code == 403
