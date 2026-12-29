"""Snapshot the four read-only FastAPI documentation routes during migration."""

from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi.testclient import TestClient

from klaude_code.server.read_only import create_read_only_app

TARGET = Path(__file__).resolve().parents[3] / "blood/web/docs.blood"


def export() -> None:
    output = [
        "// Generated from FastAPI by tests/blood/web/export_docs.py.",
        "namespace web",
        "",
        "priv fn web_docs(path: str) -> std.bytes.Bytes {",
        "    match path {",
    ]
    with TemporaryDirectory() as home, TestClient(create_read_only_app(home_dir=Path(home))) as client:
        for path in ("/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc"):
            response = client.get(path)
            response.raise_for_status()
            mime = "WEB_JSON" if path.endswith(".json") else "WEB_HTML"
            assert '"##' not in response.text
            output.append(f'        "{path}" => web_reply(200, {mime}, r##"{response.text}"##),')
    output += ['        _ => web_error(404, "Not Found"),', "    }", "}", ""]
    TARGET.write_text("\n".join(output), encoding="utf-8")


if __name__ == "__main__":
    export()
