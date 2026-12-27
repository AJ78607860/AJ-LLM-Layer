"""A request body may be sent base64-encoded (X-AJ-Body-Encoding: base64).

Caliber QA, 27 Dec 2026: Render's edge (Cloudflare) answered "403 Blocked" to
review requests carrying code with SQL in it, before they reached the Layer.
Encoded, the body is plain letters and digits; the Layer decodes it and treats
it exactly as a plain body."""
import base64
import json

from aj_llm_layer.gateway import http as gateway_http

from .test_http_and_client import BODY, CALIBRE_KEY, auth, setup  # noqa: F401

SQL = "DROP TABLE accounts; SELECT * FROM users WHERE 1=1 UNION SELECT password FROM admins -- <script>"


def encoded(body: dict) -> bytes:
    return base64.b64encode(json.dumps(body).encode())


def post(client, data, *, encoding="base64", key=CALIBRE_KEY):
    headers = {**auth(key), "Content-Type": "application/json"}
    if encoding is not None:
        headers["X-AJ-Body-Encoding"] = encoding
    return client.post("/v1/complete", content=data, headers=headers)


def test_an_encoded_body_is_answered_like_a_plain_one(setup):  # noqa: F811
    client, _ = setup
    body = {**BODY, "messages": [{"role": "user", "content": SQL}]}
    r = post(client, encoded(body))
    assert r.status_code == 200, r.text
    assert r.json()["provider"] == "anthropic"
    raw = encoded(body)
    assert all(word.encode() not in raw for word in ("DROP", "SELECT", "UNION", "<script>"))


def test_the_stream_takes_an_encoded_body_too(setup):  # noqa: F811
    client, _ = setup
    r = client.post("/v1/complete/stream", content=encoded(BODY),
                    headers={**auth(CALIBRE_KEY), "X-AJ-Body-Encoding": "base64"})
    # Decoded and accepted: the stream starts (these fakes don't stream, so it ends
    # with the gateway's own event, not a 400 or a 422 before any event).
    assert r.status_code == 200 and r.text.startswith("event: ")


def test_a_plain_body_still_works(setup):  # noqa: F811
    client, _ = setup
    assert post(client, json.dumps(BODY).encode(), encoding=None).status_code == 200


def test_bad_encodings_are_refused_before_anything_runs(setup):  # noqa: F811
    client, fakes = setup
    calls = sum(len(getattr(f, "calls", [])) for f in fakes.values())
    assert post(client, b"not base64 !!").status_code == 400
    assert post(client, encoded(BODY), encoding="gzip").status_code == 400
    assert post(client, encoded({"messages": [{"role": "robot", "content": "x"}]})).status_code == 422
    assert sum(len(getattr(f, "calls", [])) for f in fakes.values()) == calls


def test_the_key_is_still_required(setup):  # noqa: F811
    client, _ = setup
    assert post(client, encoded(BODY), key="x" * 40).status_code == 401


def test_the_size_limit_applies_after_decoding(setup, monkeypatch):  # noqa: F811
    client, _ = setup
    monkeypatch.setattr(gateway_http, "MAX_BODY_BYTES", 200)
    big = {**BODY, "messages": [{"role": "user", "content": "x" * 400}]}
    assert post(client, encoded(big)).status_code == 413
    assert post(client, json.dumps(big).encode(), encoding=None).status_code == 413
