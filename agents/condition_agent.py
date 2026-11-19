"""Condition agent  (architecture layer 8: Process Logic)

Problem: a machine's own state does not say WHY it is not producing.
"IDLE" can mean waiting for material, output full, or just between batches.

This agent listens to the UNS, combines StateName + FaultActive + Starved +
Blocked + connection status per machine and publishes ONE derived signal back
into the UNS:

    uns-v1/Plant_A/<segment>/<line>/<machine>/derived/Condition

Priority (first match wins):
    NO_DATA   gateway lost the OPC-UA server   -> excluded from OEE time base
    FAULT     FaultActive or state FAULT/E_STOP
    PRODUCING a value-adding state (RUNNING, INJECTING, INSPECTING, ...)
    STARVED   not producing and MaterialFlow/Starved = true
    BLOCKED   not producing and MaterialFlow/Blocked = true
    SETUP     necessary non-value-adding (HEATING, READY, TOOL_CHANGE)
    IDLE      anything else

It re-publishes every 60 s (heartbeat) so a silent pipeline shows up as a gap
instead of one endless interval, and it raises two simple alarms:
    alarm/LongFault    machine in FAULT for > 3 min
    alarm/DataOffline  OPC-UA server unreachable for > 2 min
"""
import json
import os
import threading
import time

import paho.mqtt.client as mqtt

from common import (MQTT_HOST, MQTT_PORT, load_catalog, now_iso, parse_topic,
                    payload, setup_logging)

log = setup_logging("condition-agent")

CODES = {"NO_DATA": 0, "PRODUCING": 1, "SETUP": 2, "IDLE": 3,
         "STARVED": 4, "BLOCKED": 5, "FAULT": 6}

PRODUCING = {
    "RUNNING",                                                   # assembly lines
    "HOMING", "PROGRAM_RUNNING",                                 # robots (+cnc)
    "DOOR_CLOSING", "DOOR_OPENING",                              # cnc cycle
    "MOLD_CLOSING", "INJECTING", "PACKING", "COOLING",
    "MOLD_OPENING", "EJECTING",                                  # injection molding
    "PART_LOADING", "INSPECTING", "PART_UNLOADING",              # quality station
}
SETUP = {"HEATING", "READY", "TOOL_CHANGE"}
FAULT_STATES = {"FAULT", "E_STOP"}

HEARTBEAT_S = int(os.getenv("HEARTBEAT_S", "60"))
LONG_FAULT_S = int(os.getenv("LONG_FAULT_S", "180"))
OFFLINE_ALARM_S = int(os.getenv("OFFLINE_ALARM_S", "120"))


def derive(m):
    if m.get("connection") == "offline":
        return "NO_DATA"
    state = m.get("Status.StateName")
    if m.get("Status.FaultActive") is True or state in FAULT_STATES:
        return "FAULT"
    if state in PRODUCING:
        return "PRODUCING"
    if m.get("MaterialFlow.Starved") is True:
        return "STARVED"
    if m.get("MaterialFlow.Blocked") is True:
        return "BLOCKED"
    if state in SETUP:
        return "SETUP"
    if state is None:
        return "NO_DATA"
    return "IDLE"


class ConditionAgent:
    WATCH = {"Status.StateName", "Status.FaultActive", "MaterialFlow.Starved",
             "MaterialFlow.Blocked", "connection"}

    def __init__(self):
        self.cat = load_catalog()
        self.machines = {s["name"]: s for s in self.cat["servers"]
                         if s["type"] in self.cat["production_types"]}
        self.state = {name: {} for name in self.machines}
        self.condition = {}           # machine -> (condition, since_epoch)
        self.alarms = {}              # (machine, alarm) -> bool
        self.lock = threading.Lock()
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                                  client_id="plant-a-condition-agent")
        self.client.on_connect = self.on_connect
        self.client.on_message = self.on_message

    def topic(self, machine, cls, metric):
        s = self.machines[machine]
        return "/".join([self.cat["uns_root"], self.cat["plant"], s["segment"], s["line"],
                         machine, cls, metric])

    def on_connect(self, client, userdata, flags, reason_code, properties):
        root, plant = self.cat["uns_root"], self.cat["plant"]
        client.subscribe([(f"{root}/{plant}/+/+/+/state/+", 1),
                          (f"{root}/{plant}/+/+/+/status/connection", 1)])
        log.info("subscribed (%s)", reason_code)

    def on_message(self, client, userdata, msg):
        t = parse_topic(msg.topic)
        if not t or t["machine"] not in self.machines or t["metric"] not in self.WATCH:
            return
        try:
            body = json.loads(msg.payload)
        except ValueError:
            return
        with self.lock:
            m = self.state[t["machine"]]
            m[t["metric"]] = body.get("value")
            self.evaluate(t["machine"], body.get("ts") or now_iso())

    def evaluate(self, machine, ts, heartbeat=False):
        cond = derive(self.state[machine])
        prev = self.condition.get(machine)
        if prev is None or prev[0] != cond:
            self.condition[machine] = (cond, time.time())
            self.publish_condition(machine, cond, ts)
        elif heartbeat:
            self.publish_condition(machine, cond, ts)
        self.check_alarms(machine, ts)

    def publish_condition(self, machine, cond, ts):
        self.client.publish(self.topic(machine, "derived", "Condition"),
                            payload(cond, ts, code=CODES[cond]), qos=1, retain=True)

    def check_alarms(self, machine, ts):
        cond, since = self.condition[machine]
        age = time.time() - since
        for alarm, active in (("LongFault", cond == "FAULT" and age > LONG_FAULT_S),
                              ("DataOffline", cond == "NO_DATA" and age > OFFLINE_ALARM_S)):
            key = (machine, alarm)
            if self.alarms.get(key, False) != active:
                self.alarms[key] = active
                log.warning("ALARM %s %s -> %s", machine, alarm, active)
                self.client.publish(self.topic(machine, "alarm", alarm),
                                    payload(active, ts), qos=1, retain=True)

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
            time.sleep(HEARTBEAT_S)
            with self.lock:
                for machine in self.machines:
                    if self.state[machine]:
                        self.evaluate(machine, now_iso(), heartbeat=True)


if __name__ == "__main__":
    ConditionAgent().run()
