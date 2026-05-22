import logging
import os
from typing import Optional

import gi
import numpy as np

gi.require_version("Gst", "1.0")
gi.require_version("GstApp", "1.0")

from gi.repository import GLib, Gst


class KVSStreamer:
    """Stream audio and video frames to Amazon Kinesis Video Streams using GStreamer"""

    def __init__(
        self,
        stream_name: str,
        width: int,
        height: int,
        fps: int = 25,
        audio_sample_rate: int = 48000,
        audio_channels: int = 2,
        enable_audio: bool = True,
        aws_access_key_id: Optional[str] = None,
        aws_secret_access_key: Optional[str] = None,
        aws_region: str = "us-east-2",
    ) -> None:
        self.stream_name = stream_name
        self.aws_region = aws_region
        self.pipeline: Optional[Gst.Pipeline] = None
        self.video_appsrc: Optional[Gst.Element] = None
        self.audio_appsrc: Optional[Gst.Element] = None
        self.frame_count = 0
        self.audio_sample_count = 0
        self.fps = fps
        self.width = width
        self.height = height
        self.enable_audio = enable_audio
        self.audio_sample_rate = audio_sample_rate
        self.audio_channels = audio_channels
        self.is_started = False
        self.start_time = 0  # Common reference point for A/V sync
        self.aws_access_key_id = aws_access_key_id or os.getenv("SURREAL_NEW_AWS_S3_ACCESS_ID")
        self.aws_secret_access_key = aws_secret_access_key or os.getenv("SURREAL_NEW_AWS_S3_ACCESS_KEY")
        # Initialize GStreamer
        self.Gst = Gst
        self.GLib = GLib
        Gst.init(None)

    def create_pipeline(self) -> None:
        """
        Create GStreamer pipeline with kvssink
        We can build more steps such as ffmpeg integration in the future.

        Pipeline structure:
        Video: appsrc -> videoconvert -> x264enc -> h264parse -> kvssink
        Audio: appsrc -> audioconvert -> avenc_aac -> kvssink
        """
        # Build the GStreamer pipeline
        # Ensure all numeric values are integers for GStreamer
        key_frame_interval = self.fps * 2

        # Build video pipeline
        # is-live=false because frame generation is not real-time (prevents frame drops)
        pipeline_str = (
            f"appsrc name=video_source format=GST_FORMAT_TIME is-live=false do-timestamp=false ! "
            f"video/x-raw,format=RGB,width={self.width},height={self.height},framerate={self.fps}/1 ! "
            f"videoconvert ! "
            f"video/x-raw,format=I420 ! "
            f"x264enc bframes=0 key-int-max={key_frame_interval} bitrate=2048 "
            f"tune=zerolatency speed-preset=ultrafast byte-stream=false ! "
            f"h264parse config-interval=-1 ! "
            f"video/x-h264,stream-format=avc,alignment=au,profile=baseline ! "
        )

        # Add audio pipeline if enabled
        if self.enable_audio:
            pipeline_str += (
                f"kvssink name=sink "
                f'stream-name="{self.stream_name}" '
                f'aws-region="{self.aws_region}" '
                f"storage-size=512 "
                f'access-key="{self.aws_access_key_id}" '
                f'secret-key="{self.aws_secret_access_key}" '
                f"appsrc name=audio_source format=GST_FORMAT_TIME is-live=false do-timestamp=false ! "
                f"audio/x-raw,format=S16LE,rate={self.audio_sample_rate},channels={self.audio_channels},layout=interleaved ! "  # noqa
                f"audioconvert ! "
                f"avenc_aac bitrate=128000 ! "
                f"aacparse ! "
                f"audio/mpeg,mpegversion=4,stream-format=raw ! "
                f"queue ! "
                f"sink."
            )
        else:
            pipeline_str += (
                f"kvssink name=sink "
                f'stream-name="{self.stream_name}" '
                f'aws-region="{self.aws_region}" '
                f"storage-size=512 "
                f'access-key="{self.aws_access_key_id}" '
                f'secret-key="{self.aws_secret_access_key}" '
            )

        logging.info(f"Creating GStreamer pipeline for KVS stream: {self.stream_name}")

        try:
            self.pipeline = self.Gst.parse_launch(pipeline_str)
        except Exception as e:
            logging.error(f"Error creating pipeline: {e}")
            raise

        assert self.pipeline is not None

        # Get the video appsrc element
        self.video_appsrc = self.pipeline.get_by_name("video_source")
        if not self.video_appsrc:
            raise RuntimeError("Failed to get video appsrc element")

        assert self.video_appsrc is not None

        # Configure video appsrc for manual pushing (not callback-based)
        # is-live=False because frame generation is not real-time (prevents frame drops)
        self.video_appsrc.set_property("format", self.Gst.Format.TIME)
        self.video_appsrc.set_property("is-live", False)
        self.video_appsrc.set_property("do-timestamp", False)  # We'll set timestamps manually
        self.video_appsrc.set_property("block", False)  # Non-blocking mode

        # Set caps for video appsrc - RGB format (NHWC from PyTorch)
        video_caps = self.Gst.Caps.from_string(f"video/x-raw,format=RGB,width={self.width},height={self.height},framerate={self.fps}/1")
        self.video_appsrc.set_property("caps", video_caps)

        # Get and configure audio appsrc if enabled
        if self.enable_audio:
            self.audio_appsrc = self.pipeline.get_by_name("audio_source")
            if not self.audio_appsrc:
                raise RuntimeError("Failed to get audio appsrc element")

            # Configure audio appsrc
            # is-live=False to match video (prevents drops when data isn't real-time)
            self.audio_appsrc.set_property("format", self.Gst.Format.TIME)
            self.audio_appsrc.set_property("is-live", False)
            self.audio_appsrc.set_property("do-timestamp", False)
            self.audio_appsrc.set_property("block", False)

            # Set caps for audio appsrc - S16LE is 16-bit signed PCM little-endian
            audio_caps = self.Gst.Caps.from_string(
                f"audio/x-raw,format=S16LE,rate={self.audio_sample_rate},channels={self.audio_channels},layout=interleaved"
            )
            self.audio_appsrc.set_property("caps", audio_caps)

        # Setup bus to watch for messages
        bus = self.pipeline.get_bus()
        bus.add_signal_watch()
        bus.connect("message", self.on_bus_message)

    def on_bus_message(self, _bus: Gst.Bus, message: Gst.Message) -> None:
        """Handle GStreamer bus messages"""
        t = message.type

        if t == self.Gst.MessageType.EOS:
            logging.info("End of stream")
            self.stop()
        elif t == self.Gst.MessageType.ERROR:
            err, debug = message.parse_error()
            logging.error(f"GStreamer Error: {err}, {debug}")
        elif t == self.Gst.MessageType.WARNING:
            warn, debug = message.parse_warning()
            logging.warning(f"GStreamer Warning: {warn}, {debug}")

    def start(self) -> None:
        """Start the GStreamer pipeline"""
        if self.is_started:
            logging.warning("KVSStreamer already started")
            return

        audio_info = ""
        if self.enable_audio:
            audio_info = f" + audio ({self.audio_sample_rate}Hz, {self.audio_channels}ch)"

        logging.info(f"Starting KVS stream: {self.stream_name} (video: {self.width}x{self.height} @ {self.fps} fps{audio_info})")
        logging.info(f"AWS Region: {self.aws_region}")

        # Create pipeline
        self.create_pipeline()

        # Start playing
        ret = self.pipeline.set_state(self.Gst.State.PLAYING)  # type: ignore
        if ret == self.Gst.StateChangeReturn.FAILURE:
            raise RuntimeError("Unable to set pipeline to playing state")

        self.is_started = True
        # For pre-recorded/generated content, start both A/V at timestamp 0
        # This ensures they stay synchronized relative to content time, not wall-clock time
        self.start_time = 0
        logging.info("KVS Pipeline started successfully")

    def push_frames(self, frames: np.ndarray) -> None:  # type: ignore
        """
        Push a batch of frames to the KVS stream

        Args:
            fg_frames_cpu: Tensor of shape (N, H, W, 3) in RGB format, dtype uint8
            This is the output from renders_to_results_and_postprocess
        """
        if not self.is_started:
            raise RuntimeError("KVSStreamer not started. Call start() first.")

        # Process each frame in the batch
        for frame in frames:
            # frame is (H, W, 3) RGB uint8 from PyTorch
            # Make sure it's contiguous in memory
            if not frame.flags["C_CONTIGUOUS"]:
                frame = np.ascontiguousarray(frame)

            # Get raw data bytes
            data = frame.tobytes()

            # Create GStreamer buffer with the exact data
            buf = self.Gst.Buffer.new_wrapped(data)

            # Set buffer timestamp - based on frame index relative to start time
            # This ensures video stays synchronized with audio
            timestamp = self.start_time + (self.frame_count * self.Gst.SECOND // self.fps)
            buf.pts = timestamp
            buf.duration = self.Gst.SECOND // self.fps

            # Push buffer to pipeline
            ret = self.video_appsrc.emit("push-buffer", buf)  # type: ignore

            if ret != self.Gst.FlowReturn.OK:
                logging.warning(f"Error pushing video buffer: {ret}")

            self.frame_count += 1

            if self.frame_count % 100 == 0:
                video_time_sec = self.frame_count / self.fps
                logging.info(f"Streamed {self.frame_count} frames to KVS (video time: {video_time_sec:.2f}s)")

    def push_audio(self, audio_data: np.ndarray) -> None:  # type: ignore
        """
        Push audio samples to the KVS stream

        Args:
            audio_data: Numpy array of audio samples
            - For mono: shape (N,) where N is number of samples
            - For stereo: shape (N, 2) where N is number of sample frames
            - dtype should be int16 (S16LE format)

        """
        if not self.is_started:
            raise RuntimeError("KVSStreamer not started. Call start() first.")

        if not self.enable_audio:
            logging.warning("Audio is disabled, cannot push audio data")
            return

        # Ensure correct shape
        if audio_data.ndim == 1 and self.audio_channels == 1:
            # Mono audio is fine
            pass
        elif audio_data.ndim == 2 and audio_data.shape[1] == self.audio_channels:
            # Multi-channel audio with correct number of channels
            pass
        else:
            raise ValueError(f"Audio data shape {audio_data.shape} doesn't match expected channels {self.audio_channels}")

        # Ensure int16 dtype
        if audio_data.dtype != np.int16:
            logging.warning(f"Converting audio from {audio_data.dtype} to int16")
            audio_data = audio_data.astype(np.int16)

        # Make sure it's contiguous in memory
        if not audio_data.flags["C_CONTIGUOUS"]:
            audio_data = np.ascontiguousarray(audio_data)

        # Get raw data bytes
        data = audio_data.tobytes()

        # Create GStreamer buffer
        buf = self.Gst.Buffer.new_wrapped(data)

        # Calculate timestamp based on sample count - relative to common start time
        # This ensures audio stays synchronized with video
        num_samples = len(audio_data) if audio_data.ndim == 1 else audio_data.shape[0]
        timestamp = self.start_time + int(self.audio_sample_count * self.Gst.SECOND / self.audio_sample_rate)
        # timestamp = self.start_time
        duration = int(num_samples * self.Gst.SECOND / self.audio_sample_rate)

        buf.pts = timestamp
        buf.duration = duration

        # Push buffer to pipeline
        ret = self.audio_appsrc.emit("push-buffer", buf)  # type: ignore

        if ret != self.Gst.FlowReturn.OK:
            logging.warning(f"Error pushing audio buffer: {ret}")

        self.audio_sample_count += num_samples

    def end_stream(self) -> None:
        """Signal end of stream"""
        if self.video_appsrc:
            self.video_appsrc.emit("end-of-stream")
            logging.info("Sent video end-of-stream signal")

        if self.enable_audio and self.audio_appsrc:
            self.audio_appsrc.emit("end-of-stream")
            logging.info("Sent audio end-of-stream signal")

    def stop(self) -> None:
        """Stop streaming and cleanup"""
        if not self.is_started:
            return

        logging.info("Stopping KVS stream...")

        # Send EOS if not already sent
        self.end_stream()

        # Wait a bit for EOS to propagate
        if self.pipeline:
            self.pipeline.get_bus().timed_pop_filtered(self.Gst.CLOCK_TIME_NONE, self.Gst.MessageType.EOS | self.Gst.MessageType.ERROR)
            self.pipeline.set_state(self.Gst.State.NULL)

        self.is_started = False
        logging.info("KVS stream stopped")
