"""The business logo: sent with registration, served by GET /api/supplier/profile/logo (auth/logo.py)."""

from base64 import b64encode
from io import BytesIO

import pytest
from PIL import Image

import conftest
from conftest import PASSWORD, login, outbox, register, verify_email

LOGO_URL = "/api/supplier/profile/logo"


def image_bytes(image_format: str, size=(8, 8)) -> bytes:
    out = BytesIO()
    Image.new("RGB", size, "teal").save(out, image_format)
    return out.getvalue()


PNG = image_bytes("PNG")
JPEG = image_bytes("JPEG")


def registration(**extra) -> dict:
    return conftest.registration("logo@example.com", "Logo Traders", **extra)


def logo(content_type: str, data: bytes) -> dict:
    return {"contentType": content_type, "data": b64encode(data).decode()}


@pytest.mark.parametrize(("content_type", "data"), [("image/png", PNG), ("image/jpeg", JPEG)])
def test_a_logo_sent_with_registration_is_served_back(client, content_type, data):
    r = client.post("/api/auth/register", json=registration(logo=logo(content_type, data)))
    assert r.status_code == 201, r.json
    verify_email(client, "logo@example.com")

    signed_in = client.post("/api/auth/login", json={"email": "logo@example.com", "password": PASSWORD})
    api = login(client, email="logo@example.com")
    for profile in (signed_in.json["supplier"], api.get("/api/supplier/profile").json):
        assert not any("logo" in key.lower() for key in profile)  # the bytes never travel in JSON

    served = api.get(LOGO_URL)
    assert served.status_code == 200
    assert served.data == data
    assert served.mimetype == content_type
    assert served.headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize("extra", [{}, {"logo": None}])
def test_without_a_logo_there_is_nothing_to_serve(client, extra):
    assert client.post("/api/auth/register", json=registration(**extra)).status_code == 201
    verify_email(client, "logo@example.com")
    r = login(client, email="logo@example.com").get(LOGO_URL)
    assert (r.status_code, r.json) == (404, {"message": "This supplier has no logo."})


def test_each_supplier_gets_its_own_logo(client):
    client.post("/api/auth/register", json=registration(logo=logo("image/png", PNG)))
    verify_email(client, "logo@example.com")
    register(client)  # no logo
    assert login(client, email="logo@example.com").get(LOGO_URL).data == PNG
    assert login(client).get(LOGO_URL).status_code == 404


def test_the_logo_needs_a_signed_in_supplier(client):
    client.post("/api/auth/register", json=registration(logo=logo("image/png", PNG)))
    assert client.get(LOGO_URL).status_code == 401
    assert client.get(LOGO_URL, headers={"Authorization": "Bearer not-a-jwt"}).status_code == 401


SHAPE = 'logo must be {"contentType": "image/png" or "image/jpeg", "data": "<base64>"}.'
NOT_AN_IMAGE = "The logo must be a PNG or JPEG image."


def truncated(data: bytes) -> bytes:
    return data[: len(data) // 2]


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("iVBORw0KGgo=", SHAPE),  # not an object
        ([], SHAPE),
        ({"data": b64encode(PNG).decode()}, SHAPE),  # no contentType
        ({"contentType": "image/png"}, SHAPE),  # no data
        ({"contentType": "image/png", "data": 12}, SHAPE),
        ({"contentType": "image/gif", "data": b64encode(PNG).decode()}, NOT_AN_IMAGE),
        ({"contentType": "image/png", "data": "not base64!"}, "The logo's data must be base64."),
        ({"contentType": "image/png", "data": ""}, NOT_AN_IMAGE),
        (logo("image/png", JPEG), NOT_AN_IMAGE),  # magic bytes don't match the content type
        (logo("image/jpeg", PNG), NOT_AN_IMAGE),
        (logo("image/png", b"hello, not an image"), NOT_AN_IMAGE),
        (logo("image/png", truncated(image_bytes("PNG", (64, 64)))), NOT_AN_IMAGE),
        (logo("image/png", PNG[:8] + b"\0" * (512 * 1024)), "The logo must be 512 KB or smaller."),
        ({"contentType": "image/png", "data": "A" * 800_000}, "The logo must be 512 KB or smaller."),
    ],
)
def test_an_invalid_logo_is_refused(client, value, message):
    r = client.post("/api/auth/register", json=registration(logo=value))
    assert (r.status_code, r.json) == (400, {"message": message})
    # Nothing was created or sent, and the same email can still register.
    assert outbox(client.application) == []
    assert client.post("/api/auth/register", json=registration()).status_code == 201


def test_a_logo_of_exactly_512_kb_is_accepted(client):
    data = image_bytes("PNG")
    data = data + b"\0" * (512 * 1024 - len(data))  # trailing bytes after IEND still decode
    r = client.post("/api/auth/register", json=registration(logo=logo("image/png", data)))
    assert r.status_code == 201, r.json
    verify_email(client, "logo@example.com")
    assert login(client, email="logo@example.com").get(LOGO_URL).data == data


def test_a_phone_jpeg_carrying_extra_pictures_is_a_jpeg(client):
    out = BytesIO()
    Image.new("RGB", (40, 30), "red").save(out, "MPO", save_all=True, append_images=[Image.new("RGB", (40, 30), "blue")])
    r = client.post("/api/auth/register", json=registration(logo=logo("image/jpeg", out.getvalue())))
    assert r.status_code == 201, r.json
    verify_email(client, "logo@example.com")
    assert login(client, email="logo@example.com").get(LOGO_URL).mimetype == "image/jpeg"


def test_a_logo_with_too_many_pixels_is_refused(app, client):
    app.config["MAX_IMAGE_PIXELS"] = 99
    r = client.post("/api/auth/register", json=registration(logo=logo("image/png", image_bytes("PNG", (10, 10)))))
    assert (r.status_code, r.json) == (400, {"message": "The logo's dimensions are too large."})


def test_the_decoded_format_must_be_the_one_claimed(app):
    from supplier_service.auth.logo import _check_decodes

    with pytest.raises(ValueError, match="PNG or JPEG"):
        _check_decodes(PNG, {"JPEG"})


def test_the_limit_is_512_kb(app):
    assert app.config["LOGO_MAX_BYTES"] == 512 * 1024


# -- Changing and removing the logo after registration (the owner's Profile page) -------------------------------------


def test_the_owner_changes_the_logo(api):
    assert api.get(LOGO_URL).status_code == 404  # registered without one

    for content_type, data in (("image/png", PNG), ("image/jpeg", JPEG)):
        r = api.put(LOGO_URL, {"logo": logo(content_type, data)})
        assert r.status_code == 204, r.json
        served = api.get(LOGO_URL)
        assert (served.status_code, served.data, served.mimetype) == (200, data, content_type)


def test_changing_the_logo_leaves_the_profile_alone(api):
    before = api.get("/api/supplier/profile").json
    assert api.put(LOGO_URL, {"logo": logo("image/png", PNG)}).status_code == 204
    assert api.get("/api/supplier/profile").json == before


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({}, SHAPE),
        ({"logo": None}, SHAPE),
        ({"logo": logo("image/gif", PNG)}, NOT_AN_IMAGE),
        ({"logo": logo("image/png", JPEG)}, NOT_AN_IMAGE),
        ({"logo": logo("image/png", b"hello, not an image")}, NOT_AN_IMAGE),
        ({"logo": logo("image/png", PNG[:8] + b"\0" * (512 * 1024))}, "The logo must be 512 KB or smaller."),
        ({"logo": {"contentType": "image/png", "data": "not base64!"}}, "The logo's data must be base64."),
    ],
)
def test_an_invalid_new_logo_is_refused_and_the_old_one_kept(api, body, message):
    assert api.put(LOGO_URL, {"logo": logo("image/png", PNG)}).status_code == 204

    r = api.put(LOGO_URL, body)

    assert (r.status_code, r.json) == (400, {"message": message})
    assert api.get(LOGO_URL).data == PNG


def test_the_owner_removes_the_logo(api):
    api.put(LOGO_URL, {"logo": logo("image/jpeg", JPEG)})

    assert api.delete(LOGO_URL).status_code == 204

    assert api.get(LOGO_URL).status_code == 404
    assert api.delete(LOGO_URL).status_code == 204  # nothing left to remove: still fine


def test_only_the_owner_changes_or_removes_the_logo(api, client):
    from test_staff import STAFF_PASSWORD, add_user

    api.put(LOGO_URL, {"logo": logo("image/png", PNG)})
    add_user(api, email="manager@acme.example", role="Manager", name="Meera Shah")
    manager = login(client, "manager@acme.example", STAFF_PASSWORD)

    refused = "You don't have permission to do that. Ask the owner of your business."
    for r in (manager.put(LOGO_URL, {"logo": logo("image/jpeg", JPEG)}), manager.delete(LOGO_URL)):
        assert (r.status_code, r.json["message"]) == (403, refused)
    assert manager.get(LOGO_URL).data == PNG  # everyone can see it; it is unchanged


def test_each_supplier_changes_only_its_own_logo(api, other_api):
    api.put(LOGO_URL, {"logo": logo("image/png", PNG)})
    other_api.put(LOGO_URL, {"logo": logo("image/jpeg", JPEG)})
    other_api.delete(LOGO_URL)

    assert api.get(LOGO_URL).data == PNG
    assert other_api.get(LOGO_URL).status_code == 404


def test_changing_the_logo_needs_a_signed_in_owner(client):
    assert client.put(LOGO_URL, json={"logo": logo("image/png", PNG)}).status_code == 401
    assert client.delete(LOGO_URL).status_code == 401
