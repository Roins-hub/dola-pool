"""/docs 与 /openapi.json 只列调用接口，分组和鉴权说明齐全。"""
import pytest


@pytest.fixture(scope="module")
def schema():
    import server
    from fastapi.testclient import TestClient
    server.app.openapi_schema = None
    resp = TestClient(server.app).get("/openapi.json")
    assert resp.status_code == 200
    return resp.json()


def test_admin_and_internal_routes_are_hidden(schema):
    paths = schema["paths"]
    assert not [p for p in paths if p.startswith("/api/admin")]
    assert set(paths) == {
        "/v1/videos/generations", "/v1/videos", "/v1/videos/{task_id}",
        "/v1/videos/{task_id}/content", "/v/{name}", "/v1/images/generations",
        "/v1/images/edits", "/api/v3/contents/generations/tasks",
        "/api/v3/contents/generations/tasks/{task_id}", "/v1/models", "/health"}


def test_hidden_routes_still_work():
    import server
    from fastapi.testclient import TestClient
    resp = TestClient(server.app).get("/api/admin/settings/upscale")
    assert resp.status_code == 401


def test_every_operation_is_grouped_and_titled(schema):
    tags = {t["name"] for t in schema["tags"]}
    assert schema["info"]["title"] == "dola-pool 接口文档"
    for path, item in schema["paths"].items():
        for method, op in item.items():
            assert op["tags"] and op["tags"][0] in tags, (method, path)
            assert op["summary"] and not op["summary"].isascii(), (method, path)


def test_bearer_scheme_replaces_authorization_header(schema):
    assert schema["components"]["securitySchemes"]["bearer"]["scheme"] == "bearer"
    for path, item in schema["paths"].items():
        for op in item.values():
            names = [p["name"].lower() for p in op.get("parameters", [])]
            assert "authorization" not in names
            if path in ("/v1/models", "/health", "/v/{name}"):
                assert "security" not in op
            else:
                assert op["security"] == [{"bearer": []}]


def test_video_create_documents_json_and_multipart(schema):
    body = schema["paths"]["/v1/videos/generations"]["post"]["requestBody"]["content"]
    assert body["application/json"]["schema"] == {"$ref": "#/components/schemas/VideoGenRequest"}
    assert "image[]" in body["multipart/form-data"]["schema"]["properties"]
    props = schema["components"]["schemas"]["VideoGenRequest"]["properties"]
    assert {"prompt", "model", "duration", "seconds", "resolution", "execution_mode"} <= set(props)
    assert all(props[name].get("description") for name in props)


def test_docs_page_uses_panel_style_and_swagger_is_off():
    import server
    from fastapi.testclient import TestClient
    client = TestClient(server.app)
    page = client.get("/docs")
    assert page.status_code == 200 and "text/html" in page.headers["content-type"]
    assert "swagger-ui" not in page.text and "--accent:#0e7a59" in page.text
    assert "openapi.json" in page.text
    assert client.get("/redoc").status_code != 200 or "redoc" not in client.get("/redoc").text.lower()


def test_every_operation_has_documented_responses(schema):
    for path, item in schema["paths"].items():
        for method, op in item.items():
            assert op["responses"], (method, path)
            assert "422" not in op["responses"], (method, path)
    assert "HTTPValidationError" not in schema["components"]["schemas"]
