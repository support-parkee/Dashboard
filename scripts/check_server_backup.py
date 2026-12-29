#!/usr/bin/env python3
"""
check_server_backup.py
======================
Automated Diagnostic & Sync Engine for PARKEE Server Backups
Performs:
1. Fetch latest raw rows live from Google Sheet 'Tracker Server' (gid=412136763) via Composio (with local fallback).
2. Concurrently audit each server backup:
   - Primary server SSH jump (tsh ssh support@server-<code_clean>)
   - Run repmgr cluster show to check standby replication status accurately per row
   - Probe backup server via P2P IP and Local IP
   - Check pawdog service status (Auto Promote)
   - Query PostgreSQL replag: select (extract(epoch from now()) - extract(epoch from pg_last_xact_replay_timestamp()))::int as lag;
3. Update Google Sheet via Composio (account: googlesheets_kaiser-chump).
4. Save clean telemetry JSON atomically to data/server_backup.json for the dashboard.
"""

import os
import sys
import json
import re
import time
import tempfile
import subprocess
import socket
import getpass
import shutil
import argparse
import shlex
from concurrent.futures import ThreadPoolExecutor, as_completed
import urllib.request

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

TSH_BIN = shutil.which("tsh") or ("/usr/local/bin/tsh" if os.path.exists("/usr/local/bin/tsh") else "tsh")
IS_ON_JUMP = (
    socket.gethostname() in ("admin-adg", "parkee")
    or os.environ.get("USER") == "admin-adg"
    or getpass.getuser() == "admin-adg"
    or os.path.exists("/usr/local/bin/tsh")
)

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(BASE_DIR, "data")
OUTPUT_JSON = os.path.join(DATA_DIR, "server_backup.json")
LOCATIONS_JSON = os.path.join(DATA_DIR, "locations.json")
MASTER_LOC_CACHE = os.environ.get("MASTER_LOC_CACHE", "/home/admin-adg/master_loc_cache.json")
SSH_BASE_OPTS = [
    "-o", "StrictHostKeyChecking=no",
    "-o", "UserKnownHostsFile=/dev/null",
    "-o", "ConnectTimeout=5",
    "-o", "LogLevel=ERROR",
]


def load_dotenv():
    env_path = os.path.join(BASE_DIR, ".env")
    if os.path.exists(env_path):
        with open(env_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


load_dotenv()

SPREADSHEET_ID = "1uA6XnukAPrX6Dl3EPRUuic_QADO2RILoU23XZRet-QE"
SHEET_GID = 412136763
DEFAULT_SHEET_NAME = "Sheet10"
COMPOSIO_ACCOUNT = "googlesheets_kaiser-chump"
JUMP_HOST = "admin-adg@100.123.138.90"

COMPOSIO_MCP_URL = "https://connect.composio.dev/mcp"
COMPOSIO_API_KEY = os.environ.get("COMPOSIO_API_KEY", "")
SSH_SUPPORT_PASS = os.environ.get("SSH_SUPPORT_PASS", "").strip() or "support545115"

KNOWN_CODES = {
    "bandara adi soemarmo": "0vx",
    "bandara ahmad yani": "0vy",
    "bandara i gusti ngurah rai": "0vt",
    "bandara juanda": "0vz",
    "bandara pattimura": "0vo",
    "bandara sam ratulangi": "0vw",
    "bandara sentani": "0vs",
    "bandara soekarno hatta terminal 2": "0qy",
    "bandara soekarno-hatta terminal 1": "0qx",
    "bandara sultan hassanuddin": "0w0",
    "bandara syamsudin noor": "0vp",
    "bandara yogyakarta": "0w1",
    "bandara zainudin abdul madjid": "0vv",
    "grand indonesia": "0pv",
    "thamrin city": "17l",
    "pelindo benoa": "0uu",
    "nagoya hill batam": "028",
    "bandara sultan syarif kasim ii": "0ro",
    "rs. cipto mangunkusumo (rscm)": "08b",
    "bandara radin inten ii - lampung": "0qr",
    "big mall samarinda": "043",
    "manado town square": "045"
}


def call_composio(tool_slug, arguments):
    if not COMPOSIO_API_KEY:
        print("[Composio Warning]: COMPOSIO_API_KEY not set in .env", flush=True)
        return None

    payload = {
        "jsonrpc": "2.0",
        "id": int(time.time() * 1000),
        "method": "tools/call",
        "params": {
            "name": "COMPOSIO_MULTI_EXECUTE_TOOL",
            "arguments": {
                "tools": [
                    {
                        "tool_slug": tool_slug,
                        "arguments": arguments,
                        "account": COMPOSIO_ACCOUNT
                    }
                ],
                "sync_response_to_workbench": False,
                "session_id": "backup_checker"
            }
        }
    }
    headers = {
        "x-consumer-api-key": COMPOSIO_API_KEY,
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream"
    }
    req = urllib.request.Request(COMPOSIO_MCP_URL, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as res:
            text = res.read().decode("utf-8")
            for line in text.split("\n"):
                if line.startswith("data:"):
                    data = json.loads(line[5:].strip())
                    results = data.get("result", {}).get("content", [])
                    for c in results:
                        if c.get("type") == "text":
                            parsed = json.loads(c.get("text", "{}"))
                            res_list = parsed.get("data", {}).get("results", [])
                            if res_list:
                                resp_obj = res_list[0].get("response", {})
                                if resp_obj.get("successful") is False:
                                    print(f"[Composio Tool Error ({tool_slug})]: {resp_obj.get('data')}", flush=True)
                                    return None
                                return resp_obj.get("data", {})
    except Exception as e:
        print(f"[Composio API Error ({tool_slug})]: {e}", flush=True)
    return None


def resolve_sheet_name():
    info = call_composio("GOOGLESHEETS_GET_SPREADSHEET_INFO", {
        "spreadsheet_id": SPREADSHEET_ID,
        "fields": "sheets.properties(sheetId,title)"
    })
    if info and isinstance(info.get("sheets"), list):
        for s in info["sheets"]:
            props = s.get("properties", {})
            if props.get("sheetId") == SHEET_GID and props.get("title"):
                return props["title"]
    return DEFAULT_SHEET_NAME


def fetch_sheet_rows(sheet_name, write_cache=True):
    raw_path = os.path.join(DATA_DIR, "server_backup_raw.json")
    print(f"[*] Fetching live sheet rows from '{sheet_name}' via Composio...", flush=True)
    live_data = call_composio("GOOGLESHEETS_BATCH_GET", {
        "spreadsheet_id": SPREADSHEET_ID,
        "ranges": [f"'{sheet_name}'!A3:S200"]
    })
    if live_data and isinstance(live_data.get("valueRanges"), list) and live_data["valueRanges"]:
        values = live_data["valueRanges"][0].get("values", [])
        if len(values) > 1:
            if write_cache:
                os.makedirs(DATA_DIR, exist_ok=True)
                with open(raw_path, "w", encoding="utf-8") as f:
                    json.dump(values, f, indent=2, ensure_ascii=False)
                print(f"[+] Fetched {len(values) - 1} live backup rows from Google Sheets and cached to {raw_path}.", flush=True)
            else:
                print(f"[+] Fetched {len(values) - 1} live backup rows from Google Sheets (dry-run; cache untouched).", flush=True)
            return values

    if os.path.exists(raw_path):
        print(f"[*] Live fetch unavailable; loading cached sheet data from {raw_path}...", flush=True)
        with open(raw_path, "r", encoding="utf-8") as f:
            return json.load(f)
    print("[-] Raw sheet data not found.", flush=True)
    return []


def get_teleport_nodes():
    print("[*] Retrieving Teleport registered nodes from jump host...", flush=True)
    if IS_ON_JUMP:
        cmd = [TSH_BIN, "ls", "--format=json"]
    else:
        cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", JUMP_HOST, "tsh ls --format=json"]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
        if p.returncode == 0:
            nodes = json.loads(p.stdout)
            active_names = set()
            for n in nodes:
                spec = n.get("spec", {})
                hostname = spec.get("hostname", "")
                if hostname:
                    active_names.add(hostname.lower())
                name = n.get("metadata", {}).get("name", "")
                if name:
                    active_names.add(name.lower())
            print(f"[+] Loaded {len(active_names)} active Teleport hostnames.", flush=True)
            return active_names
        else:
            print(f"[-] tsh ls failed (rc={p.returncode}): {p.stderr.strip()}", flush=True)
    except Exception as e:
        print(f"[-] Failed to fetch Teleport nodes: {e}", flush=True)
    return set()


def resolve_uniq_code(loc_name, raw_code):
    raw_code = raw_code.strip()
    if raw_code and raw_code != "-":
        if len(raw_code) == 2 and raw_code.isdigit():
            return f"0{raw_code}"
        return raw_code.lower()

    m = re.search(r"\(([a-zA-Z0-9]+)-backup|\(server-backup-([a-zA-Z0-9]+)|\(([a-zA-Z0-9]+)\)", loc_name, re.I)
    if m:
        for g in m.groups():
            if g:
                c = g.lower()
                return f"0{c}" if (len(c) == 2 and c.isdigit()) else c

    clean_name = loc_name.lower()
    for k, v in KNOWN_CODES.items():
        if k in clean_name:
            return v

    return ""


def norm_code(raw):
    c = str(raw or "").strip().lower()
    if len(c) == 2 and c.isdigit():
        return f"0{c}"
    return c


def norm_loc(raw):
    s = str(raw or "").strip().lower()
    s = re.sub(r"\([^)]*\)", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def load_zt_directory():
    """
    Build ZeroTier IP lookup maps (by_code, by_loc).
    Primary source: MASTER_LOC_CACHE (/home/admin-adg/master_loc_cache.json),
    which holds the primary server's ZeroTier IP (e.g., 10.70.4.129 for 0vs).
    Secondary source: data/locations.json (appended as alt_zts if different,
    because locations.json may point to a backup node such as 10.70.60.190).
    """
    by_code = {}
    by_loc = {}

    if os.path.exists(MASTER_LOC_CACHE):
        try:
            with open(MASTER_LOC_CACHE, "r", encoding="utf-8") as f:
                ml = json.load(f)
            for item in ml.get("locations", []):
                nc = norm_code(item.get("unicode", ""))
                nl = norm_loc(item.get("nama_lokasi", ""))
                entry = {
                    "zt": str(item.get("zerotier_ip", "")).strip(),
                    "alt_zts": [],
                    "pw": str(item.get("password_pc", "")).strip(),
                    "server_ip_local": str(item.get("server_ip_local", "")).strip(),
                }
                if nc:
                    by_code[nc] = entry
                if nl and nl not in by_loc:
                    by_loc[nl] = entry
        except Exception as e:
            print(f"[-] Warning loading {MASTER_LOC_CACHE}: {e}", flush=True)

    if os.path.exists(LOCATIONS_JSON):
        try:
            with open(LOCATIONS_JSON, "r", encoding="utf-8") as f:
                locs = json.load(f)
            if isinstance(locs, list):
                for item in locs:
                    nc = norm_code(item.get("code", "") or item.get("unicode", ""))
                    nl = norm_loc(item.get("loc", "") or item.get("nama_lokasi", ""))
                    zt = str(item.get("zt", "") or item.get("zerotier_ip", "")).strip()
                    if not zt:
                        continue
                    existing = by_code.get(nc) or by_loc.get(nl)
                    if existing:
                        if not existing["zt"]:
                            existing["zt"] = zt
                        elif zt != existing["zt"] and zt not in existing["alt_zts"]:
                            existing["alt_zts"].append(zt)
                    else:
                        entry = {"zt": zt, "alt_zts": [], "pw": "", "server_ip_local": ""}
                        if nc:
                            by_code[nc] = entry
                        if nl and nl not in by_loc:
                            by_loc[nl] = entry
        except Exception as e:
            print(f"[-] Warning loading {LOCATIONS_JSON}: {e}", flush=True)

    return by_code, by_loc


def parse_repmgr_standby_streaming(rep_out):
    """
    Strictly inspect standby rows in `repmgr cluster show` output so a running
    primary with a detached, failed, or unreachable standby is never
    misclassified as Streaming.
    """
    if not rep_out:
        return False
    lower_out = rep_out.lower()
    if (
        'not found in "pg_stat_replication"' in lower_out
        or "is not attached to its upstream" in lower_out
        or "registered as an active standby but is unreachable" in lower_out
        or "error:" in lower_out
    ):
        return False

    for line in rep_out.splitlines():
        if "|" not in line:
            continue
        cols = [c.strip().lower() for c in line.split("|")]
        if len(cols) < 4 or "standby" not in cols[2]:
            continue
        status_col = cols[3]
        if ("running" not in status_col and "streaming" not in status_col) or any(
            bad in status_col for bad in ("unreachable", "failed", "stopped", "unknown", "?", "!")
        ):
            continue
        if len(cols) >= 5:
            upstream_col = cols[4]
            if not upstream_col or upstream_col == "none" or upstream_col.startswith(("!", "?")):
                continue
        return True
    return False


def build_ssh_cmd(transport, remote_cmd):
    """Build SSH command using user `support` (never `server`)."""
    mode = transport["mode"]
    target = transport["target"]
    if mode in ("tsh", "tsh_backup"):
        inner = [TSH_BIN, "ssh", f"support@{target}", remote_cmd]
    elif mode == "zt_key":
        inner = ["ssh", "-o", "BatchMode=yes"] + SSH_BASE_OPTS + [f"support@{target}", remote_cmd]
    elif mode == "zt_pass":
        inner = ["sshpass", "-p", transport["password"], "ssh"] + SSH_BASE_OPTS + [f"support@{target}", remote_cmd]
    else:
        raise ValueError(f"Unsupported transport mode: {mode}")

    if IS_ON_JUMP:
        return inner
    quoted = " ".join(shlex.quote(a) for a in inner)
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", JUMP_HOST, quoted]


def run_via_transport(transport, remote_cmd, stdin_bytes=None, timeout=25):
    cmd = build_ssh_cmd(transport, remote_cmd)
    try:
        p = subprocess.run(cmd, input=stdin_bytes, capture_output=True, timeout=timeout)
        stdout_str = (p.stdout or b"").decode("utf-8", errors="ignore")
        stderr_str = (p.stderr or b"").decode("utf-8", errors="ignore")
        return p.returncode, stdout_str, stderr_str, False
    except subprocess.TimeoutExpired as e:
        stdout_str = (e.stdout or b"").decode("utf-8", errors="ignore") if isinstance(e.stdout, bytes) else (e.stdout or "")
        stderr_str = (e.stderr or b"").decode("utf-8", errors="ignore") if isinstance(e.stderr, bytes) else (e.stderr or "")
        return -1, stdout_str, stderr_str, True


def extract_ssh_hostname(stdout_str):
    for line in (stdout_str or "").splitlines():
        if line.startswith("__SSH_OK__:"):
            return line.split(":", 1)[1].strip()
    return ""


CONNECT_MAX_ATTEMPTS = 2
CONNECT_RETRY_DELAY_SEC = 5


def _try_connect_once(code, loc_name, row_idx, teleport_nodes, zt_entry, attempt=1):
    repmgr_cmd = 'echo "__SSH_OK__:$(hostname)"; timeout 12 repmgr -f /etc/repmgr-local.conf cluster show 2>&1'
    primary_host = f"server-{code}"
    tag = f" [attempt {attempt}/{CONNECT_MAX_ATTEMPTS}]" if attempt > 1 else ""

    # Tier 1: Primary Teleport
    if (not teleport_nodes) or (primary_host in teleport_nodes):
        t_tsh = {
            "mode": "tsh",
            "target": primary_host,
            "role": "primary",
            "label": f"Teleport ({primary_host})",
        }
        rc, out, err, timed_out = run_via_transport(t_tsh, repmgr_cmd, timeout=20)
        if extract_ssh_hostname(out):
            return t_tsh, out
        print(f"[i] Row {row_idx} ({code}){tag}: Teleport {primary_host} gagal ({'timeout' if timed_out else f'rc={rc}'}); mencoba ZeroTier fallback...", flush=True)
    else:
        print(f"[i] Row {row_idx} ({code}){tag}: primary {primary_host} tidak ada di Teleport; mencoba ZeroTier fallback...", flush=True)

    # Tier 2: ZeroTier IP fallback
    candidates = []
    for ip in [zt_entry.get("zt", "")] + list(zt_entry.get("alt_zts", [])):
        ip = str(ip or "").strip()
        if ip and ip not in candidates:
            candidates.append(ip)

    backup_hit = None
    for zt_ip in candidates:
        t_zt = {
            "mode": "zt_key",
            "target": zt_ip,
            "role": "primary",
            "label": f"ZeroTier ({zt_ip})",
        }
        rc, out, err, _ = run_via_transport(t_zt, repmgr_cmd, timeout=18)
        remote_host = extract_ssh_hostname(out)

        if not remote_host and "permission denied" in (err + out).lower() and shutil.which("sshpass"):
            pw_list = []
            for pw in (zt_entry.get("pw", ""), SSH_SUPPORT_PASS, "support545115"):
                pw = str(pw or "").strip()
                if pw and pw not in pw_list:
                    pw_list.append(pw)
            for pw in pw_list:
                t_pw = {
                    "mode": "zt_pass",
                    "target": zt_ip,
                    "password": pw,
                    "role": "primary",
                    "label": f"ZeroTier ({zt_ip})",
                }
                rc, out, err, _ = run_via_transport(t_pw, repmgr_cmd, timeout=18)
                remote_host = extract_ssh_hostname(out)
                if remote_host:
                    t_zt = t_pw
                    break

        if remote_host:
            if "backup" not in remote_host.lower():
                t_zt["role"] = "primary"
                return t_zt, out
            if backup_hit is None:
                t_zt_bkp = dict(t_zt)
                t_zt_bkp["role"] = "backup"
                t_zt_bkp["label"] = f"ZeroTier-Backup ({zt_ip})"
                backup_hit = (t_zt_bkp, out)

    # Tier 3: Backup Teleport direct fallback
    for bkp_host in (f"server-backup-{code}", f"server-{code}-backup"):
        if bkp_host in teleport_nodes:
            t_bkp = {
                "mode": "tsh_backup",
                "target": bkp_host,
                "role": "backup",
                "label": f"Teleport-Backup ({bkp_host})",
            }
            rc, out, err, _ = run_via_transport(t_bkp, repmgr_cmd, timeout=20)
            if extract_ssh_hostname(out):
                return t_bkp, out

    if backup_hit is not None:
        return backup_hit

    return None, ""


def connect_and_run_repmgr(code, loc_name, row_idx, teleport_nodes, zt_entry):
    """
    Multi-Tier SSH connection engine with retry on transient timeout:
      Tier 1: Primary Teleport (tsh ssh support@server-<code>)
      Tier 2: Primary ZeroTier IP fallback (ssh support@<zt_ip> key -> sshpass)
      Tier 3: Backup Teleport direct fallback (tsh ssh support@server-backup-<code> / server-<code>-backup)
    """
    for attempt in range(1, CONNECT_MAX_ATTEMPTS + 1):
        transport, out = _try_connect_once(code, loc_name, row_idx, teleport_nodes, zt_entry, attempt=attempt)
        if transport is not None:
            return transport, out
        if attempt < CONNECT_MAX_ATTEMPTS:
            print(
                f"[i] Row {row_idx} ({code}): semua tier SSH gagal pada percobaan {attempt}/{CONNECT_MAX_ATTEMPTS}; "
                f"retry dalam {CONNECT_RETRY_DELAY_SEC}s...",
                flush=True,
            )
            time.sleep(CONNECT_RETRY_DELAY_SEC)

    return None, ""


_PTY_RUN_CMD_SNIPPET = """
import pty, os, select, sys, time, re, subprocess

def run_cmd(ip, remote_cmd, timeout=6):
    if not ip: return ""
    pid, fd = pty.fork()
    if pid == 0:
        os.execlp('ssh', 'ssh', '-o', 'StrictHostKeyChecking=no', '-o', 'ConnectTimeout=3', f'support@{ip}', remote_cmd)
    else:
        output = b''
        sent = False
        start = time.time()
        while time.time() - start < timeout:
            r, _, _ = select.select([fd], [], [], 0.3)
            if fd in r:
                try:
                    data = os.read(fd, 1024)
                    if not data: break
                    output += data
                    if (b'password:' in output.lower() or b'password for' in output.lower()) and not sent:
                        os.write(fd, __SSH_PASS_BYTES__)
                        sent = True
                except OSError:
                    break
        try: os.close(fd)
        except: pass
        try: os.waitpid(pid, 0)
        except: pass
        return output.decode(errors='ignore')
"""


def build_primary_probe_script(code, probe_ip_p2p, ip_local, ssh_pass):
    head = _PTY_RUN_CMD_SNIPPET.replace("__SSH_PASS_BYTES__", repr((ssh_pass + chr(10)).encode("utf-8")))
    body = f"""
p2p_out = run_cmd('{probe_ip_p2p}', 'hostname')
p2p_ok = 1 if any(k in p2p_out.lower() for k in ['server', 'backup', 'ubuntu', '{code}']) else 0

loc_out = run_cmd('{ip_local}', 'hostname')
loc_ok = 1 if any(k in loc_out.lower() for k in ['server', 'backup', 'ubuntu', '{code}']) else 0

print(f"P2P_STATUS:{{p2p_ok}}")
print(f"LOCAL_STATUS:{{loc_ok}}")

target_ip = '{probe_ip_p2p}' if p2p_ok else ('{ip_local}' if loc_ok else '')
if target_ip:
    pawdog_out = run_cmd(target_ip, 'systemctl is-active pawdog')
    pawdog_act = 'active' if 'active' in pawdog_out.split() else 'inactive'
    print(f"PAWDOG_STATUS:{{pawdog_act}}")

    sql_query = "select (extract(epoch from now()) - extract(epoch from pg_last_xact_replay_timestamp()))::int as lag;"
    lag_val = ""
    for pwd in ['{code}545115', 'agent', '{ssh_pass}', 'agent545115']:
        sql_cmd = 'PGPASSWORD=' + pwd + ' psql -h 127.0.0.1 -p 5433 -d agent_{code} -U agent -w -tAc \"' + sql_query + '\" 2>&1'
        sql_out = run_cmd(target_ip, sql_cmd)
        for line in sql_out.splitlines():
            line = line.strip()
            if not line: continue
            if 'password' in line.lower() or 'support@' in line or 'error' in line.lower() or 'fatal' in line.lower(): continue
            if re.match(r'^-?\\d+$', line):
                lag_val = line
                break
        if lag_val != "":
            break
    print(f"REPLAG_STATUS:{{lag_val}}")
else:
    print("PAWDOG_STATUS:unreachable")
    print("REPLAG_STATUS:unreachable")
"""
    return head + body


def extract_primary_p2p_ip(rep_out, probe_ip_p2p):
    for line in (rep_out or "").splitlines():
        ll = line.lower()
        if "primary" in ll and "|" in line:
            m = re.search(r"host=([0-9.]+)", line)
            if m:
                return m.group(1)
    if probe_ip_p2p and probe_ip_p2p.endswith(".2"):
        return probe_ip_p2p[:-2] + ".1"
    return "10.1.1.1"


def build_backup_probe_script(code, primary_p2p_ip, primary_local_ip, ssh_pass):
    head = _PTY_RUN_CMD_SNIPPET.replace("__SSH_PASS_BYTES__", repr((ssh_pass + chr(10)).encode("utf-8")))
    body = f"""
p2p_out = run_cmd('{primary_p2p_ip}', 'hostname')
p2p_ok = 1 if any(k in p2p_out.lower() for k in ['server', 'ubuntu', '{code}']) else 0

loc_out = run_cmd('{primary_local_ip}', 'hostname') if '{primary_local_ip}' else ''
loc_ok = 1 if any(k in loc_out.lower() for k in ['server', 'ubuntu', '{code}']) else 0

print(f"P2P_STATUS:{{p2p_ok}}")
print(f"LOCAL_STATUS:{{loc_ok}}")

p_paw = subprocess.run(['systemctl', 'is-active', 'pawdog'], capture_output=True, text=True, timeout=5)
pawdog_act = 'active' if 'active' in (p_paw.stdout or '').split() else 'inactive'
print(f"PAWDOG_STATUS:{{pawdog_act}}")

sql_query = "select (extract(epoch from now()) - extract(epoch from pg_last_xact_replay_timestamp()))::int as lag;"
lag_val = ""
for pwd in ['{code}545115', 'agent', '{ssh_pass}', 'agent545115']:
    env = dict(os.environ)
    env['PGPASSWORD'] = pwd
    try:
        p_sql = subprocess.run(
            ['psql', '-h', '127.0.0.1', '-p', '5433', '-d', 'agent_{code}', '-U', 'agent', '-w', '-tAc', sql_query],
            env=env, capture_output=True, text=True, timeout=5
        )
        for line in (p_sql.stdout or '').splitlines():
            line = line.strip()
            if re.match(r'^-?\\d+$', line):
                lag_val = line
                break
    except Exception:
        pass
    if lag_val != "":
        break
print(f"REPLAG_STATUS:{{lag_val}}")
"""
    return head + body


def check_single_server(row_info, teleport_nodes, zt_by_code, zt_by_loc):
    row_idx = row_info["row_idx"]
    loc_name = row_info["loc_name"]
    code = row_info["code"].lower()
    ip_local = row_info["ip_local"]
    ip_p2p = row_info["ip_p2p"]
    status_raw = row_info["status"]

    result = dict(row_info)

    backup_hostnames = [f"server-backup-{code}", f"server-{code}-backup"]
    teleport_online = any(h in teleport_nodes for h in backup_hostnames)
    result["teleport"] = "Yes" if teleport_online else "No"

    is_pending_asset = any(k in status_raw.lower() for k in ["belum ada aset", "blocking", "asset sampai"])

    if not code:
        result["status"] = status_raw or "Tidak Diketahui"
        result["p2p"] = "Not Connected"
        result["replication"] = "Not Streaming"
        result["autopromote"] = "No"
        result["replag"] = "-"
        result["conn_note"] = ""
        result["note_col_s"] = row_info.get("col_s_note", "")
        result["audit_via"] = ""
        return result

    zt_entry = zt_by_code.get(norm_code(code)) or zt_by_loc.get(norm_loc(loc_name)) or {}
    print(f"[*] Auditing Row {row_idx}: {loc_name} ({code})...", flush=True)

    # 1. Multi-tier SSH connect and run repmgr
    transport, rep_out = connect_and_run_repmgr(code, loc_name, row_idx, teleport_nodes, zt_entry)
    if transport is None:
        if is_pending_asset:
            result["status"] = status_raw or "Belum ada aset"
            result["p2p"] = "Not Connected"
            result["replication"] = "Not Streaming"
            result["autopromote"] = "No"
            result["replag"] = "-"
            result["conn_note"] = ""
            result["note_col_s"] = row_info.get("col_s_note", "").strip()
            result["audit_via"] = ""
            print(f"[+] Row {row_idx} Done: {loc_name} | Pending asset (SSH unreachable, status preserved)", flush=True)
            return result
        prev_status = (row_info.get("status") or "").strip()
        prev_p2p = (row_info.get("p2p") or "").strip()
        prev_repl = (row_info.get("replication") or "").strip()
        prev_auto = (row_info.get("autopromote") or "").strip()
        prev_lag = (row_info.get("replag") or "").strip()

        has_prev_valid = any(v and v != "-" for v in (prev_status, prev_p2p, prev_repl, prev_auto))
        if has_prev_valid:
            result["status"] = prev_status or "Tidak Aktif"
            result["p2p"] = prev_p2p or "Not Connected"
            result["replication"] = prev_repl or "Not Streaming"
            result["autopromote"] = prev_auto or "No"
            result["replag"] = prev_lag or "-"
            result["conn_note"] = "SSH timeout saat audit (status sebelumnya dipertahankan)"
            result["audit_via"] = "Unreachable (preserved)"
        else:
            result["replication"] = "Not Streaming"
            result["p2p"] = "Not Connected"
            result["status"] = "Tidak Aktif"
            result["autopromote"] = "No"
            result["replag"] = "-"
            result["conn_note"] = "Local & P2P tidak connect"
            result["audit_via"] = "Unreachable"
        result["note_col_s"] = row_info.get("col_s_note", "").strip()
        print(
            f"[+] Row {row_idx} Done: {loc_name} | Via: {result['audit_via']} | "
            f"Repl: {result['replication']} | Auto: {result['autopromote']} | "
            f"Lag: {result['replag']} | P2P: {result['p2p']}",
            flush=True,
        )
        return result

    result["audit_via"] = transport["label"]
    is_streaming = parse_repmgr_standby_streaming(rep_out)
    result["replication"] = "Streaming" if is_streaming else "Not Streaming"

    probe_ip_p2p = ip_p2p if ip_p2p else "10.1.1.2"
    ssh_pass = SSH_SUPPORT_PASS

    # 2. Run remote probe script over the same verified transport
    if transport["role"] == "backup":
        primary_p2p_ip = extract_primary_p2p_ip(rep_out, probe_ip_p2p)
        primary_local_ip = zt_entry.get("server_ip_local", "")
        probe_script = build_backup_probe_script(code, primary_p2p_ip, primary_local_ip, ssh_pass)
    else:
        probe_script = build_primary_probe_script(code, probe_ip_p2p, ip_local, ssh_pass)

    try:
        probe_payload = probe_script.replace(chr(13) + chr(10), chr(10)).encode("utf-8")
        timed_out = False
        probe_out = ""
        for p_attempt in range(1, 3):
            rc, probe_out, probe_err, timed_out = run_via_transport(
                transport,
                "python3",
                stdin_bytes=probe_payload,
                timeout=30,
            )
            if not timed_out and ("P2P_STATUS:" in probe_out or "PAWDOG_STATUS:" in probe_out):
                break
            if p_attempt < 2:
                print(f"[i] Row {row_idx} ({code}): probe gagal/timeout pada percobaan {p_attempt}/2; retry dalam 2s...", flush=True)
                time.sleep(2)
        if timed_out or ("P2P_STATUS:" not in probe_out and "PAWDOG_STATUS:" not in probe_out):
            raise TimeoutError("Probe timed out or returned empty output")

        p2p_ok = "P2P_STATUS:1" in probe_out
        loc_ok = "LOCAL_STATUS:1" in probe_out

        if is_pending_asset and not (is_streaming or p2p_ok or loc_ok or teleport_online):
            result["status"] = status_raw or "Belum ada aset"
            result["p2p"] = "Not Connected"
            result["replication"] = "Not Streaming"
            result["autopromote"] = "No"
            result["replag"] = "-"
            result["conn_note"] = ""
            result["note_col_s"] = row_info.get("col_s_note", "").strip()
            print(f"[+] Row {row_idx} Done: {loc_name} | Via: {result['audit_via']} | Pending asset (no backup detected, status preserved)", flush=True)
            return result

        if p2p_ok:
            result["p2p"] = "Connected"
            result["status"] = "Aktif"
            if not result.get("ip_p2p"):
                result["ip_p2p"] = probe_ip_p2p
        else:
            result["p2p"] = "Not Connected"
            if loc_ok:
                result["status"] = "Aktif"
            elif result.get("replication") != "Streaming":
                result["status"] = "Tidak Aktif"
            else:
                result["status"] = "Aktif"

        conn_note = ""
        if p2p_ok and loc_ok:
            conn_note = ""
        elif loc_ok and not p2p_ok:
            conn_note = "Local connect, P2P tidak connect"
        elif p2p_ok and not loc_ok:
            conn_note = "P2P connect, Local tidak connect"
        else:
            conn_note = "Local & P2P tidak connect"

        result["conn_note"] = conn_note
        result["note_col_s"] = row_info.get("col_s_note", "").strip()

        pawdog_active = "PAWDOG_STATUS:active" in probe_out
        result["autopromote"] = "Yes" if pawdog_active else "No"

        m_lag = re.search(r"REPLAG_STATUS:(-?\d+)", probe_out)
        if m_lag and result.get("replication") == "Streaming":
            result["replag"] = f"{m_lag.group(1)}s"
        elif result.get("replication") == "Streaming":
            result["replag"] = "0s"
        else:
            result["replag"] = "-"

    except Exception as e:
        print(f"[-] Probe error on {code} via {result['audit_via']}: {e}", flush=True)
        prev_status = (row_info.get("status") or "").strip()
        prev_p2p = (row_info.get("p2p") or "").strip()
        prev_auto = (row_info.get("autopromote") or "").strip()
        prev_lag = (row_info.get("replag") or "").strip()
        if is_pending_asset and not (is_streaming or teleport_online):
            result["status"] = status_raw or "Belum ada aset"
            result["p2p"] = "Not Connected"
            result["replication"] = "Not Streaming"
            result["autopromote"] = "No"
            result["replag"] = "-"
            result["conn_note"] = ""
        elif result.get("replication") == "Streaming":
            result["status"] = "Aktif"
            result["p2p"] = prev_p2p or "Connected"
            result["autopromote"] = prev_auto or "No"
            result["replag"] = prev_lag if (prev_lag and prev_lag != "-") else "0s"
            result["conn_note"] = "Probe timeout (status sebelumnya dipertahankan)"
        elif any(v and v != "-" for v in (prev_status, prev_p2p, prev_auto)):
            result["status"] = prev_status or "Tidak Aktif"
            result["p2p"] = prev_p2p or "Not Connected"
            result["autopromote"] = prev_auto or "No"
            result["replag"] = prev_lag or "-"
            result["conn_note"] = "Probe timeout (status sebelumnya dipertahankan)"
        else:
            result["p2p"] = "Not Connected"
            result["autopromote"] = "No"
            result["replag"] = "-"
            result["conn_note"] = "Local & P2P tidak connect"
        result["note_col_s"] = row_info.get("col_s_note", "").strip()

    print(f"[+] Row {row_idx} Done: {loc_name} | Via: {result['audit_via']} | Repl: {result['replication']} | Auto: {result['autopromote']} | Lag: {result['replag']} | P2P: {result['p2p']}", flush=True)
    return result


def _row_to_sheet_values(r):
    return [
        r["loc_name"],
        r["code"],
        r["status"],
        r["p2p"],
        r["cable_type"],
        r["teleport"],
        r["ip_local"],
        r["ip_p2p"],
        r["replication"],
        r["autopromote"],
        r["replag"],
        r["notes"]
    ]


def _row_to_export_obj(r):
    return {
        "loc": r["loc_name"],
        "code": r["code"],
        "status": r["status"],
        "p2p": r["p2p"],
        "cable_type": r["cable_type"],
        "teleport": r["teleport"],
        "ip_local": r["ip_local"],
        "ip_p2p": r["ip_p2p"],
        "replication": r["replication"],
        "autopromote": r["autopromote"],
        "replag": r["replag"],
        "notes": r["notes"],
        "note_col_s": r.get("note_col_s", ""),
        "conn_note": r.get("conn_note", ""),
        "audit_via": r.get("audit_via", "")
    }


def update_google_sheet(audited_rows, sheet_name, is_partial=False):
    print(f"\n[*] Preparing batch updates for Google Sheet '{sheet_name}'...", flush=True)
    if is_partial:
        ok_all = True
        for r in audited_rows:
            r_idx = r["row_idx"]
            update_range = f"'{sheet_name}'!A{r_idx}:L{r_idx}"
            print(f"[*] Pushing partial update to {update_range} via Composio ({COMPOSIO_ACCOUNT})...", flush=True)
            resp = call_composio("GOOGLESHEETS_VALUES_UPDATE", {
                "spreadsheet_id": SPREADSHEET_ID,
                "range": update_range,
                "value_input_option": "USER_ENTERED",
                "values": [_row_to_sheet_values(r)]
            })
            if resp is None:
                ok_all = False
        if ok_all:
            print(f"[✓] Google Sheet '{sheet_name}' partial update succeeded!", flush=True)
        else:
            print(f"[!] Warning: One or more partial Google Sheet updates failed.", flush=True)
        return ok_all

    sheet_values = [_row_to_sheet_values(r) for r in audited_rows]
    start_row = 4
    end_row = 4 + len(sheet_values) - 1
    update_range = f"'{sheet_name}'!A{start_row}:L{end_row}"

    print(f"[*] Pushing updates to Google Sheet range {update_range} via Composio ({COMPOSIO_ACCOUNT})...", flush=True)
    resp1 = call_composio("GOOGLESHEETS_VALUES_UPDATE", {
        "spreadsheet_id": SPREADSHEET_ID,
        "range": update_range,
        "value_input_option": "USER_ENTERED",
        "values": sheet_values
    })
    if resp1 is not None:
        print(f"[✓] Google Sheet '{sheet_name}' updated successfully!", flush=True)
        return True
    else:
        print(f"[!] Warning: Google Sheet update returned incomplete status.", flush=True)
        return False


def save_to_dashboard_json(audited_rows, is_partial=False):
    print(f"[*] Exporting dataset to {OUTPUT_JSON}...", flush=True)
    if is_partial and os.path.exists(OUTPUT_JSON):
        with open(OUTPUT_JSON, "r", encoding="utf-8") as f:
            existing = json.load(f)
        by_code = {norm_code(r["code"]): _row_to_export_obj(r) for r in audited_rows if r.get("code")}
        by_loc = {r["loc_name"]: _row_to_export_obj(r) for r in audited_rows}
        export_data = []
        replaced = set()
        for item in existing:
            nc = norm_code(item.get("code", ""))
            loc = item.get("loc", "")
            if nc in by_code:
                export_data.append(by_code[nc])
                replaced.add(nc)
            elif loc in by_loc:
                export_data.append(by_loc[loc])
                replaced.add(loc)
            else:
                export_data.append(item)
        for r in audited_rows:
            nc = norm_code(r["code"])
            if nc not in replaced and r["loc_name"] not in replaced:
                export_data.append(_row_to_export_obj(r))
    else:
        export_data = [_row_to_export_obj(r) for r in audited_rows]

    os.makedirs(DATA_DIR, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".bkp_", suffix=".json", dir=DATA_DIR)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(export_data, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, OUTPUT_JSON)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise
    print(f"[✓] Saved {len(export_data)} server backup records to {OUTPUT_JSON}.", flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description="PARKEE Server Backup Telemetry Sweep Engine")
    parser.add_argument("--code", action="append", default=[], help="Filter audit to specific location code(s), repeatable or comma-separated")
    parser.add_argument("--dry-run", action="store_true", help="Run diagnostics without writing to Google Sheets or server_backup.json")
    args = parser.parse_args(argv)

    filter_codes = set()
    for item in args.code:
        for part in str(item).split(","):
            nc = norm_code(part)
            if nc:
                filter_codes.add(nc)
    dry_run = args.dry_run

    print("==================================================================", flush=True)
    print("  PARKEE HIGH-AVAILABILITY SERVER BACKUP TELEMETRY SWEEP ENGINE   ", flush=True)
    print("==================================================================", flush=True)

    sheet_name = resolve_sheet_name()
    print(f"[*] Target Sheet (gid={SHEET_GID}): '{sheet_name}'", flush=True)
    raw_rows = fetch_sheet_rows(sheet_name, write_cache=not dry_run)
    if not raw_rows or len(raw_rows) <= 1:
        print("[-] No rows retrieved from sheet. Aborting.", flush=True)
        sys.exit(1)

    row_objects = []
    for idx, r in enumerate(raw_rows[1:], start=4):
        loc_name = r[0].strip() if len(r) > 0 else ""
        if not loc_name:
            continue
        raw_code = r[1].strip() if len(r) > 1 else ""
        resolved_code = resolve_uniq_code(loc_name, raw_code)

        status = r[2].strip() if len(r) > 2 else "Aktif"
        p2p = r[3].strip() if len(r) > 3 else "Connected"
        cable_type = r[4].strip() if len(r) > 4 else "Rakitan CAT6"
        teleport = r[5].strip() if len(r) > 5 else "No"
        ip_local = r[6].strip() if len(r) > 6 else ""
        ip_p2p = r[7].strip() if len(r) > 7 else ""
        replication = r[8].strip() if len(r) > 8 else "Streaming"
        autopromote = r[9].strip() if len(r) > 9 else "No"
        replag = r[10].strip() if len(r) > 10 else ""
        notes = r[11].strip() if len(r) > 11 else ""
        col_s_note = r[18].strip() if len(r) > 18 else ""

        row_objects.append({
            "row_idx": idx,
            "loc_name": loc_name,
            "code": resolved_code,
            "status": status,
            "p2p": p2p,
            "cable_type": cable_type,
            "teleport": teleport,
            "ip_local": ip_local,
            "ip_p2p": ip_p2p,
            "replication": replication,
            "autopromote": autopromote,
            "replag": replag,
            "notes": notes,
            "col_s_note": col_s_note
        })

    if filter_codes:
        row_objects = [ro for ro in row_objects if norm_code(ro["code"]) in filter_codes]
        print(f"[*] Filtered to {len(row_objects)} row(s) matching codes: {sorted(filter_codes)}", flush=True)

    print(f"[+] Loaded {len(row_objects)} backup server locations to audit.", flush=True)
    teleport_nodes = get_teleport_nodes()
    zt_by_code, zt_by_loc = load_zt_directory()
    print(f"[+] Loaded ZeroTier directory ({len(zt_by_code)} codes, {len(zt_by_loc)} locations).", flush=True)

    audited_map = {}
    with ThreadPoolExecutor(max_workers=6) as executor:
        future_to_idx = {
            executor.submit(check_single_server, ro, teleport_nodes, zt_by_code, zt_by_loc): ro["row_idx"]
            for ro in row_objects
        }
        for future in as_completed(future_to_idx):
            idx = future_to_idx[future]
            try:
                res = future.result()
                audited_map[idx] = res
            except Exception as e:
                print(f"[-] Exception auditing row {idx}: {e}", flush=True)

    audited_rows = [audited_map[ro["row_idx"]] for ro in row_objects if ro["row_idx"] in audited_map]

    if dry_run:
        print("\n[DRY-RUN] Skipping Google Sheet update and server_backup.json write.", flush=True)
        print(json.dumps(audited_rows, indent=2, ensure_ascii=False), flush=True)
    else:
        is_partial = bool(filter_codes)
        update_google_sheet(audited_rows, sheet_name, is_partial=is_partial)
        save_to_dashboard_json(audited_rows, is_partial=is_partial)

    print("\n[✓] ALL TASKS COMPLETED SUCCESSFULLY!", flush=True)


if __name__ == "__main__":
    main()
