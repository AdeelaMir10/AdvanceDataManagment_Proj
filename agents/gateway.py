"""OPC-UA -> MQTT gateway  (architecture layer 2: Connectivity)

One process, one independent asyncio task per OPC-UA server, all driven by
config/plant.yaml. For every server it:
  1. browses the address space (so we never hard-code node ids),
  2. keeps only the nodes selected by the catalog rules,
  3. creates two subscriptions: FAST (500 ms, every change) for states,
     counters and context, and SLOW (10 s, latest value) for telemetry,
  4. publishes each change to the Unified Namespace with the OPC source
     timestamp and status code,
  5. reconnects with exponential backoff if the server disappears and
     publishes .../status/connection = online|offline so gaps are visible.
"""
import asyncio
import json
import os
import threading
import time
from datetime import timezone

import paho.mqtt.client as mqtt
from asyncua import Client, ua

from common import (MQTT_HOST, MQTT_PORT, classify, load_catalog, now_iso,
                    payload, setup_logging, topic_for)

log = setup_logging("gateway")
RETAINED = {"context", "state", "counter", "status"}


class Publisher:
    """Thin, thread-safe wrapper around paho. paho buffers QoS>0 messages
    while the broker is unreachable, so short MQTT outages lose nothing."""

    def __init__(self, cat):
        self.cat = cat
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                                  client_id=os.getenv("MQTT_CLIENT_ID", "plant-a-gateway"))
        self.status_topic = f"{cat['uns_root']}/{cat['plant']}/_system/_system/gateway/status/connection"
        # Last Will: if this gateway process dies, the broker announces it for us.
        self.client.will_set(self.status_topic, payload("offline"), qos=1, retain=True)
        self.client.max_queued_messages_set(200_000)
        self.client.reconnect_delay_set(1, 30)
        self.client.on_connect = self._on_connect
        self.lock = threading.Lock()

    def _on_connect(self, client, userdata, flags, reason_code, properties):
        log.info("MQTT connected (%s)", reason_code)
        client.publish(self.status_topic, payload("online"), qos=1, retain=True)

    def start(self):
        while True:
            try:
                self.client.connect(MQTT_HOST, MQTT_PORT, keepalive=30)
                break
            except OSError as exc:
                log.warning("MQTT broker not reachable yet (%s), retrying in 3 s", exc)
                time.sleep(3)
        self.client.loop_start()

    def send(self, server, cls, metric, value, ts=None, quality="Good"):
        topic = topic_for(self.cat, server, cls, metric)
        qos = 0 if cls == "telemetry" else 1
        with self.lock:
            self.client.publish(topic, payload(value, ts, quality), qos=qos, retain=cls in RETAINED)


class Handler:
    """asyncua calls this from its background task on every data change."""

    def __init__(self, pub, server, nodemap):
        self.pub, self.server, self.nodemap = pub, server, nodemap

    def datachange_notification(self, node, val, data):
        info = self.nodemap.get(node.nodeid)
        if info is None:
            return
        dv = data.monitored_item.Value
        ts = dv.SourceTimestamp or dv.ServerTimestamp
        if ts is None:
            ts = now_iso()
        else:
            if ts.tzinfo is None:     # asyncua returns naive UTC datetimes
                ts = ts.replace(tzinfo=timezone.utc)
            ts = ts.isoformat()
        try:
            quality = dv.StatusCode.name
        except Exception:             # pragma: no cover - defensive
            quality = "Good"
        if isinstance(val, (bytes, bytearray)):
            val = val.hex()
        elif not isinstance(val, (int, float, str, bool, type(None))):
            val = str(val)
        self.pub.send(self.server, info["class"], info["metric"], val, ts, quality)

    def status_change_notification(self, status):
        log.warning("%s subscription status change: %s", self.server["name"], status)


async def browse(node, prefix=""):
    """Recursively collect (path, node, node_class) under node."""
    found = []
    for child in await node.get_children():
        name = (await child.read_browse_name()).Name
        path = f"{prefix}{name}"
        node_class = await child.read_node_class()
        if node_class == ua.NodeClass.Variable:
            found.append((path, child))
        elif node_class == ua.NodeClass.Object:
            found.extend(await browse(child, path + "/"))
    return found


async def check_masterdata(client_nodes, server):
    """Cross-check the machine's own MasterData against the catalog."""
    expected = {"segment": server["segment"], "production_line": server["line"]}
    for path, node in client_nodes:
        key = path.split("/")[-1]
        if path.startswith("MasterData/") and key in expected:
            actual = await node.read_value()
            if actual != expected[key]:
                log.warning("DATA QUALITY: %s MasterData %s=%r but catalog says %r",
                            server["name"], key, actual, expected[key])


async def run_server(cat, pub, server):
    host = os.getenv("OPCUA_HOST", cat["opcua"]["host"])
    url = f"opc.tcp://{host}:{server['port']}/factory/{server['name']}/"
    backoff, max_backoff = 1, cat["opcua"]["reconnect_max_s"]
    was_online = None
    while True:
        try:
            client = Client(url=url, timeout=10)
            client.session_timeout = 600_000          # server maximum
            async with client:
                idx = await client.get_namespace_index(f"urn:factory-simulation:{server['name']}")
                root = await client.nodes.objects.get_child(f"{idx}:{server['name']}")
                nodes = await browse(root)
                await check_masterdata(nodes, server)

                nodemap, fast, slow = {}, [], []
                for path, node in nodes:
                    cls, is_fast = classify(cat, path)
                    if cls == "skip":
                        continue
                    nodemap[node.nodeid] = {"class": cls, "metric": path.replace("/", ".")}
                    (fast if is_fast else slow).append(node)

                # announce "online" BEFORE the first values arrive: the hydrator uses it
                # to re-baseline all counters of this machine (restart = new seed values)
                pub.send(server, "status", "connection", "online")
                handler = Handler(pub, server, nodemap)
                if fast:
                    sub_fast = await client.create_subscription(cat["opcua"]["fast_publish_ms"], handler)
                    # queuesize > 1: state changes faster than 500 ms are not lost
                    await sub_fast.subscribe_data_change(fast, queuesize=20)
                if slow:
                    sub_slow = await client.create_subscription(cat["opcua"]["slow_publish_ms"], handler)
                    await sub_slow.subscribe_data_change(slow, queuesize=1)

                log.info("%-24s online: %3d of %3d nodes (%d fast, %d slow)",
                         server["name"], len(nodemap), len(nodes), len(fast), len(slow))
                was_online, backoff = True, 1
                while True:                         # watchdog
                    await asyncio.sleep(5)
                    await client.check_connection()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if was_online is not False:
                log.warning("%-24s offline (%s: %s)", server["name"], type(exc).__name__, exc)
                pub.send(server, "status", "connection", "offline")
                was_online = False
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, max_backoff)


async def main():
    cat = load_catalog()
    pub = Publisher(cat)
    pub.start()
    only = {s.strip() for s in os.getenv("ONLY_SERVERS", "").split(",") if s.strip()}
    servers = [s for s in cat["servers"] if not only or s["name"] in only]
    log.info("starting %d server connections", len(servers))
    await asyncio.gather(*(run_server(cat, pub, s) for s in servers))


if __name__ == "__main__":
    asyncio.run(main())
