"""MQTT"""

import json
import logging
import ssl
from threading import Lock
from time import sleep

import paho.mqtt.client as mqtt
from business.availability import PAYLOAD_OFFLINE, PAYLOAD_ONLINE, ApiAvailability, availability_topic
from business.mqtt import SUBSCRIBE_TOPICS, consume_mqtt_message
from exceptions import SomfyProtectInitError
from somfy_protect.api import SomfyProtectApi

LOGGER = logging.getLogger(__name__)


class MQTTClient:
    """MQTT Client Class"""

    def __init__(self, config, api, publish_delay=1):
        self.publish_delay = publish_delay
        self.config = config
        self._stream_states = {}
        self._stream_lock = Lock()

        self.client = mqtt.Client(client_id=config.get("client-id", "somfy-protect"))
        self.client.on_connect = self.on_connect
        self.client.on_message = self.on_message
        self.client.on_publish = self.on_publish
        self.client.on_disconnect = self.on_disconnect
        self.client.username_pw_set(config.get("username"), config.get("password"))
        # Entities become unavailable in Home Assistant if this process dies or loses the broker.
        self.availability_topic = availability_topic(config)
        self.availability = ApiAvailability(self._publish_availability)
        self.client.will_set(self.availability_topic, PAYLOAD_OFFLINE, qos=1, retain=True)
        if config.get("ssl", False) is True:
            self.client.tls_set(cert_reqs=ssl.CERT_NONE)
            self.client.tls_insecure_set(True)
        host = config.get("host", "127.0.0.1")
        port = config.get("port", 1883)
        ssl_enabled = config.get("ssl", False) is True
        try:
            self.client.connect(host, port, 60)
        except (ConnectionRefusedError, OSError) as e:
            LOGGER.error("Unable to connect to MQTT broker {}:{} (ssl={}): {}".format(host, port, ssl_enabled, e))
            raise SomfyProtectInitError("Unable to initialize MQTT client") from e
        self.client.loop_start()

        self.running = True
        self.api = api

        LOGGER.debug("MQTT client initialized")

    def on_connect(self, _mqttc, _obj, _flags, rc):
        """MQTT on_connect"""
        if rc == 0:
            LOGGER.info("Connected: {}".format(rc))
            for topic in sorted(SUBSCRIBE_TOPICS):
                LOGGER.info("Subscribing to: {}".format(topic))
                self.client.subscribe(topic)
            self.availability.reset_connection()
            with self._stream_lock:
                for topic, payload in self._stream_states.items():
                    self.client.publish(topic, payload, qos=1, retain=True)
        else:
            LOGGER.info("Not Connected: {}".format(rc))

    def publish_stream_state(self, site_id: str, device_id: str, active: bool | None = None) -> None:
        """Publish retained switch changes, defaulting to OFF on first discovery."""
        topic = f"{self.config.get('topic_prefix', 'somfyProtect2mqtt')}/{site_id}/{device_id}/stream/state"
        with self._stream_lock:
            payload = "ON" if active else "OFF"
            if topic in self._stream_states and (active is None or self._stream_states[topic] == payload):
                return
            self._stream_states[topic] = payload
            self.client.publish(topic, payload, qos=1, retain=True)

    def on_message(self, _mqttc, _obj, msg):
        """MQTT on_message"""
        LOGGER.debug("Message received on {}: {}".format(msg.topic, msg.payload))
        consume_mqtt_message(
            msg=msg,
            mqtt_config=self.config,
            api=self.api,
            mqtt_client=self,
        )

    def on_publish(self, _mqttc, _obj, result):
        """MQTT on_publish"""
        LOGGER.debug("Message published: {}".format(result))

    def on_disconnect(self, client, _userdata, *args):
        """MQTT on_disconnect"""
        if len(args) == 1:
            rc = args[0]
        elif len(args) >= 2:
            rc = args[1]
        else:
            rc = 0

        if hasattr(rc, "value"):
            rc = rc.value

        if rc != 0:
            LOGGER.warning("Unexpected MQTT disconnection (rc={}). Will auto-reconnect".format(rc))
            backoff = 5
            while self.running:
                try:
                    LOGGER.info("Reconnecting to MQTT")
                    client.reconnect()
                    LOGGER.info("Reconnecting to MQTT: Success")
                    break
                except ConnectionRefusedError, OSError:
                    LOGGER.warning("Reconnecting to MQTT fails")
                    sleep(backoff)
                    backoff = min(backoff * 2, 60)

    def _publish_availability(self, payload: str) -> None:
        """Publish the API availability (retained)."""
        # Do not queue an online announcement while the broker is disconnected.
        qos = 0 if payload == PAYLOAD_ONLINE else 1
        self.client.publish(self.availability_topic, payload, qos=qos, retain=True)

    def run(self):
        """MQTT run"""
        LOGGER.info("RUN")

    def shutdown(self):
        """MQTT shutdown"""
        self.running = False
        try:
            # A clean disconnection does not send the last will: say offline explicitly.
            self.client.publish(self.availability_topic, PAYLOAD_OFFLINE, qos=1, retain=True).wait_for_publish(
                timeout=2
            )
        except (OSError, RuntimeError, ValueError) as e:
            LOGGER.warning("Unable to publish offline availability: {}".format(e))
        self.client.loop_stop()
        self.client.disconnect()


def init_mqtt(config: dict, api: SomfyProtectApi) -> MQTTClient:
    """Init MQTT

    Args:
        config (dict): Global Configuration

    Raises:
        SomfyProtectInitError: Unable to init
    """
    logging.info("Init MQTT")
    mqtt_config = config.get("mqtt")
    if mqtt_config is None:
        raise SomfyProtectInitError("MQTT config is missing")
    mqtt_client = MQTTClient(config=mqtt_config, api=api)
    return mqtt_client
