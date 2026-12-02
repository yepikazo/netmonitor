"""Master for distributed network monitoring (Tema 13)."""

import ipaddress
import json
import os
from datetime import datetime
from pathlib import Path
import re
import socket
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from process_metrics import measure_process_tree

DISCOVERY_PORT = 9999
TCP_PORT = 9998
MAX_TARGETS = 4096
WORKER_SERVICE = "tema13-network-monitor-worker-v1"
RESULTS_FILE = None
REPEAT_FLAG_RUNS = 10
CURRENT_NODE_METRICS = []
CURRENT_RECOVERY_TIMES = []


def initialize_results_file():
    global RESULTS_FILE
    results_dir = Path(__file__).resolve().parent / "hasil"
    results_dir.mkdir(parents=True, exist_ok=True)
    index = 0
    while True:
        prefix = f"{index}_" if index else ""
        candidate = results_dir / f"{prefix}hasil_monitoring.txt"
        try:
            with candidate.open("x", encoding="utf-8") as stream:
                stream.write("Distributed Network Monitoring — Tema 13\n")
                stream.write(f"Waktu mulai: {datetime.now().astimezone().isoformat(timespec='seconds')}\n")
                stream.write("Target monitoring: IP worker Tema 13 yang terdeteksi\n")
                stream.write("=" * 78 + "\n")
            RESULTS_FILE = candidate
            return candidate
        except FileExistsError:
            index += 1


def append_result_text(text):
    if RESULTS_FILE is not None:
        with RESULTS_FILE.open("a", encoding="utf-8") as stream:
            stream.write(text.rstrip() + "\n")


def reset_measurements():
    CURRENT_NODE_METRICS.clear()
    CURRENT_RECOVERY_TIMES.clear()


def current_resource_summary():
    by_node = {}
    for item in CURRENT_NODE_METRICS:
        by_node.setdefault(item["node"], []).append(item)
    if not by_node:
        return {}
    per_node = []
    for samples in by_node.values():
        per_node.append({
            "cpu_avg_pct": sum(sample["cpu_avg_pct"] for sample in samples) / len(samples),
            "cpu_peak_pct": max(sample["cpu_peak_pct"] for sample in samples),
            "memory_avg_pct": sum(sample["memory_avg_pct"] for sample in samples) / len(samples),
            "memory_peak_pct": max(sample["memory_peak_pct"] for sample in samples),
        })
    return {key: sum(item[key] for item in per_node) / len(per_node)
            for key in per_node[0]}


def average_value(samples, key):
    values = [sample[key] for sample in samples if sample.get(key) is not None]
    return sum(values) / len(values) if values else None


def print_final_averages(scenario_runs):
    print("\n" + "=" * 28 + " RATA-RATA AKHIR " + "=" * 28)
    lines = ["\n## Rata-rata akhir", "Nilai adalah rata-rata dari run yang berhasil untuk tiap skenario."]
    for label, samples in scenario_runs.items():
        fields = (
            ("duration_s", "waktu", "s"),
            ("throughput", "throughput", "job/s" if any(s.get("throughput_unit") == "probe-task/detik" for s in samples) else "IP/s"),
            ("speedup", "speedup", "x"),
            ("efficiency_pct", "efficiency", "%"),
            ("latency_ms", "RTT rata-rata", "ms"),
            ("packet_loss_pct", "packet loss", "%"),
            ("cpu_avg_pct", "CPU rata-rata", "%"),
            ("cpu_peak_pct", "CPU puncak", "%"),
            ("memory_avg_pct", "RAM rata-rata", "%"),
            ("memory_peak_pct", "RAM puncak", "%"),
            ("recovery_time_s", "recovery", "s"),
        )
        pieces = []
        for key, name, unit in fields:
            value = average_value(samples, key)
            if value is not None:
                pieces.append(f"{name} {value:.2f} {unit}")
        message = f"{label} (n={len(samples)}): " + (" | ".join(pieces) if pieces else "tidak ada metrik")
        print(message)
        lines.append(message)
    append_result_text("\n".join(lines))


def save_result_section(label, rows, duration, summary=()):
    lines = [f"\n## {label}", f"Execution time: {duration:.3f} s", "IP | STATUS | RTT avg/min/max (ms) | packet loss | received/sent"]
    for row in rows:
        if row.get("error"):
            lines.append(f"{row.get('ip', '-')} | ERROR | - | - | {row.get('error')}")
        else:
            latency = "-" if row.get("avg_ms") is None else (
                f"{row['avg_ms']:.3f}/{row['min_ms']:.3f}/{row['max_ms']:.3f}")
            lines.append(f"{row['ip']} | {row['status']} | {latency} | "
                         f"{row['packet_loss_pct']:.2f}% | {row['received']}/{row['sent']}")
    lines.extend(summary)
    append_result_text("\n".join(lines))


def save_run_setup(targets, count, timeout, all_workers, selected_workers):
    lines = ["\n## Konfigurasi run", f"Probe per IP: {count}", f"Timeout probe: {timeout}s",
             "Target IP: " + (", ".join(targets) if targets else "tidak ada")]
    lines.append("Worker ditemukan: " + (", ".join(
        f"{node['host']} ({node['ip']})" for node in all_workers if not node.get("local")) or "tidak ada"))
    lines.append("Node pemroses terpilih: " + (", ".join(
        f"{node['host']} ({node['ip']})" for node in selected_workers) or "tidak ada"))
    append_result_text("\n".join(lines))

def select_wifi_network(networks):
    """Choose one Wi-Fi subnet for discovery instead of sweeping every interface."""
    if len(networks) <= 1:
        return networks

    default_interface = None
    try:
        routes = subprocess.run(["ip", "-4", "route", "show", "default"],
                                capture_output=True, text=True, timeout=2, check=False).stdout
        for line in routes.splitlines():
            match = re.search(r"\bdev\s+(\S+)", line)
            if match:
                default_interface = match.group(1)
                break
    except (OSError, subprocess.TimeoutExpired):
        pass

    def is_wireless(interface):
        name = interface.lower()
        return (name.startswith(("wl", "wlan", "wifi", "ath", "ap", "swlan"))
                or os.path.isdir(f"/sys/class/net/{interface}/wireless"))

    wireless = [item for item in networks if is_wireless(item[2])]
    if wireless:
        return [next((item for item in wireless if item[2] == default_interface), wireless[0])]

    # On systems where interface names do not reveal Wi-Fi, prefer the subnet
    # associated with the default route (normally the connected Wi-Fi).
    routed = [item for item in networks if item[2] == default_interface]
    return routed[:1] or networks[:1]


def local_subnets():
    """Return IPv4 networks from every up interface, with portable fallbacks."""
    networks = {}
    # Linux/Android (including Termux): enumerate every interface instead of
    # asking the routing table which single interface would reach one address.
    try:
        output = subprocess.run(["ip", "-o", "-4", "addr", "show", "up"],
                               capture_output=True, text=True, timeout=3, check=False).stdout
        for line in output.splitlines():
            match = re.search(r"\binet\s+(\d+\.\d+\.\d+\.\d+/\d+)", line)
            if not match:
                continue
            interface = line.split(":", 2)[1].strip() if ":" in line else ""
            try:
                iface = ipaddress.IPv4Interface(match.group(1))
                if not iface.ip.is_loopback and not iface.ip.is_link_local:
                    networks[str(iface.network)] = (str(iface.network), str(iface.ip), interface)
            except ipaddress.AddressValueError:
                continue
    except (OSError, subprocess.TimeoutExpired):
        pass

    if not networks:
        addresses = []
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                probe.connect(("192.0.2.1", 80))
                addresses.append(probe.getsockname()[0])
        except OSError:
            pass
        try:
            for address in socket.gethostbyname_ex(socket.gethostname())[2]:
                if address not in addresses:
                    addresses.append(address)
        except OSError:
            pass
        for address in addresses:
            try:
                ip = ipaddress.IPv4Address(address)
                if not ip.is_loopback and not ip.is_link_local:
                    net = ipaddress.IPv4Network(f"{ip}/24", strict=False)
                    networks.setdefault(str(net), (str(net), address, "detected"))
            except ipaddress.AddressValueError:
                continue
    return select_wifi_network(list(networks.values()))


def worker_info(ip):
    try:
        with socket.create_connection((ip, TCP_PORT), timeout=0.8) as conn:
            conn.settimeout(1)
            conn.sendall(json.dumps({"action": "info"}).encode() + b"\n")
            data = conn.makefile("rb").readline(4096)
            info = json.loads(data.decode())
            if info.get("service") != WORKER_SERVICE:
                return None
            info["ip"] = ip
            return info
    except (OSError, ValueError, json.JSONDecodeError):
        return None


def discover_workers(wait=1.0):
    workers = {}
    networks = local_subnets()
    if networks:
        print("[*] Jaringan yang dipindai:")
        for network, own_ip, interface in networks:
            print(f"    - {interface}: {own_ip} pada {network} (Wi-Fi/hotspot maupun LAN)")
    else:
        print("[!] Tidak ada subnet IPv4 aktif yang terdeteksi oleh sistem.")
    if networks:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.settimeout(0.2)
            for network, _, _ in networks:
                try:
                    sock.sendto(b"DISCOVER_WORKERS", (str(ipaddress.ip_network(network).broadcast_address), DISCOVERY_PORT))
                except OSError:
                    continue
            deadline = time.monotonic() + wait
            while time.monotonic() < deadline:
                try:
                    raw, addr = sock.recvfrom(2048)
                    info = json.loads(raw.decode())
                    if info.get("service") != WORKER_SERVICE:
                        continue
                    info["ip"] = addr[0]
                    workers[addr[0]] = info
                except socket.timeout:
                    continue
                except (OSError, ValueError, json.JSONDecodeError):
                    continue

        # TCP fallback for LANs where broadcast discovery is blocked.
        candidates = []
        for network, own_ip, _ in networks:
            subnet = ipaddress.ip_network(network)
            first_host = int(subnet.network_address) + 1
            last_host = int(subnet.broadcast_address) - 1
            own_number = int(ipaddress.IPv4Address(own_ip))
            # Scan near the master's address. Starting at the network's first
            # address misses nearby nodes when a Wi-Fi subnet is larger than /20.
            low = max(first_host, own_number - MAX_TARGETS // 2)
            high = min(last_host, low + MAX_TARGETS - 1)
            low = max(first_host, high - MAX_TARGETS + 1)
            candidates.extend(str(ipaddress.IPv4Address(number))
                              for number in range(low, high + 1)
                              if number != own_number)
        candidates = list(dict.fromkeys(candidates))
        with ThreadPoolExecutor(max_workers=96) as pool:
            futures = [pool.submit(worker_info, ip) for ip in candidates if ip not in workers]
            for future in as_completed(futures):
                info = future.result()
                if info:
                    workers[info["ip"]] = info
    return list(workers.values())


def parse_targets(items):
    """Expand explicit IPv4 addresses/CIDRs while bounding accidental huge scans."""
    targets = set()
    for item in items:
        try:
            if "/" in item:
                network = ipaddress.ip_network(item, strict=False)
                if network.version != 4:
                    raise ValueError("hanya IPv4 yang didukung")
                if network.num_addresses > MAX_TARGETS:
                    raise ValueError(f"maksimal {MAX_TARGETS} alamat per rentang")
                targets.update(str(ip) for ip in network.hosts())
            else:
                targets.add(str(ipaddress.IPv4Address(item)))
        except (ValueError, ipaddress.AddressValueError) as exc:
            raise ValueError(f"Target tidak valid '{item}': {exc}") from exc
        if len(targets) > MAX_TARGETS:
            raise ValueError(f"Jumlah target melebihi batas {MAX_TARGETS}")
    return sorted(targets, key=ipaddress.IPv4Address)


def request_json(ip, payload, timeout):
    with socket.create_connection((ip, TCP_PORT), timeout=timeout) as conn:
        conn.settimeout(timeout)
        conn.sendall(json.dumps(payload).encode() + b"\n")
        file = conn.makefile("rb")
        response = file.readline(4 * 1024 * 1024)
        if not response:
            raise ConnectionError("worker menutup koneksi tanpa hasil")
        return json.loads(response.decode())


def run_job(worker, targets, count, timeout):
    try:
        return request_json(worker["ip"], {"action": "monitor", "targets": targets,
                            "count": count, "timeout": timeout}, max(30, count * timeout + 10))
    except (OSError, ValueError, ConnectionError) as exc:
        return {"error": str(exc), "results": []}


def ask_integer(prompt, default, minimum, maximum):
    value = input(f"{prompt} [{default}]: ").strip()
    if not value:
        return default
    try:
        number = int(value)
        if minimum <= number <= maximum:
            return number
    except ValueError:
        pass
    print(f"Input tidak valid; memakai nilai {default}.")
    return default


def print_node_metrics(label, metrics):
    if not metrics:
        return
    cpu_avg = metrics.get("cpu_avg_pct")
    cpu_peak = metrics.get("cpu_peak_pct")
    memory_avg = metrics.get("memory_avg_pct")
    memory_peak = metrics.get("memory_peak_pct")
    if None in (cpu_avg, cpu_peak, memory_avg, memory_peak):
        message = f"Utilisasi {label}: tidak tersedia ({metrics.get('measurement', 'psutil tidak tersedia')})."
        print(message)
        append_result_text(message)
        return
    message = (f"Utilisasi {label}: CPU rata-rata/puncak {cpu_avg:.1f}%/{cpu_peak:.1f}% dari total core; "
               f"RAM rata-rata/puncak {memory_avg:.2f}%/{memory_peak:.2f}%.")
    print(message)
    append_result_text(message)
    CURRENT_NODE_METRICS.append({
        "node": label,
        "cpu_avg_pct": cpu_avg,
        "cpu_peak_pct": cpu_peak,
        "memory_avg_pct": memory_avg,
        "memory_peak_pct": memory_peak,
    })


def combine_probe_rows(rows):
    """Combine independent one-probe jobs back into one summary row per IP."""
    grouped = {}
    for row in rows:
        entry = grouped.setdefault(row["ip"], {
            "sent": 0, "received": 0, "lost": 0, "latency_sum": 0.0,
            "min_ms": None, "max_ms": None, "errors": [],
        })
        if row.get("error"):
            entry["errors"].append(row["error"])
            continue
        entry["sent"] += row.get("sent", 0)
        entry["received"] += row.get("received", 0)
        entry["lost"] += row.get("lost", 0)
        if row.get("avg_ms") is not None:
            entry["latency_sum"] += row["avg_ms"] * row.get("received", 0)
            entry["min_ms"] = row["min_ms"] if entry["min_ms"] is None else min(entry["min_ms"], row["min_ms"])
            entry["max_ms"] = row["max_ms"] if entry["max_ms"] is None else max(entry["max_ms"], row["max_ms"])

    combined = []
    for ip, entry in grouped.items():
        sent, received = entry["sent"], entry["received"]
        if sent == 0 and entry["errors"]:
            combined.append({"ip": ip, "error": "; ".join(entry["errors"]), "status": "ERROR"})
            continue
        combined.append({
            "ip": ip,
            "status": "UP" if received else "DOWN",
            "sent": sent,
            "received": received,
            "lost": entry["lost"],
            "packet_loss_pct": entry["lost"] * 100 / sent if sent else 0.0,
            "avg_ms": entry["latency_sum"] / received if received else None,
            "min_ms": entry["min_ms"],
            "max_ms": entry["max_ms"],
        })
    return combined


def run_distributed_probe_jobs(targets, workers, probes_per_ip, timeout,
                               dynamic=False, simulate_failure=False, jobs_per_node=1):
    """Split probes into independent one-probe jobs so every node receives work."""
    if not targets or not workers:
        return [], 0.0, 0, 0, 0
    repetitions_per_ip = max(
        probes_per_ip,
        (len(workers) * jobs_per_node + len(targets) - 1) // len(targets),
    )
    jobs = targets * repetitions_per_ip
    raw_rows, duration, failed = monitor_distributed(
        jobs, workers, 1, timeout, simulate_failure=simulate_failure, dynamic=dynamic)
    return combine_probe_rows(raw_rows), duration, failed, len(jobs), repetitions_per_ip


def print_results(rows, duration, errors=0, baseline=None, node_count=1, node_metrics=None,
                  label="Hasil", throughput_items=None):
    rows.sort(key=lambda row: ipaddress.IPv4Address(row["ip"]))
    print("\nIP              STATUS       LATENCY avg/min/max         PACKET LOSS")
    print("-" * 78)
    for row in rows:
        if row.get("error"):
            print(f"{row['ip']:<15} ERROR        -                          -")
            continue
        avg = "-" if row["avg_ms"] is None else f"{row['avg_ms']:.2f}/{row['min_ms']:.2f}/{row['max_ms']:.2f} ms"
        print(f"{row['ip']:<15} {row['status']:<12} {avg:<26} {row['packet_loss_pct']:.1f}% ({row['lost']}/{row['sent']})")
    failed = sum(bool(row.get("error")) for row in rows)
    up = sum(row.get("status") == "UP" for row in rows)
    down = sum(row.get("status") == "DOWN" for row in rows)
    print(f"\nSelesai {duration:.2f}s — UP: {up}, DOWN: {down}, error: {errors+failed}")
    throughput_count = throughput_items if throughput_items is not None else len(rows)
    throughput_unit = "probe-task/detik" if throughput_items is not None else "IP/detik"
    throughput = throughput_count / duration if duration else 0.0
    print(f"Throughput: {throughput:.2f} {throughput_unit}" if duration else "Throughput: -")
    if node_metrics:
        print_node_metrics("master", node_metrics)
    measured = [row for row in rows if not row.get("error")]
    latencies = [row["avg_ms"] for row in measured if row.get("avg_ms") is not None]
    sent = sum(row.get("sent", 0) for row in measured)
    lost = sum(row.get("lost", 0) for row in measured)
    if measured:
        mean_loss = lost * 100 / sent if sent else 0.0
        mean_latency = sum(latencies) / len(latencies) if latencies else None
        latency_text = f"{mean_latency:.2f} ms" if mean_latency is not None else "tidak ada probe berhasil"
        print(f"Analisis: {up}/{len(rows)} target UP, latency rata-rata antar-target {latency_text}, "
              f"packet loss agregat {mean_loss:.1f}%.")
    speedup = None
    efficiency = None
    if baseline and duration:
        speedup = baseline / duration
        efficiency = speedup / node_count * 100
        print(f"Speedup: {speedup:.2f}x | Efisiensi ({node_count} node): {speedup / node_count * 100:.1f}%")
        if speedup > 1:
            print(f"Analisis performa: waktu turun {(1 - duration / baseline) * 100:.1f}% dibanding baseline.")
        elif speedup < 1:
            print(f"Analisis performa: waktu naik {(duration / baseline - 1) * 100:.1f}% dibanding baseline.")
        else:
            print("Analisis performa: waktu sama dengan baseline.")

    summary = [f"Throughput: {throughput:.3f} {throughput_unit}" if duration else "Throughput: -",
               f"UP: {up}; DOWN: {down}; error: {errors + failed}"]
    if measured:
        summary.append(f"Packet loss agregat: {mean_loss:.2f}%")
        summary.append(f"Latency rata-rata antar-target: {latency_text}")
    if baseline and duration:
        summary.append(f"Speedup: {speedup:.3f}x; efficiency: {speedup / node_count * 100:.2f}% ({node_count} node)")
    if errors + failed:
        summary.append(f"Worker/task gagal atau direqueue: {errors + failed}")
    save_result_section(label, rows, duration, summary)
    resource_metrics = current_resource_summary()
    return {
        "duration_s": duration,
        "throughput": throughput if duration else None,
        "throughput_unit": throughput_unit,
        "speedup": speedup,
        "efficiency_pct": efficiency,
        "latency_ms": mean_latency if measured and latencies else None,
        "packet_loss_pct": mean_loss if measured else None,
        "cpu_avg_pct": resource_metrics.get("cpu_avg_pct"),
        "cpu_peak_pct": resource_metrics.get("cpu_peak_pct"),
        "memory_avg_pct": resource_metrics.get("memory_avg_pct"),
        "memory_peak_pct": resource_metrics.get("memory_peak_pct"),
        "recovery_time_s": (sum(CURRENT_RECOVERY_TIMES) / len(CURRENT_RECOVERY_TIMES)
                            if CURRENT_RECOVERY_TIMES else None),
    }


def monitor_sequential(targets, count, timeout):
    from worker import monitor_one
    def run_sequential():
        rows = []
        print(f"[jalan] Sequential: mulai memantau {len(targets)} target.", flush=True)
        for index, ip in enumerate(targets, 1):
            row = monitor_one((ip, count, timeout))
            rows.append(row)
            print(f"[progres] Sequential {index}/{len(targets)} — {ip} {row['status']}", flush=True)
        return rows

    rows, metrics = measure_process_tree(run_sequential)
    print_node_metrics("master/sequential", metrics)
    return rows


def choose_workers(workers):
    print("\nNode pemroses tersedia:")
    for index, worker in enumerate(workers):
        label = "Master lokal" if worker.get("local") else "Worker LAN"
        print(f"  [{index}] {worker['host']} ({worker['ip']}) — {worker['cores']} core, {label}")
    print("Pilih indeks/rentang (contoh 0-3), all/ENTER, atau tambahkan worker: add <IP>.")
    while True:
        value = input("Node yang digunakan [all]: ").strip().lower()
        if not value or value in {"all", "*"}:
            return workers
        if value.startswith("add "):
            try:
                address = str(ipaddress.IPv4Address(value.split()[1]))
                existing = next((node for node in workers if node["ip"] == address), None)
                if existing:
                    print(f"Worker {address} sudah ada pada daftar.")
                    continue
                print(f"[*] Menghubungi worker {address} pada TCP {TCP_PORT}...")
                node = worker_info(address)
                if node:
                    workers.append(node)
                    print(f"[+] Ditambahkan: [{len(workers)-1}] {node['host']} ({address}), {node['cores']} core")
                else:
                    print("[-] Tidak ada respons worker. Pastikan worker.py berjalan dan TCP 9998 dapat dijangkau.")
            except (ValueError, IndexError):
                print("Format: add 192.168.43.123")
            continue
        indices = []
        try:
            for part in value.replace(" ", ",").split(","):
                if not part:
                    continue
                if "-" in part:
                    first, last = map(int, part.split("-", 1))
                    indices.extend(range(first, last + 1))
                else:
                    indices.append(int(part))
            if indices and all(0 <= index < len(workers) for index in indices):
                return [workers[index] for index in dict.fromkeys(indices)]
        except ValueError:
            pass
        print("Pilihan node tidak valid.")


def select_workers(all_workers, count=0):
    if count <= 0 or count >= len(all_workers):
        return all_workers
    return all_workers[:count]


def monitor_distributed(targets, workers, count, timeout, weighted=False, simulate_failure=False, dynamic=False):
    if not workers:
        return [], 0.0, 0
    if dynamic:
        return monitor_dynamic(targets, workers, count, timeout)
    if weighted:
        total_cores = sum(max(1, worker["cores"]) for worker in workers)
        chunks, start = [], 0
        for i, worker in enumerate(workers):
            size = len(targets) - start if i == len(workers) - 1 else round(len(targets) * worker["cores"] / total_cores)
            chunks.append(targets[start:start + size])
            start += size
    else:
        chunks = [targets[i::len(workers)] for i in range(len(workers))]

    start_time = time.monotonic()
    rows, failed_nodes = [], 0
    assignments = []
    injected_failure = next((i for i, node in enumerate(workers) if not node.get("local")), 0)
    for i, (worker, chunk) in enumerate(zip(workers, chunks)):
        if not chunk:
            continue
        if simulate_failure and i == injected_failure:
            print(f"[simulasi] {worker['host']} gagal; {len(chunk)} target dimasukkan kembali ke antrean.")
            failed_nodes += 1
            assignments.append((None, chunk))
        else:
            assignments.append((worker, chunk))

    with ThreadPoolExecutor(max_workers=max(1, len(assignments))) as pool:
        future_map = {}
        for worker, chunk in assignments:
            node_name = worker["host"] if worker else "retry di master lokal"
            print(f"[jalan] {node_name}: mulai {len(chunk)} target.", flush=True)
            if worker is None:
                future = pool.submit(monitor_local, chunk, count, timeout)
            elif worker.get("local"):
                future = pool.submit(monitor_local, chunk, count, timeout)
            else:
                future = pool.submit(run_job, worker, chunk, count, timeout)
            future_map[future] = (worker, chunk, time.monotonic())
        for future in as_completed(future_map):
            worker, chunk, dispatched_at = future_map[future]
            try:
                result = future.result()
            except Exception as exc:
                result = {"error": str(exc), "results": []}
            if result.get("error"):
                failed_nodes += 1
                print(f"[!] Worker {worker['host'] if worker else 'simulasi'} gagal ({result['error']}); retry lokal {len(chunk)} target.")
                recovery_started = time.monotonic()
                try:
                    result = monitor_local(chunk, count, timeout)
                except Exception as exc:
                    result = {"results": [{"ip": ip, "error": str(exc)} for ip in chunk]}
                recovery_elapsed = time.monotonic() - recovery_started
                CURRENT_RECOVERY_TIMES.append(recovery_elapsed)
                recovery_message = f"[pemulihan] Retry lokal selesai dalam {recovery_elapsed:.2f}s."
                print(recovery_message)
                append_result_text(recovery_message)
            print_node_metrics(worker["host"] if worker else "master/retry", result.get("metrics"))
            if worker is None:
                recovery_elapsed = time.monotonic() - dispatched_at
                CURRENT_RECOVERY_TIMES.append(recovery_elapsed)
                recovery_message = f"[pemulihan] Task simulasi pulih di master dalam {recovery_elapsed:.2f}s."
                print(recovery_message)
                append_result_text(recovery_message)
            print(f"[progres] {worker['host'] if worker else 'master retry'} selesai {len(result.get('results', []))}/{len(chunk)} target.", flush=True)
            rows.extend(result.get("results", []))
    return rows, time.monotonic() - start_time, failed_nodes


def monitor_dynamic(targets, workers, count, timeout):
    """Dispatch small batches to the next free node, so faster nodes get more work."""
    start_time = time.monotonic()
    batch_size = max(1, (len(targets) + len(workers) * 4 - 1) // (len(workers) * 4))
    batches = iter([targets[i:i + batch_size] for i in range(0, len(targets), batch_size)])
    rows, failed_nodes = [], 0

    def submit(pool, worker):
        try:
            chunk = next(batches)
        except StopIteration:
            return None
        print(f"[jalan] {worker['host']}: batch baru {len(chunk)} target.", flush=True)
        if worker.get("local"):
            future = pool.submit(monitor_local, chunk, count, timeout)
        else:
            future = pool.submit(run_job, worker, chunk, count, timeout)
        return future, worker, chunk

    with ThreadPoolExecutor(max_workers=len(workers)) as pool:
        pending = {}
        for worker in workers:
            task = submit(pool, worker)
            if task:
                future, assigned_worker, chunk = task
                pending[future] = (assigned_worker, chunk)
        while pending:
            completed = next(as_completed(tuple(pending)))
            worker, chunk = pending.pop(completed)
            try:
                result = completed.result()
            except Exception as exc:
                result = {"error": str(exc), "results": []}
            if result.get("error"):
                failed_nodes += 1
                print(f"[!] Worker {worker['host']} gagal; retry lokal {len(chunk)} target.")
                recovery_started = time.monotonic()
                try:
                    result = monitor_local(chunk, count, timeout)
                except Exception as exc:
                    result = {"results": [{"ip": ip, "error": str(exc)} for ip in chunk]}
                recovery_elapsed = time.monotonic() - recovery_started
                CURRENT_RECOVERY_TIMES.append(recovery_elapsed)
                recovery_message = f"[pemulihan] Retry lokal selesai dalam {recovery_elapsed:.2f}s."
                print(recovery_message)
                append_result_text(recovery_message)
            print_node_metrics(worker["host"], result.get("metrics"))
            done = len(result.get("results", []))
            print(f"[progres] {worker['host']}: batch selesai {done}/{len(chunk)} target.", flush=True)
            rows.extend(result.get("results", []))
            next_task = submit(pool, worker)
            if next_task:
                future, assigned_worker, next_chunk = next_task
                pending[future] = (assigned_worker, next_chunk)
    return rows, time.monotonic() - start_time, failed_nodes


def evaluation_main():
    print("=" * 72)
    print("DISTRIBUTED NETWORK MONITORING — TEMA 13")
    print("=" * 72)
    print("1. Pemantauan jaringan (semua worker)")
    print("2. Pengujian sequential (baseline satu proses)")
    print("3. Pengujian local parallel (multiprocessing pada master)")
    print("4. Pengujian distributed (jumlah worker dipilih)")
    print("5. Perbandingan load balancing (statis vs dinamis)")
    print("6. Fault tolerance (simulasi worker gagal dan retry lokal)")
    print("7. Scalability (variasi 1, 2, 4, 6, 9 worker + master)")
    mode = input("Pilih pengujian [1]: ").strip() or "1"
    if mode not in {str(i) for i in range(1, 8)}:
        print("Pilihan tidak valid.")
        return
    count = ask_integer("Jumlah probe per IP", 4, 1, 20)
    try:
        timeout = float(input("Timeout per probe dalam detik [1]: ").strip() or "1")
        if not 0 < timeout <= 10:
            raise ValueError
    except ValueError:
        print("Timeout tidak valid; memakai 1 detik.")
        timeout = 1.0
    print("[+] Mencari worker pada satu subnet Wi-Fi/hotspot...")
    local_ips = {address for _, address, _ in local_subnets()}
    remote_workers = [w for w in discover_workers()
                      if w["ip"] not in local_ips and w["ip"] != "127.0.0.1"]
    if not remote_workers:
        print("[-] Tidak menemukan worker jaringan; hanya pengujian sequential/local yang dapat dijalankan.")
    print("[+] Worker ditemukan:")
    for worker in remote_workers:
        print(f"    - {worker['host']} ({worker['ip']}) — {worker['cores']} core")

    all_workers = [{"host": socket.gethostname(), "ip": "127.0.0.1", "cores": os.cpu_count() or 1, "local": True}]
    all_workers.extend(remote_workers)
    workers = all_workers
    print(f"[+] Node pemroses tersedia: {len(workers)} (master lokal + worker jaringan)")

    if mode in {"1", "4", "5", "6", "7"}:
        workers = choose_workers(workers)
    targets = sorted({worker["ip"] for worker in all_workers if not worker.get("local")},
                     key=ipaddress.IPv4Address)
    print(f"[+] Target monitoring otomatis: semua {len(targets)} worker yang terdeteksi.")
    if mode == "3":
        selected_for_run = workers[:1]
    elif mode in {"1", "4", "5", "6", "7"}:
        selected_for_run = workers
    else:
        selected_for_run = []
    save_run_setup(targets, count, timeout, all_workers, selected_for_run)
    if mode == "7":
        remote_count = sum(not worker.get("local") for worker in workers)
        if remote_count < 9:
            print(f"[!] PDF meminta 9 worker untuk skenario penuh; saat ini hanya {remote_count} worker jaringan terpilih.")

    if mode == "2":
        started = time.monotonic()
        rows = monitor_sequential(targets, count, timeout)
        print_results(rows, time.monotonic() - started, label="Sequential")
    elif mode == "3":
        baseline_start = time.monotonic()
        baseline_rows = monitor_sequential(targets, count, timeout)
        baseline = time.monotonic() - baseline_start
        save_result_section("Sequential baseline", baseline_rows, baseline)
        print(f"Baseline sequential: {baseline:.2f}s")
        started = time.monotonic()
        result = monitor_local(targets, count, timeout)
        elapsed = time.monotonic() - started
        print_results(result["results"], elapsed, baseline=baseline, node_count=1,
                      node_metrics=result.get("metrics"), label="Local parallel")
    elif mode == "5":
        static_baseline = None
        for dynamic in (False, True):
            label = "dinamis, batch dikirim ke node yang selesai lebih dulu" if dynamic else "statis, pembagian rata di awal"
            print(f"\n[+] Distribusi {label}")
            rows, elapsed, failed = monitor_distributed(targets, workers, count, timeout, dynamic=dynamic)
            print_results(rows, elapsed, failed, baseline=static_baseline, node_count=len(workers),
                          label="Dynamic balancing" if dynamic else "Static balancing")
            if not dynamic:
                static_baseline = elapsed
    elif mode == "6":
        rows, elapsed, failed = monitor_distributed(targets, workers, count, timeout, simulate_failure=True)
        print_results(rows, elapsed, failed, label="Fault tolerance")
        print(f"Recovery selesai; node gagal/simulasi yang dicatat: {failed}")
    elif mode == "7":
        baseline = None
        master_node = next((node for node in workers if node.get("local")), None)
        remote_nodes = [node for node in workers if not node.get("local")]
        if master_node is None:
            master_node = {"host": socket.gethostname(), "ip": "127.0.0.1",
                           "cores": os.cpu_count() or 1, "local": True}
        for remote_count in (1, 2, 4, 6, 9):
            if len(remote_nodes) < remote_count:
                print(f"[!] Lewati skenario {remote_count} worker: hanya {len(remote_nodes)} worker tersedia/terpilih.")
                continue
            selected = [master_node] + remote_nodes[:remote_count]
            print(f"\n[+] Skalabilitas: {len(selected)-1} worker + master (target {remote_count} worker)")
            rows, elapsed, failed = monitor_distributed(targets, selected, count, timeout)
            print_results(rows, elapsed, failed, baseline=baseline, node_count=len(selected),
                          label=f"Scalability {remote_count} worker")
            if baseline is None:
                baseline = elapsed
    else:
        requested = 0
        baseline = None
        if mode == "4":
            requested = ask_integer(f"Jumlah node yang dipakai (1-{len(workers)})", len(workers), 1, len(workers))
            workers = select_workers(workers, requested)
            baseline_start = time.monotonic()
            baseline_rows = monitor_sequential(targets, count, timeout)
            baseline = time.monotonic() - baseline_start
            save_result_section("Sequential baseline", baseline_rows, baseline)
            print(f"Baseline sequential: {baseline:.2f}s")
        rows, elapsed, failed = monitor_distributed(targets, workers, count, timeout)
        print_results(rows, elapsed, failed, baseline=baseline, node_count=len(workers),
                      label="Distributed processing")


def main(repetitions=1):
    print("=" * 68)
    print("DISTRIBUTED NETWORK MONITORING — TEMA 13")
    print("=" * 68)
    print("[*] Mencari worker.py yang aktif di Wi-Fi/hotspot atau LAN...")
    local_ips = {address for _, address, _ in local_subnets()}
    remote_workers = [worker for worker in discover_workers()
                      if worker["ip"] not in local_ips and worker["ip"] != "127.0.0.1"]
    if not remote_workers:
        print("[-] Discovery otomatis belum menemukan worker.")
        print("    Pastikan Termux menjalankan versi worker.py Tema 13 terbaru (dengan protokol worker-v1).")
        print("    Anda masih bisa memasukkan IP Termux dengan format: add 192.168.x.x")

    workers = [{"host": socket.gethostname(), "ip": "127.0.0.1",
                "cores": os.cpu_count() or 1, "local": True}] + remote_workers
    print("\n[+] Worker.py yang terdeteksi:")
    for index, worker in enumerate(remote_workers, 1):
        print(f"    [{index}] {worker['host']} ({worker['ip']}) — {worker['cores']} core")
    print(f"[+] Master lokal juga tersedia sebagai node komputasi ({workers[0]['cores']} core).")

    if remote_workers:
        selected = workers
        print(f"[+] Semua {len(remote_workers)} worker jaringan otomatis disertakan dalam pengujian.")
    else:
        print("[-] Discovery otomatis belum menemukan worker; masukkan IP worker valid secara manual.")
        selected = choose_workers(workers)
    targets = sorted({worker["ip"] for worker in workers if not worker.get("local")},
                     key=ipaddress.IPv4Address)
    print(f"[+] Target monitoring otomatis: semua {len(targets)} worker yang terdeteksi.")
    if not targets:
        print("[-] Tidak ada worker untuk dipantau. Jalankan worker.py atau tambahkan IP worker yang valid.")
        return
    count = ask_integer("Jumlah probe per IP", 4, 1, 20)
    try:
        timeout = float(input("Timeout per probe dalam detik [1]: ").strip() or "1")
        if not 0 < timeout <= 10:
            raise ValueError
    except ValueError:
        print("Timeout tidak valid; memakai 1 detik.")
        timeout = 1.0

    save_run_setup(targets, count, timeout, workers, selected)
    append_result_text(f"Jumlah pengulangan benchmark: {repetitions}")
    print(f"\n[+] {len(targets)} target, {len(selected)} node pemroses.")
    print(f"[+] Suite pengujian lengkap: {repetitions} pengulangan.")
    remote_nodes = [node for node in selected if not node.get("local")]
    master_node = next((node for node in selected if node.get("local")),
                       {"host": socket.gethostname(), "ip": "127.0.0.1",
                        "cores": os.cpu_count() or 1, "local": True})
    scenario_runs = {}

    def record_scenario(name, stats):
        scenario_runs.setdefault(name, []).append(stats)

    for repetition in range(1, repetitions + 1):
        repetition_label = f"Ulangan {repetition:02d}/{repetitions}"
        print(f"\n{'=' * 18} {repetition_label} {'=' * 18}")
        append_result_text(f"\n{'=' * 18} {repetition_label} {'=' * 18}")

        print("[+] Menjalankan baseline sequential...")
        reset_measurements()
        started = time.monotonic()
        baseline_rows = monitor_sequential(targets, count, timeout)
        baseline = time.monotonic() - started
        baseline_stats = print_results(baseline_rows, baseline,
                                       label=f"{repetition_label} — Sequential baseline")
        record_scenario("Sequential baseline", baseline_stats)
        print(f"[hasil] Sequential: {baseline:.2f}s")

        print("\n[+] Menjalankan local parallel pada master...")
        reset_measurements()
        started = time.monotonic()
        local_result = monitor_local(targets, count, timeout)
        local_duration = time.monotonic() - started
        local_stats = print_results(local_result["results"], local_duration,
                                    baseline=baseline, node_count=1,
                                    node_metrics=local_result.get("metrics"),
                                    label=f"{repetition_label} — Local parallel")
        record_scenario("Local parallel", local_stats)

        # Create enough one-probe jobs to give every selected node work and
        # leave queued batches for the dynamic scheduler to redistribute.
        jobs_per_node = max(4, len(selected) // max(1, len(targets)) + 1)
        reset_measurements()
        static_rows, static_duration, static_failed, job_count, jobs_per_ip = run_distributed_probe_jobs(
            targets, selected, count, timeout, dynamic=False, jobs_per_node=jobs_per_node)
        append_result_text(f"Distributed workload: {jobs_per_ip} independent probe jobs/IP; {job_count} jobs total")
        static_stats = print_results(static_rows, static_duration, static_failed,
                                     baseline=baseline, node_count=len(selected),
                                     label=f"{repetition_label} — Distributed static",
                                     throughput_items=job_count)
        record_scenario("Distributed static / load-balance baseline", static_stats)

        print("\n[+] Perbandingan load balancing dinamis...")
        probe_jobs = targets * jobs_per_ip
        reset_measurements()
        dynamic_raw_rows, dynamic_duration, dynamic_failed = monitor_distributed(
            probe_jobs, selected, 1, timeout, dynamic=True)
        dynamic_stats = print_results(combine_probe_rows(dynamic_raw_rows), dynamic_duration,
                                      dynamic_failed, baseline=static_duration,
                                      node_count=len(selected),
                                      label=f"{repetition_label} — Load balancing dynamic",
                                      throughput_items=job_count)
        record_scenario("Load balancing dynamic", dynamic_stats)

        if remote_nodes:
            print("\n[+] Simulasi fault tolerance dan retry...")
            reset_measurements()
            fault_rows, fault_duration, fault_count, _, _ = run_distributed_probe_jobs(
                targets, selected, count, timeout, simulate_failure=True,
                jobs_per_node=2)
            fault_stats = print_results(fault_rows, fault_duration, fault_count,
                                        baseline=baseline, node_count=len(selected),
                                        label=f"{repetition_label} — Fault tolerance")
            record_scenario("Fault tolerance", fault_stats)
        else:
            skip = "Fault tolerance dilewati: tidak ada worker jaringan terpilih."
            print(f"[!] {skip}")
            append_result_text(f"[!] {repetition_label}: {skip}")

        for remote_count in (1, 2, 4, 6, 9):
            if len(remote_nodes) < remote_count:
                skip = (f"Scalability {remote_count} worker dilewati: "
                        f"hanya {len(remote_nodes)} worker jaringan ditemukan. "
                        "Semua worker yang ada tetap diuji pada konfigurasi yang tersedia.")
                print(f"[!] {skip}")
                append_result_text(f"[!] {repetition_label}: {skip}")
                continue
            scale_workers = [master_node] + remote_nodes[:remote_count]
            print(f"\n[+] Scalability: {remote_count} worker + master")
            reset_measurements()
            scale_rows, scale_duration, scale_failed, scale_jobs, _ = run_distributed_probe_jobs(
                targets, scale_workers, count, timeout)
            scale_stats = print_results(scale_rows, scale_duration, scale_failed,
                                        baseline=baseline, node_count=len(scale_workers),
                                        label=f"{repetition_label} — Scalability {remote_count} worker",
                                        throughput_items=scale_jobs)
            record_scenario(f"Scalability {remote_count} worker", scale_stats)

    if repetitions > 1:
        print_final_averages(scenario_runs)


def monitor_local(targets, count, timeout):
    from worker import monitor_targets
    results, metrics = monitor_targets(targets, count, timeout)
    return {"results": results, "metrics": metrics}


if __name__ == "__main__":
    import sys
    arguments = sys.argv[1:]
    if arguments not in ([], ["--10"], ["--evaluasi"]):
        print("Pemakaian: python master.py [--10 | --evaluasi]")
        raise SystemExit(2)
    results_path = initialize_results_file()
    try:
        if arguments == ["--evaluasi"]:
            evaluation_main()
        elif arguments == ["--10"]:
            main(repetitions=REPEAT_FLAG_RUNS)
        else:
            main(repetitions=1)
    finally:
        print(f"[hasil] Catatan hasil tersimpan di: {results_path}")
