from datetime import datetime, timedelta, timezone
from typing import Optional

import boto3


class AmazonKVSClient:
    """Amazon Kinesis Video Streams client for HLS streaming."""

    def __init__(self, region_name: str = "us-east-2") -> None:
        """Initialize the KVS client.

        Args:
            region_name: AWS region name (default: us-west-2)
        """
        self.region_name = region_name
        self.kvs_client = boto3.client("kinesisvideo", region_name=region_name)
        self.kvs_archived_media_client = None

    def _get_earliest_fragment_timestamp(self, stream_name: Optional[str] = None, stream_arn: Optional[str] = None) -> datetime:
        """Get the timestamp of the earliest fragment in the stream.

        Args:
            stream_name: Name of the stream
            stream_arn: ARN of the stream

        Returns:
            datetime: Timestamp of the earliest fragment
        """
        list_params = {"StreamName": stream_name} if stream_name else {"StreamARN": stream_arn}  # type: ignore
        list_params["FragmentSelector"] = {  # type: ignore
            "FragmentSelectorType": "SERVER_TIMESTAMP",
            "TimestampRange": {
                "StartTimestamp": datetime(1970, 1, 1, tzinfo=timezone.utc),
                "EndTimestamp": datetime.now(timezone.utc),
            },
        }
        list_params["MaxResults"] = 1  # type: ignore

        response = self.kvs_archived_media_client.list_fragments(**list_params)  # type: ignore
        if response["Fragments"]:
            return response["Fragments"][0]["ServerTimestamp"]
        # If no fragments found, default to current time minus 1 hour
        return datetime.now(timezone.utc)

    def get_hls_streaming_session_url(
        self,
        stream_name: Optional[str] = None,
        stream_arn: Optional[str] = None,
        playback_mode: str = "LIVE_REPLAY",
        hls_fragment_selector_type: str = "SERVER_TIMESTAMP",
        container_format: str = "FRAGMENTED_MP4",
        discontinuity_mode: str = "ALWAYS",
        display_fragment_timestamp: str = "NEVER",
        expires: int = 43200,
        max_media_playlist_fragment_results: Optional[int] = None,
    ) -> str:
        """Get HLS streaming session URL for a Kinesis Video Stream.

        Args:
            stream_name: Name of the stream (either stream_name or stream_arn is required)
            stream_arn: ARN of the stream (either stream_name or stream_arn is required)
            playback_mode: Playback mode - LIVE or ON_DEMAND (default: ON_DEMAND)
            hls_fragment_selector_type: Fragment selector type (default: SERVER_TIMESTAMP)
            container_format: Container format (default: FRAGMENTED_MP4)
            discontinuity_mode: Discontinuity mode (default: ALWAYS)
            display_fragment_timestamp: Display fragment timestamp (default: NEVER)
            expires: Expiration time in seconds (default: 43200 = 12 hours)
            max_media_playlist_fragment_results: Maximum number of fragments in playlist

        Returns:
            str: HLS streaming session URL

        Raises:
            ValueError: If neither stream_name nor stream_arn is provided
        """
        if not stream_name and not stream_arn:
            raise ValueError("Either stream_name or stream_arn must be provided")

        # Get data endpoint for HLS streaming
        get_endpoint_params = {"APIName": "GET_HLS_STREAMING_SESSION_URL"}
        if stream_name:
            get_endpoint_params["StreamName"] = stream_name
        elif stream_arn:
            get_endpoint_params["StreamARN"] = stream_arn

        endpoint_response = self.kvs_client.get_data_endpoint(**get_endpoint_params)
        data_endpoint = endpoint_response["DataEndpoint"]

        # Create archived media client with the data endpoint
        self.kvs_archived_media_client = boto3.client(
            "kinesis-video-archived-media",
            region_name=self.region_name,
            endpoint_url=data_endpoint,
        )

        # Get HLS streaming session URL
        hls_params = {
            "PlaybackMode": playback_mode,
            "HLSFragmentSelector": {"FragmentSelectorType": hls_fragment_selector_type},
            "ContainerFormat": container_format,
            "DiscontinuityMode": discontinuity_mode,
            "DisplayFragmentTimestamp": display_fragment_timestamp,
            "Expires": expires,
        }

        # For ON_DEMAND mode, add TimestampRange starting from the earliest fragment
        if playback_mode == "ON_DEMAND" or playback_mode == "LIVE_REPLAY":
            start_timestamp = self._get_earliest_fragment_timestamp(stream_name, stream_arn)
            print(f"Start timestamp: {start_timestamp}")
            print(f"End timestamp: {datetime.now(timezone.utc) + timedelta(hours=1)}")
            hls_params["HLSFragmentSelector"]["TimestampRange"] = {  # type: ignore
                "StartTimestamp": start_timestamp - timedelta(hours=1),
                "EndTimestamp": datetime.now(timezone.utc) + timedelta(hours=1),
            }
            print(f"HLS fragment selector: {hls_params['HLSFragmentSelector']}")

        if stream_name:
            hls_params["StreamName"] = stream_name
        elif stream_arn:
            hls_params["StreamARN"] = stream_arn

        if max_media_playlist_fragment_results is not None:
            hls_params["MaxMediaPlaylistFragmentResults"] = max_media_playlist_fragment_results

        hls_response = self.kvs_archived_media_client.get_hls_streaming_session_url(**hls_params)  # type: ignore
        return hls_response["HLSStreamingSessionURL"]


if __name__ == "__main__":
    client = AmazonKVSClient()
    print(client.get_hls_streaming_session_url(stream_name="a2163c4908e24e51affb5e315b7dd61c-mughncYH-575f7573-0b84-45c1-bf0b-d7ee3ac70714"))
