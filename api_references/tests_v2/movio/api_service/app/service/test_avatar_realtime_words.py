"""Tests for the SSE word-timestamp streaming service."""

import json
from http import HTTPStatus
from typing import Optional
from unittest.mock import MagicMock, patch

import pytest

from movio.api_service.app.service.avatar_realtime_words import iter_word_events
from movio.common.exceptions import MovioException


def _mock_workflow(
    space_id: str = "space1",
    execution_status: int = 1,
    end_reason: Optional[str] = None,
) -> MagicMock:
    from heygen.services.workflow_service.schemas.common import ExecutionStatus

    wf = MagicMock()
    wf.space_id = space_id
    wf.execution_status = ExecutionStatus(execution_status)
    if end_reason is not None:
        output = MagicMock()
        output.model_dump.return_value = {"end_reason": end_reason}
        wf.output = output
    else:
        wf.output = None
    return wf


def _xread_responses(*batches):
    """Build a sequence of xread responses. Each batch is a list of (id, fields) tuples,
    framed as redis-py's XREAD shape `[(stream_name, [(id, fields), ...])]`."""
    return [[(b"avatar_stream:{s1}:words", list(batch))] for batch in batches]


def _entry(word: str, start: float, end: float, entry_id: bytes = b"0-1"):
    return (
        entry_id,
        {b"word": word.encode(), b"start": repr(start).encode(), b"end": repr(end).encode()},
    )


class TestIterWordEvents:
    @patch("heygen.core.common.clients.workflow_service.WorkflowService")
    def test_raises_not_found_for_unknown_session(self, mock_wf_svc_cls: MagicMock) -> None:
        mock_wf_svc_cls.return_value.get_workflow.return_value = None

        gen = iter_word_events("missing", "space1")
        with pytest.raises(MovioException) as exc_info:
            next(gen)
        assert exc_info.value.http_status == HTTPStatus.NOT_FOUND

    @patch("heygen.core.common.clients.workflow_service.WorkflowService")
    def test_raises_not_found_for_wrong_space(self, mock_wf_svc_cls: MagicMock) -> None:
        mock_wf_svc_cls.return_value.get_workflow.return_value = _mock_workflow(space_id="other_space")

        gen = iter_word_events("s1", "space1")
        with pytest.raises(MovioException) as exc_info:
            next(gen)
        assert exc_info.value.http_status == HTTPStatus.NOT_FOUND

    @patch("core.cache.base.get_redis_cache")
    @patch("heygen.core.common.clients.workflow_service.WorkflowService")
    def test_running_session_streams_words_then_end(self, mock_wf_svc_cls: MagicMock, mock_redis_cls: MagicMock) -> None:
        # First xread returns words; second returns nothing and the workflow
        # is now COMPLETED, which closes the stream with an end event.
        running = _mock_workflow(execution_status=1)
        completed = _mock_workflow(execution_status=2, end_reason="final_marker")

        # Workflow get_workflow is called twice in this test: once upfront
        # (running) and once in the no-entries branch (completed).
        mock_wf_svc_cls.return_value.get_workflow.side_effect = [running, completed]
        # Enough words to trip the 1s window flush.
        responses = _xread_responses(
            [_entry("Hello", 0.0, 0.5), _entry("world", 0.6, 1.1, entry_id=b"0-2")],
            [],
        )
        mock_redis_cls.return_value.xread.side_effect = responses

        frames = list(iter_word_events("s1", "space1"))

        # One batch frame with both words, then end frame.
        data_frames = [f for f in frames if f.startswith("data: ")]
        end_frames = [f for f in frames if f.startswith("event: end")]

        assert len(data_frames) == 1
        payload = json.loads(data_frames[0][len("data: ") :])
        assert [w["word"] for w in payload["words"]] == ["Hello", "world"]
        assert payload["words"][0]["start"] == 0.0
        assert payload["words"][1]["end"] == pytest.approx(1.1)

        assert len(end_frames) == 1
        end_payload = json.loads(end_frames[0].split("data: ", 1)[1])
        assert end_payload["reason"] == "final_marker"

    @patch("heygen.core.common.clients.workflow_service.WorkflowService")
    def test_failed_workflow_emits_error_end(self, mock_wf_svc_cls: MagicMock) -> None:
        mock_wf_svc_cls.return_value.get_workflow.return_value = _mock_workflow(execution_status=3)

        frames = list(iter_word_events("s1", "space1"))

        assert any(f.startswith("event: end") and "error" in f for f in frames)

    @patch("movio.api_service.app.service.avatar_realtime_words._read_s3_words")
    @patch("heygen.core.common.clients.workflow_service.WorkflowService")
    def test_completed_session_replays_from_s3_snapshot(self, mock_wf_svc_cls: MagicMock, mock_read_s3: MagicMock) -> None:
        mock_wf_svc_cls.return_value.get_workflow.return_value = _mock_workflow(execution_status=2, end_reason="idle_timeout")
        mock_read_s3.return_value = [
            {"word": "Hi", "start": 0.0, "end": 0.2},
            {"word": ".", "start": 0.2, "end": 0.22},
        ]

        frames = list(iter_word_events("s1", "space1"))

        data_frames = [f for f in frames if f.startswith("data: ")]
        end_frames = [f for f in frames if f.startswith("event: end")]

        assert len(data_frames) >= 1
        all_words = []
        for f in data_frames:
            all_words.extend(json.loads(f[len("data: ") :])["words"])
        assert [w["word"] for w in all_words] == ["Hi", "."]

        end_payload = json.loads(end_frames[-1].split("data: ", 1)[1])
        assert end_payload["reason"] == "idle_timeout"

    @patch("core.cache.base.get_redis_cache")
    @patch("movio.api_service.app.service.avatar_realtime_words._read_s3_words", return_value=None)
    @patch("heygen.core.common.clients.workflow_service.WorkflowService")
    def test_completed_session_without_s3_falls_back_to_redis(
        self, mock_wf_svc_cls: MagicMock, _mock_read_s3: MagicMock, mock_redis_cls: MagicMock
    ) -> None:
        # On the first check the workflow is COMPLETED but S3 has nothing;
        # we fall through to the Redis-tail loop. Inside that loop we re-
        # fetch the workflow once to confirm it's still terminal, then exit.
        completed = _mock_workflow(execution_status=2, end_reason="final_marker")
        mock_wf_svc_cls.return_value.get_workflow.side_effect = [completed, completed]
        mock_redis_cls.return_value.xread.side_effect = [[]]

        frames = list(iter_word_events("s1", "space1"))

        end_frames = [f for f in frames if f.startswith("event: end")]
        assert len(end_frames) == 1
        end_payload = json.loads(end_frames[0].split("data: ", 1)[1])
        assert end_payload["reason"] == "final_marker"

    @patch("core.cache.base.get_redis_cache")
    @patch("heygen.core.common.clients.workflow_service.WorkflowService")
    def test_batch_flushes_at_10_words_safety_cap(self, mock_wf_svc_cls: MagicMock, mock_redis_cls: MagicMock) -> None:
        # 10 words all within a <1s window — the count cap should still flush.
        running = _mock_workflow(execution_status=1)
        completed = _mock_workflow(execution_status=2, end_reason="final_marker")
        mock_wf_svc_cls.return_value.get_workflow.side_effect = [running, completed]

        rapid_words = [_entry(f"w{i}", i * 0.01, i * 0.01 + 0.005, entry_id=f"0-{i}".encode()) for i in range(10)]
        mock_redis_cls.return_value.xread.side_effect = _xread_responses(rapid_words, [])

        frames = list(iter_word_events("s1", "space1"))
        data_frames = [f for f in frames if f.startswith("data: ")]

        # 10 words / 10-per-batch cap == 1 batch frame.
        assert len(data_frames) == 1
        payload = json.loads(data_frames[0][len("data: ") :])
        assert len(payload["words"]) == 10
