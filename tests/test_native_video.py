import json
from functools import partial

import httpx
import pytest

from coco.native_video import analyze_video


@pytest.fixture
def video(tmp_path, monkeypatch):
    monkeypatch.delenv("COCO_SUB2API_CODEX_VIDEO", raising=False)
    monkeypatch.setenv("COCO_VIDEO_BASE_URL", "https://example.test/v1/")
    monkeypatch.setenv("COCO_VIDEO_API_KEY", "secret")
    monkeypatch.setenv("COCO_VIDEO_MODEL", "test-model")
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"fake-video")
    requests = []
    call = {"call_id": "abc", "execution": "server", "status": "completed"}
    output = [
        {**call, "type": "video_read_call", "file_id": "file-1"},
        {
            **call,
            "type": "video_read_call_output",
            "output": {"frames": [{"timestamp_seconds": 0}]},
        },
        {
            "type": "message",
            "status": "completed",
            "role": "assistant",
            "content": [{"type": "output_text", "text": " A rally. "}],
        },
    ]
    replies = [
        httpx.Response(200, json={"id": "file-1"}),
        httpx.Response(200, json={"status": "completed", "output": output}),
        httpx.Response(200, json={"deleted": True}),
    ]

    def handle(request):
        requests.append(request)
        return replies.pop(0)

    monkeypatch.setattr(
        httpx, "AsyncClient", partial(httpx.AsyncClient, transport=httpx.MockTransport(handle))
    )
    return path, requests, replies


async def test_codex_backend(video, monkeypatch):
    path, requests, replies = video
    monkeypatch.setenv("COCO_SUB2API_CODEX_VIDEO", "1")
    with pytest.raises(RuntimeError, match="MP4"):
        await analyze_video(path.with_suffix(".webm"), "Describe")
    assert not requests
    await analyze_video(path, "Describe")
    assert [req.headers.get("X-Sub2API-Video-Backend") for req in requests] == ["codex", None, None]
    replies.append(httpx.Response(404))
    with pytest.raises(RuntimeError, match="codex_video_read_bridge"):
        await analyze_video(path, "Describe")


@pytest.mark.parametrize("base", ["https://example.test/v1/", "http://127.0.0.1:8080/v1"])
async def test_hosted_read(video, monkeypatch, base):
    path, requests, _ = video
    monkeypatch.setenv("COCO_VIDEO_BASE_URL", base)
    assert await analyze_video(path, "Describe") == "A rally."
    assert [(req.method, req.url.path) for req in requests] == [
        ("POST", "/v1/files"),
        ("POST", "/v1/responses"),
        ("DELETE", "/v1/files/file-1"),
    ]
    assert all(req.headers["Authorization"] == "Bearer secret" for req in requests)
    assert all("X-Sub2API-Video-Backend" not in req.headers for req in requests)
    assert b'name="purpose"\r\n\r\nuser_data' in requests[0].content
    assert b"fake-video" in requests[0].content
    body = json.loads(requests[1].content)
    assert body["model"] == "test-model" and body["store"] is False
    assert body["tools"] == [{"type": "video_read", "execution": "server"}]
    assert body["input"][0]["content"] == [
        {"type": "input_video_reference", "execution": "server", "file_id": "file-1"},
        {"type": "input_text", "text": "Describe"},
    ]


@pytest.mark.parametrize("name,value", [
    ("BASE_URL", ""), ("API_KEY", " "), ("MODEL", ""),
    ("BASE_URL", "http://localhost.example/v1"),
    ("BASE_URL", "https://user:secret@example.test"),
])
async def test_requires_opt_in(video, monkeypatch, name, value):
    path, requests, _ = video
    monkeypatch.setenv(f"COCO_VIDEO_{name}", value)
    with pytest.raises(RuntimeError, match="configuration"):
        await analyze_video(path, "Describe")
    assert not requests


@pytest.mark.parametrize("change", [
    {"call_id": "wrong"}, {"execution": "client"}, {"output": "diagnostic"},
    {"output": {}}, {"type": "video_metadata_call_output"},
])
async def test_requires_media_result(video, change):
    path, requests, replies = video
    data = replies[1].json()
    data["output"][1].update(change)
    replies[1] = httpx.Response(200, json=data)
    with pytest.raises(RuntimeError, match="analysis"):
        await analyze_video(path, "Describe")
    assert requests[-1].method == "DELETE"


@pytest.mark.parametrize("index,stage", [(0, "upload"), (1, "analysis"), (2, "cleanup")])
async def test_safe_failure(video, index, stage):
    path, requests, replies = video
    replies[index] = httpx.Response(500, text="secret")
    with pytest.raises(RuntimeError) as error:
        await analyze_video(path, "private prompt")
    assert str(error.value) == f"Native video {stage} failed."
    assert len(requests) == (1 if index == 0 else 3)
    if index:
        assert requests[-1].method == "DELETE"
