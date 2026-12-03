"""Hydration agent  (architecture layers 4 -> 5: Cache -> Event Store)

Reads every UNS message, adds context from the Redis cache (current order and
article of that machine), turns raw counters into deltas, and writes three
data products into Redpanda:

  dp_state      discrete events: states, faults, starved/blocked, conditions,
                alarms, connection status, order changes   (one row per change)
  dp_counter    cumulative counters + delta since last value + reset flag
  dp_telemetry  analog values (temperatures, pressures, power, buffers, ...)

Why deltas here and not in SQL?  Counters reset when a machine or the
simulation restarts. A naive "max - min" per day then reports garbage
(negative or huge production). We keep the previous value in Redis (GETSET),
and treat a negative step or an implausibly large jump (more than 20 for unit
counters such as parts or trips, more than 300 otherwise) as a RESET: delta = 0,
reset = true. Raw values are kept too, so the rule can be audited later.
Because deltas are stored, TimescaleDB continuous aggregates can simply SUM().
"""
import json
import os
import re
import time

import paho.mqtt.client as mqtt
import redis

from common import MQTT_HOST, MQTT_PORT, load_catalog, parse_topic, setup_logging

log = setup_logging("hydrator")

REDIS_URL = os.getenv("REDIS_URL", "redis://redis:6379/0")
KAFKA = os.getenv("KAFKA_BOOTSTRAP", "redpanda-0:9092")
DRY_RUN_FILE = os.getenv("DRY_RUN_FILE")          # testing: write JSONL instead of Kafka
MAX_STEP = float(os.getenv("COUNTER_MAX_STEP", "300"))
# Counters that count single parts, cycles or trips grow by 1 per event. Even with
# 500 ms sampling a real step is a few units, so anything bigger is a reset or a
# replay after a crash. (Learned the hard way: a disk-full crash on 21 Nov let a
# +360 jump of AssemblyLine_2's PartCounter through the generic 1000 limit.)
MAX_STEP_UNIT = float(os.getenv("COUNTER_MAX_STEP_UNIT", "20"))
UNIT_COUNTER = re.compile(r"(PartCounter|RejectCounter|CycleCount|PartsCompleted|TotalInspected|"
                          r"TotalFailed|CyclesCompleted|Scrapped|ScrapTotal|TripsCompleted|TotalTrips|"
                          r"FaultCount|PicksCompleted|PickErrors|CompletedTotal)$")

STATE_CLASSES = {"context", "state", "status", "derived", "alarm"}


def to_num(v):
    if isinstance(v, bool):
        return 1.0 if v else 0.0
    if isinstance(v, (int, float)):
        return float(v)
    return None


def to_text(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if v is None:
        return None
    return str(v)


class Sink:
    def __init__(self):
        if DRY_RUN_FILE:
            self.f = open(DRY_RUN_FILE, "a", encoding="utf-8")
            self.producer = None
            log.info("DRY RUN: writing data products to %s", DRY_RUN_FILE)
            return
        from kafka import KafkaProducer
        while True:
            try:
                self.producer = KafkaProducer(
                    bootstrap_servers=KAFKA, acks=1, linger_ms=100, retries=10,
                    key_serializer=lambda k: k.encode(),
                    value_serializer=lambda v: json.dumps(v).encode())
                break
            except Exception as exc:          # broker not up yet (error names differ per kafka-python version)
                log.warning("Redpanda not reachable yet (%s), retrying in 3 s", type(exc).__name__)
                time.sleep(3)
        log.info("connected to Redpanda at %s", KAFKA)

    def send(self, topic, key, record):
        if self.producer is None:
            self.f.write(json.dumps({"topic": topic, **record}) + "\n")
            self.f.flush()
        else:
            # key = machine -> all events of one machine stay ordered in one partition
            self.producer.send(topic, key=key, value=record)


class Hydrator:
    def __init__(self):
        self.cat = load_catalog()
        self.r = redis.Redis.from_url(REDIS_URL, decode_responses=True)
        self.sink = Sink()
        self.stats = {"dp_state": 0, "dp_counter": 0, "dp_telemetry": 0, "resets": 0}
        self.rebase = {}      # machine -> counters already re-baselined after a reconnect
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                                  client_id="plant-a-hydrator", clean_session=False)
        self.client.on_connect = self.on_connect
        self.client.on_message = self.on_message

    def on_connect(self, client, userdata, flags, reason_code, properties):
        # persistent session + QoS 1: the broker queues messages while we are down
        client.subscribe(f"{self.cat['uns_root']}/{self.cat['plant']}/#", qos=1)
        log.info("subscribed (%s)", reason_code)

    def context(self, machine):
        try:
            order, article = self.r.hmget(f"machine:{machine}",
                                          "OrderData.order_number", "OrderData.order_article")
            return order, article
        except redis.RedisError:
            return None, None

    def counter_delta(self, machine, metric, value):
        key = f"counter:{machine}:{metric}"
        prev = self.r.getset(key, repr(value))
        if prev is None:
            return 0.0, False                      # first value seen = baseline
        done = self.rebase.get(machine)
        if done is not None and metric not in done:
            # first value after the OPC-UA server came back: we cannot know what happened
            # during the gap (restart with new seed values or real production), so this
            # sample is a new baseline. A changed value is flagged as a reset.
            done.add(metric)
            if float(prev) != value:
                self.stats["resets"] += 1
                log.warning("COUNTER RE-BASELINED after reconnect %s %s: %s -> %s",
                            machine, metric, prev, value)
                return 0.0, True
            return 0.0, False
        step = value - float(prev)
        limit = MAX_STEP_UNIT if UNIT_COUNTER.search(metric) else MAX_STEP
        if step < 0 or step > limit:
            self.stats["resets"] += 1
            log.warning("COUNTER RESET %s %s: %s -> %s", machine, metric, prev, value)
            return 0.0, True
        return step, False

    def on_message(self, client, userdata, msg):
        t = parse_topic(msg.topic)
        if t is None:
            return
        try:
            body = json.loads(msg.payload)
        except ValueError:
            return
        value, ts, quality = body.get("value"), body.get("ts"), body.get("quality", "Good")
        machine, cls = t["machine"], t["class"]
        base = {"ts": ts, "machine": machine, "segment": t["segment"], "line": t["line"],
                "metric": t["metric"], "quality": quality}
        if cls == "status" and t["metric"] == "connection" and value == "online":
            self.rebase[machine] = set()
        try:
            if cls in STATE_CLASSES:
                order, article = self.context(machine)
                num = body.get("code") if cls == "derived" else to_num(value)
                rec = {**base, "class": cls, "value_text": to_text(value), "value_num": num,
                       "order_no": order, "article": article}
                self.sink.send("dp_state", machine, rec)
                self.stats["dp_state"] += 1
            elif cls == "counter":
                num = to_num(value)
                if num is None or quality != "Good":
                    return
                delta, reset = self.counter_delta(machine, t["metric"], num)
                order, article = self.context(machine)
                rec = {**base, "value": num, "delta": delta, "reset": reset,
                       "order_no": order, "article": article}
                self.sink.send("dp_counter", machine, rec)
                self.stats["dp_counter"] += 1
            elif cls == "telemetry":
                num = to_num(value)
                if num is None:
                    return
                self.sink.send("dp_telemetry", machine, {**base, "value": num})
                self.stats["dp_telemetry"] += 1
        except redis.RedisError as exc:
            log.warning("Redis error, message skipped: %s", exc)

    def run(self):
        while True:
            try:
                self.client.connect(MQTT_HOST, MQTT_PORT, keepalive=30)
                break
            except OSError as exc:
                log.warning("MQTT not reachable (%s), retrying", exc)
                time.sleep(3)
        self.client.loop_start()
        while True:
            time.sleep(60)
            log.info("forwarded so far: %s", self.stats)


if __name__ == "__main__":
    Hydrator().run()