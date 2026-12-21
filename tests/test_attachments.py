"""에이전트가 만든 그림·파일을 relay 에 올려 방에 보낸다 (skytower #201)."""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from gateway.config import PlatformConfig

CHAT = "skytower:testAgentId:7:3"
STORED = {"file_path": "/attachments/testAgentId/0123abcd.png", "file_name": "flags.png",
          "mime_type": "image/png", "size": 7}


def _adapter(capabilities=None):
    from skytower_plugin.adapter import SkyTowerAdapter
    adapter = SkyTowerAdapter(PlatformConfig(enabled=True, extra={
        "token": "testAgentId:testRawToken", "url": "http://localhost:4000/"}))
    adapter._sio = AsyncMock()
    adapter._sio.connected = True
    adapter._relay_capabilities = {"attachments": True} if capabilities is None else capabilities
    return adapter


def _relay(status=201, body=None):
    """httpx.AsyncClient 를 흉내 낸다. (patch 대상, post mock) 을 돌려준다."""
    resp = MagicMock()
    resp.status_code = status
    resp.text = "refused"
    resp.json.return_value = STORED if body is None else body
    client = MagicMock()
    client.post = AsyncMock(return_value=resp)
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=client)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return patch("httpx.AsyncClient", return_value=ctx), client.post


def _done_payloads(adapter):
    calls = adapter._sio.emit.call_args_list + adapter._sio.call.call_args_list
    return [c[0][1] for c in calls if c[0][0] == "message_done"]


class TestSendAttachment:
    @pytest.mark.asyncio
    async def test_image_is_uploaded_then_sent_as_one_message(self, tmp_path):
        image = tmp_path / "flags.png"
        image.write_bytes(b"PNGDATA")
        adapter = _adapter()
        client, post = _relay()

        with client:
            result = await adapter.send_image_file(CHAT, str(image), caption="시안입니다", reply_to="42")

        assert result.success is True
        url = post.call_args[0][0]
        assert url == "http://localhost:4000/api/agents/attachments"
        assert post.call_args[1]["headers"] == {"Authorization": "Bearer testAgentId:testRawToken"}
        assert post.call_args[1]["files"] == {"file": ("flags.png", b"PNGDATA", "image/png")}
        assert _done_payloads(adapter) == [{
            "content": "시안입니다", "type": "text",
            "file_path": STORED["file_path"], "file_name": "flags.png", "mime_type": "image/png",
            "target_conversation_id": 3, "reply_to_id": 42,
        }]

    @pytest.mark.asyncio
    async def test_no_caption_and_thread(self, tmp_path):
        image = tmp_path / "a.png"
        image.write_bytes(b"x")
        adapter = _adapter()
        adapter._current_thread_root.set(11)
        client, _ = _relay()

        with client:
            await adapter.send_image_file(CHAT, str(image))

        payload = _done_payloads(adapter)[0]
        assert payload["content"] == ""
        assert payload["target_thread_root_id"] == 11

    @pytest.mark.asyncio
    async def test_ack_message_id_is_returned(self, tmp_path):
        image = tmp_path / "a.png"
        image.write_bytes(b"x")
        adapter = _adapter({"attachments": True, "message_ack": True})
        adapter._sio.call.return_value = {"message_id": 99}
        client, _ = _relay()

        with client:
            result = await adapter.send_image_file(CHAT, str(image))

        assert result.message_id == "99"

    @pytest.mark.asyncio
    async def test_document_keeps_the_given_name(self, tmp_path):
        doc = tmp_path / "tmp1234.bin"
        doc.write_bytes(b"%PDF")
        adapter = _adapter()
        client, post = _relay(body={"file_path": "/attachments/testAgentId/ff.pdf"})

        with client:
            await adapter.send_document(CHAT, str(doc), caption="보고서", file_name="report.pdf")

        assert post.call_args[1]["files"] == {"file": ("report.pdf", b"%PDF", "application/pdf")}
        payload = _done_payloads(adapter)[0]
        assert payload["file_name"] == "report.pdf"
        assert payload["mime_type"] == "application/pdf"

    @pytest.mark.asyncio
    async def test_video_and_voice_go_the_same_way(self, tmp_path):
        clip = tmp_path / "clip.mp4"
        clip.write_bytes(b"v")
        adapter = _adapter()
        client, post = _relay(body={"file_path": "/attachments/testAgentId/aa.mp4"})

        with client:
            await adapter.send_video(CHAT, str(clip))
            await adapter.send_voice(CHAT, str(clip))

        assert post.call_count == 2
        assert [p["file_path"] for p in _done_payloads(adapter)] == ["/attachments/testAgentId/aa.mp4"] * 2


class TestFallback:
    """올리지 못하면 Hermes 기본 동작(전달 실패 안내)으로 돌아간다 — 첨부 없는 글만 나간다."""

    @pytest.mark.asyncio
    async def test_old_relay_without_capability(self, tmp_path):
        image = tmp_path / "a.png"
        image.write_bytes(b"x")
        adapter = _adapter(capabilities={})
        client, post = _relay()

        with client:
            await adapter.send_image_file(CHAT, str(image), caption="시안")

        post.assert_not_called()
        assert all("file_path" not in p for p in _done_payloads(adapter))

    @pytest.mark.asyncio
    async def test_upload_refused(self, tmp_path):
        image = tmp_path / "big.png"
        image.write_bytes(b"x")
        adapter = _adapter()
        client, post = _relay(status=413)

        with client:
            await adapter.send_image_file(CHAT, str(image))

        post.assert_called_once()
        assert all("file_path" not in p for p in _done_payloads(adapter))

    @pytest.mark.asyncio
    async def test_missing_file(self, tmp_path):
        adapter = _adapter()
        client, post = _relay()

        with client:
            await adapter.send_image_file(CHAT, str(tmp_path / "nope.png"))

        post.assert_not_called()
        payloads = _done_payloads(adapter)
        assert all("file_path" not in p for p in payloads)
        assert all(str(tmp_path) not in (p.get("content") or "") for p in payloads), "PC 경로는 대화로 나가지 않는다"
