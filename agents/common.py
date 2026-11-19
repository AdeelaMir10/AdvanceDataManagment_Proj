"""Shared helpers: catalog loading, UNS topic layout, logging."""
import json
import logging
import os
import re
from datetime import datetime, timezone

import yaml

CATALOG_FILE = os.getenv("CATALOG_FILE", "/config/plant.yaml")
MQTT_HOST = os.getenv("MQTT_HOST", "mqtt-broker")
MQTT_PORT = int(os.getenv("MQTT_PORT", "1883"))

# UNS topic layout (fixed depth = easy wildcards):
#   uns-v1/<plant>/<segment>/<line>/<machine>/<class>/<metric>
#   index:   0      1         2       3        4        5       6
# <class> is one of: context, state, counter, telemetry, status, derived, alarm
# <metric> is the OPC-UA browse path with "/" replaced by "." (e.g. Production.PartCounter)
UNS_LEVELS = ("root", "plant", "segment", "line", "machine", "class", "metric")


def setup_logging(name):
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(name)-18s %(levelname)-7s %(message)s",
    )
    # asyncua logs full tracebacks on every lost connection; the gateway reports
    # offline/online itself, so only critical library messages are shown
    logging.getLogger("asyncua").setLevel(logging.CRITICAL)
    return logging.getLogger(name)


def load_catalog(path=CATALOG_FILE):
    with open(path, encoding="utf-8") as f:
        cat = yaml.safe_load(f)
    for rule in cat["rules"]:
        rule["_re"] = re.compile(rule["match"])
    cat["by_name"] = {s["name"]: s for s in cat["servers"]}
    return cat


def classify(cat, path):
    """Return (class, fast) for a browse path like 'Production/PartCounter'."""
    for rule in cat["rules"]:
        if rule["_re"].search(path):
            cls = rule["class"]
            fast = cls in ("context", "state", "counter") or bool(rule.get("fast"))
            return cls, fast
    return "skip", False


def topic_for(cat, server, cls, metric):
    return "/".join([cat["uns_root"], cat["plant"], server["segment"], server["line"],
                     server["name"], cls, metric])


def parse_topic(topic):
    parts = topic.split("/")
    if len(parts) != len(UNS_LEVELS):
        return None
    return dict(zip(UNS_LEVELS, parts))


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def payload(value, ts=None, quality="Good", **extra):
    body = {"value": value, "ts": ts or now_iso(), "quality": quality}
    body.update(extra)
    return json.dumps(body, default=str)
