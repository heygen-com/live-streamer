"""Abort-stream activity for Avatar Realtime.

Writes a terminal `complete.json` with an `error` field to the TTS stream
prefix so the inference pipeline (which polls that key as its exit condition)
stops promptly when the workflow fails. Idempotent: if a `complete.json`
already exists (success path wrote one), the abort is a no-op so a real
success marker is not clobbered.
"""

import json
import logging
from typing import Tuple

import boto3
from botocore.exceptions import ClientError
from temporalio import activity

from heygen.temporal.activity.core.registry import TemporalCoreActivity
from heygen.temporal.model.avatar_realtime import AvatarRealtimeAbortStreamActivityInput, AvatarRealtimeAbortStreamActivityOutput

logger = logging.getLogger(__name__)


def _parse_s3_uri(uri: str) -> Tuple[str, str]:
    if not uri.startswith("s3://"):
        raise ValueError(f"Invalid S3 URI: {uri}")
    bucket, _, prefix = uri[len("s3://") :].partition("/")
    if not bucket or not prefix:
        raise ValueError(f"Invalid S3 URI: {uri}")
    return bucket, prefix


class AvatarRealtimeAbortStreamActivity:
    @activity.defn(name=TemporalCoreActivity.AVATAR_REALTIME_ABORT_STREAM)
    def avatar_realtime_abort_stream_activity(self, input: AvatarRealtimeAbortStreamActivityInput) -> AvatarRealtimeAbortStreamActivityOutput:
        bucket, prefix = _parse_s3_uri(input.tts_stream_location)
        key = f"{prefix}/complete.json"
        s3 = boto3.client("s3")

        try:
            s3.head_object(Bucket=bucket, Key=key)
            logger.info("complete.json already exists at %s; skipping abort write", input.tts_stream_location)
            return AvatarRealtimeAbortStreamActivityOutput(aborted=False)
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") not in ("404", "NoSuchKey", "NotFound"):
                raise

        body = json.dumps({"error": input.error, "total_chunks": 0}).encode()
        s3.put_object(Bucket=bucket, Key=key, Body=body, ContentType="application/json")
        logger.info("Wrote abort sentinel to %s: %s", input.tts_stream_location, input.error)
        return AvatarRealtimeAbortStreamActivityOutput(aborted=True)
