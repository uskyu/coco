"""Opt-in hosted video understanding via the Responses API."""

import os
import re
from ipaddress import ip_address
from pathlib import Path

import httpx


def _valid_base(url: httpx.URL) -> bool:
    if not url.host or url.userinfo or url.query or url.fragment:
        return False
    if url.scheme == "https":
        return True
    if url.scheme != "http":
        return False
    return url.host == "localhost" or ip_address(url.host).is_loopback


def _answer(response: dict, file_id: str) -> str:
    if response["status"] != "completed":
        raise ValueError
    calls = set()
    read = False
    parts = []
    for item in response["output"]:
        if item.get("status") != "completed":
            continue
        if item["type"] == "message" and item.get("role") == "assistant" and read:
            parts.extend(
                part["text"] for part in item["content"] if part["type"] == "output_text"
            )
        if item.get("execution") != "server":
            continue
        if item["type"] == "video_read_call" and item.get("file_id") == file_id:
            if item.get("call_id"):
                calls.add(item["call_id"])
        elif item["type"] == "video_read_call_output" and item["call_id"] in calls:
            media = item.get("output")
            if isinstance(media, dict) and (media.get("frames") or media.get("audio")):
                read = True
    text = "\n".join(parts).strip()
    if not text:
        raise ValueError
    return text


async def analyze_video(path: Path, prompt: str) -> str:
    """Use an explicitly configured API root (including any /v1 prefix)."""
    base = os.getenv("COCO_VIDEO_BASE_URL", "").strip()
    key = os.getenv("COCO_VIDEO_API_KEY", "").strip()
    model = os.getenv("COCO_VIDEO_MODEL", "").strip()
    bridge = os.getenv("COCO_SUB2API_CODEX_VIDEO") == "1"
    if bridge and path.suffix.lower() != ".mp4":
        raise RuntimeError("Sub2API Codex video staging requires MP4.")
    stage = "configuration"
    try:
        url = httpx.URL(base)
        if not key or not model or not _valid_base(url):
            raise ValueError
        async with httpx.AsyncClient(
            base_url=url,
            headers={"Authorization": f"Bearer {key}"},
            timeout=180,
            trust_env=False,
        ) as client:
            stage = "upload"
            with path.open("rb") as video:
                upload = await client.post(
                    "files", data={"purpose": "user_data"}, files={"file": video},
                    headers={"X-Sub2API-Video-Backend": "codex"} if bridge else {},
                )
            if bridge and upload.status_code == 404:
                stage = "upload (404: check Sub2API codex_video_read_bridge and group)"
            file_id = upload.raise_for_status().json()["id"]
            if not re.fullmatch(r"[A-Za-z0-9_-]+", file_id):
                raise ValueError
            stage = "analysis"
            try:
                content = [
                    {
                        "type": "input_video_reference",
                        "execution": "server",
                        "file_id": file_id,
                    },
                    {"type": "input_text", "text": prompt},
                ]
                response = await client.post(
                    "responses",
                    json={
                        "model": model,
                        "store": False,
                        "tools": [{"type": "video_read", "execution": "server"}],
                        "input": [{"role": "user", "content": content}],
                    },
                )
                return _answer(response.raise_for_status().json(), file_id)
            finally:
                stage = "cleanup"
                deletion = await client.delete(f"files/{file_id}")
                if deletion.raise_for_status().json()["deleted"] is not True:
                    raise ValueError
                stage = "analysis"
    except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError, LookupError, TypeError, AttributeError):
        raise RuntimeError(f"Native video {stage} failed.") from None
