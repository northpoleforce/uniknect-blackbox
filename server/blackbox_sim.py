# blackbox_sim.py - 命令行高保真黑匣子仿真器（支持真实 MQTT 通道 + 本地分段环形 CSV）

import argparse
import json
import math
import os
import random
import shutil
import sys
import tempfile
import time

from mqtt_lite import MQTTLiteClient

_MP_BB_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "micropython", "blackbox"))
if _MP_BB_DIR not in sys.path:
    sys.path.insert(0, _MP_BB_DIR)

from blackbox_store import BlackboxStore, LocalFSBackend  # noqa: E402


def run_simulation(broker="broker.emqx.io", port=1883, dev="bb_sim", live_pre=6, offline_cnt=8, live_post=3, pace_s=0.6):
    tmp = tempfile.mkdtemp(prefix="bb_sim_")
    store = BlackboxStore(backend=LocalFSBackend(tmp, simulate_sd=True), sd_segment_bytes=8192, sd_max_segments=4)
    acked = {"seq": 0}

    client = MQTTLiteClient(client_id=f"{dev}_{int(time.time())%10000}", host=broker, port=port, keepalive=30)

    def on_msg(topic, body):
        try:
            d = json.loads(body.decode("utf-8"))
            if d.get("ack_seq") and d.get("ok", True):
                s = int(d["ack_seq"])
                if s > acked["seq"]:
                    acked["seq"] = s
                    store.mark_acked(s)
        except Exception:
            pass

    client.on_message = on_msg
    client.start_background([f"uniknect/blackbox/{dev}/ack"])
    time.sleep(1.0)

    base_ts = int(time.time()) - (live_pre + offline_cnt + live_post) * 5
    cur_ts = base_ts

    def gen(idx, is_off):
        temp = round(25.0 + (4.0 if is_off else 0.3 * math.sin(idx)) + random.uniform(-0.1, 0.1), 2)
        return {
            "dev": dev,
            "captured_at": cur_ts,
            "captured_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(cur_ts)),
            "clock_synced": True,
            "state": "OFFLINE" if is_off else "ONLINE",
            "temp": temp,
            "humi": round(55.0 - (temp - 25.0) * 1.2, 2),
            "lux_v": 2.3 if is_off else 0.45,
            "acc_g": 9.81,
            "g_delta": 0.05,
            "rsrp": None if is_off else -88,
            "sinr": None if is_off else 15.0,
            "csq": 99 if is_off else 17,
            "lat": round(31.168 + idx * 0.0002, 6),
            "lon": round(121.399 + idx * 0.0003, 6),
            "fix": "3D",
        }

    try:
        idx = 0
        print(f"[SIM] Phase 1: ONLINE ({live_pre} records)")
        for _ in range(live_pre):
            idx += 1
            rec = store.append_sample(gen(idx, False))
            payload = dict(rec, mode="live", media="SD", unacked=store.unacked_count(), overrun=store.overrun_count)
            client.publish(f"uniknect/blackbox/{dev}/telemetry", json.dumps(payload), qos=0)
            print(f"  [ONLINE] seq=#{rec['seq']} temp={rec['temp']} hash={rec['hash'][:8]}")
            cur_ts += 5
            time.sleep(pace_s)

        print(f"[SIM] Phase 2: OFFLINE antenna unplugged ({offline_cnt} records written ONLY to local TF CSV)")
        for _ in range(offline_cnt):
            idx += 1
            rec = store.append_sample(gen(idx, True))
            print(f"  [OFFLINE] writing seq=#{rec['seq']} temp={rec['temp']} -> SD (unacked={store.unacked_count()})")
            cur_ts += 5
            time.sleep(pace_s)

        print(f"[SIM] Phase 3: DRAIN antenna restored (draining {store.unacked_count()} records)")
        while store.has_unacked():
            batch = store.read_unacked_batch(limit=3)
            if not batch:
                break
            for rec in batch:
                payload = dict(rec, mode="backfill", media="SD", unacked=store.unacked_count(), overrun=store.overrun_count)
                client.publish(f"uniknect/blackbox/{dev}/telemetry", json.dumps(payload), qos=0)
                print(f"  [DRAIN] backfilled seq=#{rec['seq']} captured={rec['captured_iso']}")
                store.mark_acked(rec["seq"])
                time.sleep(0.35)

        print(f"[SIM] Phase 4: ONLINE resumed ({live_post} records)")
        for _ in range(live_post):
            idx += 1
            rec = store.append_sample(gen(idx, False))
            payload = dict(rec, mode="live", media="SD", unacked=store.unacked_count(), overrun=store.overrun_count)
            client.publish(f"uniknect/blackbox/{dev}/telemetry", json.dumps(payload), qos=0)
            print(f"  [ONLINE] seq=#{rec['seq']} temp={rec['temp']} hash={rec['hash'][:8]}")
            cur_ts += 5
            time.sleep(pace_s)
        print("[SIM] Completed!")
    finally:
        client.stop()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="MQTT 断网补传黑匣子命令行仿真器")
    parser.add_argument("--broker", default="broker.emqx.io")
    parser.add_argument("--port", type=int, default=1883)
    parser.add_argument("--dev", default="bb_sim")
    args = parser.parse_args()
    run_simulation(broker=args.broker, port=args.port, dev=args.dev)
