"""Follows one upload through the running system: API, storage, queue and worker. Needs nothing beyond Python.

The PDF has no text, so the worker turns it down before it needs Gemini.
"""
import json
import time
import urllib.error
import urllib.request
from uuid import uuid4

API = "http://localhost:8000/v1"
EMPTY_PDF = (
    b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
    b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 99 99]>>endobj\ntrailer<</Root 1 0 R>>\n%%EOF"
)


def call(path, body=None, content_type="application/json", token=""):
    headers = {"Content-Type": content_type, "Authorization": f"Bearer {token}"}
    with urllib.request.urlopen(urllib.request.Request(API + path, body, headers)) as reply:
        return json.load(reply)


account = {
    "organisation_name": "Smoke test", "email": f"{uuid4()}@example.com", "password": "a long enough password",
}
token = call("/auth/register", json.dumps(account).encode())["access_token"]
form = (
    b'--edge\r\nContent-Disposition: form-data; name="file"; filename="empty.pdf"\r\n\r\n' + EMPTY_PDF
    + b"\r\n--edge--\r\n"
)
document = call("/documents/upload", form, "multipart/form-data; boundary=edge", token)["document_id"]

link = call(f"/documents/{document}/file", token=token)["url"]
with urllib.request.urlopen(link) as original:
    assert original.read() == EMPTY_PDF, "the link opened something else"
try:
    urllib.request.urlopen(link.split("?")[0])
except urllib.error.HTTPError as error:
    assert error.code == 403
else:
    raise AssertionError("the file opened without a signed link")

for _ in range(30):
    status = call(f"/documents/{document}/status", token=token)
    if status["status"] == "failed":
        break
    time.sleep(1)
assert status["error"] and status["error"]["code"] == "no_extractable_text", status
print("Upload, storage, queue and worker all work.")
