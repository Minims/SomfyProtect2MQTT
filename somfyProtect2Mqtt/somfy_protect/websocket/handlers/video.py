"""Video websocket handlers."""

# pylint: disable=protected-access,duplicate-code

import logging
import os

from business.mqtt import mqtt_publish

LOGGER = logging.getLogger(__name__)


def video_stream_ready(websocket_client, message: dict) -> None:
    """Handle video stream ready events."""
    LOGGER.info("Stream URL Found")
    site_id = message.get("site_id")
    device_id = message.get("device_id")
    stream_url = str(message.get("stream_url") or "")
    topic = f"{websocket_client.mqtt_config.get('topic_prefix', 'somfyProtect2mqtt')}/{site_id}/{device_id}/stream"
    mqtt_publish(
        mqtt_client=websocket_client.mqtt_client,
        topic=topic,
        payload=stream_url,
        retain=False,
        is_json=False,
    )

    if websocket_client.streaming_config == "go2rtc":
        directory = "/config/somfyprotect2mqtt"
        try:
            os.makedirs(directory, exist_ok=True)
            with open(f"{directory}/stream_url_{device_id}", "w", encoding="utf-8") as file:
                file.write(stream_url)
        except OSError as e:
            LOGGER.warning(f"Unable to create directory {directory}: {e}")

    if websocket_client.streaming_config == "mqtt":
        websocket_client._run_io_task(stream_video_to_mqtt, websocket_client, site_id, device_id, stream_url)

    if site_id and device_id and stream_url:
        websocket_client.mqtt_client.publish_stream_state(site_id, device_id, True)


def stream_video_to_mqtt(websocket_client, site_id: str, device_id: str, stream_url: str) -> None:
    """Stream camera frames and publish snapshots to MQTT."""
    try:
        # OpenCV is only needed for RTMPS snapshots, not WebRTC or the alarm bridge.
        from business.streaming.camera import VideoCamera  # pylint: disable=import-outside-toplevel
    except ModuleNotFoundError as e:
        if e.name != "cv2":
            raise
        LOGGER.error("RTMPS snapshots require OpenCV; install somfyProtect2Mqtt/requirements/docker.txt")
        return
    camera = VideoCamera(url=stream_url)
    frame = None
    try:
        while camera.is_opened():
            frame = camera.get_frame()
            if frame is None:
                break
            websocket_client._publish_snapshot_bytes(site_id, device_id, bytearray(frame))
    finally:
        camera.release()
