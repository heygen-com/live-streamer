"""Tests for the Redis-backed text-delta buffer used by avatar streaming."""

from unittest.mock import MagicMock, patch

from movio.api_service.app.service.avatar_realtime_text_stream import append_delta, get_owner_space, is_closed, register_session, stream_key


def test_stream_key_uses_hash_tag_for_cluster_slot() -> None:
    # The {stream_id} braces tell Redis cluster to route all keys for
    # this session to the same slot, so future multi-key ops are safe.
    assert stream_key("abc") == "avatar_stream:{abc}:text"


class TestRegisterSession:
    @patch("movio.api_service.app.service.avatar_realtime_text_stream.get_redis_cache")
    def test_writes_owner_with_ttl(self, mock_get_redis: MagicMock) -> None:
        client = MagicMock()
        mock_get_redis.return_value = client

        register_session("stream_abc", "space1")

        client.set.assert_called_once()
        args, kwargs = client.set.call_args
        assert args[0] == "avatar_stream:{stream_abc}:owner_space"
        assert args[1] == b"space1"
        assert kwargs.get("ex") == 30 * 60


class TestGetOwnerSpace:
    @patch("movio.api_service.app.service.avatar_realtime_text_stream.get_redis_cache")
    def test_returns_decoded_owner(self, mock_get_redis: MagicMock) -> None:
        client = MagicMock()
        client.get.return_value = b"space1"
        mock_get_redis.return_value = client

        assert get_owner_space("stream_abc") == "space1"
        client.get.assert_called_once_with("avatar_stream:{stream_abc}:owner_space")

    @patch("movio.api_service.app.service.avatar_realtime_text_stream.get_redis_cache")
    def test_returns_none_when_missing(self, mock_get_redis: MagicMock) -> None:
        client = MagicMock()
        client.get.return_value = None
        mock_get_redis.return_value = client

        assert get_owner_space("ghost") is None


class TestIsClosed:
    @patch("movio.api_service.app.service.avatar_realtime_text_stream.get_redis_cache")
    def test_true_when_flag_exists(self, mock_get_redis: MagicMock) -> None:
        client = MagicMock()
        client.exists.return_value = 1
        mock_get_redis.return_value = client

        assert is_closed("stream_abc") is True

    @patch("movio.api_service.app.service.avatar_realtime_text_stream.get_redis_cache")
    def test_false_when_flag_missing(self, mock_get_redis: MagicMock) -> None:
        client = MagicMock()
        client.exists.return_value = 0
        mock_get_redis.return_value = client

        assert is_closed("stream_abc") is False


class TestAppendDelta:
    @patch("movio.api_service.app.service.avatar_realtime_text_stream.get_redis_cache")
    def test_appends_with_xadd_and_refreshes_ttls(self, mock_get_redis: MagicMock) -> None:
        client = MagicMock()
        client.incrby.return_value = 11
        mock_get_redis.return_value = client

        result = append_delta("stream_abc", "Hello world", final=False)

        assert result == 11

        # XADD with the stream entry fields
        client.xadd.assert_called_once()
        args, kwargs = client.xadd.call_args
        assert args[0] == "avatar_stream:{stream_abc}:text"
        entry = args[1]
        assert entry[b"delta"] == b"Hello world"
        assert entry[b"final"] == b"0"
        assert kwargs.get("maxlen") == 10_000
        assert kwargs.get("approximate") is True

        # INCRBY the byte counter by len(delta_bytes)
        client.incrby.assert_called_once_with("avatar_stream:{stream_abc}:bytes", 11)

        # Both keys get TTL refreshed
        expire_calls = [c.args for c in client.expire.call_args_list]
        assert ("avatar_stream:{stream_abc}:text", 30 * 60) in expire_calls
        assert ("avatar_stream:{stream_abc}:bytes", 30 * 60) in expire_calls

        # No closed flag on non-final delta
        client.set.assert_not_called()

    @patch("movio.api_service.app.service.avatar_realtime_text_stream.get_redis_cache")
    def test_final_sets_closed_flag(self, mock_get_redis: MagicMock) -> None:
        client = MagicMock()
        client.incrby.return_value = 3
        mock_get_redis.return_value = client

        append_delta("s", "end", final=True)

        client.set.assert_called_once()
        args, kwargs = client.set.call_args
        assert args[0] == "avatar_stream:{s}:closed"
        assert args[1] == b"1"
        assert kwargs.get("ex") == 30 * 60

    @patch("movio.api_service.app.service.avatar_realtime_text_stream.get_redis_cache")
    def test_utf8_multibyte_byte_count(self, mock_get_redis: MagicMock) -> None:
        client = MagicMock()
        client.incrby.return_value = 6
        mock_get_redis.return_value = client

        # "你好" is 6 bytes in UTF-8 (3 + 3), not 2 chars.
        append_delta("s", "你好", final=False)

        client.incrby.assert_called_once_with("avatar_stream:{s}:bytes", 6)
