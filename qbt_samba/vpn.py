"""qbt-samba VPN: connects the container to an OpenVPN provider (made for
TunnelBear, which ships plain OpenVPN config files) and can stop qBittorrent
from reaching the internet outside the tunnel.

OpenVPN runs as the systemd unit qbt-vpn.service. This module writes its
config, starts and stops it, reads its status, and manages the kill switch
firewall rules. Standard library only.
"""

import base64
import io
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import urllib.parse
import zipfile

log = logging.getLogger("qbt-samba.vpn")

IFACE = "qbtvpn"           # the tunnel's network interface
UNIT = "qbt-vpn.service"
CHAIN = "QBT_VPN"

# Directives that run programs, write files, or that we set ourselves. They're
# dropped from uploaded configs so a config file can't do anything as root.
BLOCKED = {
    "up", "down", "route-up", "route-pre-down", "ipchange", "tls-verify", "auth-user-pass-verify",
    "client-connect", "client-disconnect", "learn-address", "plugin", "script-security",
    "log", "log-append", "status", "status-version", "cd", "writepid", "daemon", "user", "group",
    "chroot", "config", "auth-user-pass", "askpass", "auth-nocache", "dev", "dev-type", "dev-node",
    "iproute", "tmp-dir", "syslog", "tls-export-cert", "replay-persist", "machine-readable-output",
    "client-config-dir", "keying-material-exporter", "service", "up-restart", "down-pre",
}
# Directives whose argument is a file name. It must be one of the uploaded files.
FILE_ARGS = {"ca", "cert", "key", "tls-auth", "tls-crypt", "tls-crypt-v2", "pkcs12", "crl-verify",
             "dh", "extra-certs", "secret", "http-proxy-user-pass"}
FILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._()+,-]{0,99}$")
FILE_EXTS = (".ovpn", ".conf", ".crt", ".key", ".pem", ".p12")
MAX_FILES = 500
MAX_FILE_BYTES = 1024 * 1024
MAX_UPLOAD_BYTES = 8 * 1024 * 1024

# Private (local network) address ranges. They stay off the tunnel, and the
# kill switch always lets qBittorrent reach them. Add others (a LAN with public
# addresses, Tailscale's 100.64.0.0/10, ...) with "lan_networks" in config.json.
LAN_V4 = ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "224.0.0.0/4"]
LAN_V6 = ["fe80::/10", "fc00::/7", "ff00::/8"]
PRIVATE_ROUTES_V4 = ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"]


def _netmask(prefix):
    bits = (0xFFFFFFFF << (32 - prefix)) & 0xFFFFFFFF
    return ".".join(str((bits >> s) & 255) for s in (24, 16, 8, 0))

# What the OpenVPN log says, and what to tell the person.
LOG_HINTS = [
    ("AUTH_FAILED", "The VPN rejected the username or password. For TunnelBear, use your TunnelBear account email and password."),
    ("Cannot open TUN/TAP dev", "This container has no TUN device, so it can't start a VPN. On the Proxmox host, add /dev/net/tun to the container (see README, 'VPN') and restart it."),
    ("Cannot resolve host address", "Couldn't look up the VPN server's address. Check the container's internet and DNS."),
    ("RESOLVE: Cannot resolve", "Couldn't look up the VPN server's address. Check the container's internet and DNS."),
    ("TLS key negotiation failed", "Couldn't reach the VPN server. Try another location."),
    ("TLS Error", "Couldn't set up a secure connection to the VPN server. Try another location."),
    ("Options error", "OpenVPN didn't accept this config file."),
    ("Exiting due to fatal error", "OpenVPN stopped with an error."),
]


class ApiError(Exception):
    """An error the HTTP API returns to the browser (server.py uses this too)."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def _err(status, message):
    return ApiError(status, message)


def _atomic_write(path, text, mode=0o600):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-")
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _split_args(line):
    """Split an OpenVPN config line into words, honouring quotes."""
    out, cur, quote, i = [], "", None, 0
    while i < len(line):
        c = line[i]
        if quote:
            if c == "\\" and quote == '"' and i + 1 < len(line):
                cur += line[i + 1]; i += 2; continue
            if c == quote:
                quote = None
            else:
                cur += c
        elif c in "\"'":
            quote = c
        elif c.isspace():
            if cur:
                out.append(cur); cur = ""
        elif c in "#;" and not cur and not out:
            break
        else:
            cur += c
        i += 1
    if cur:
        out.append(cur)
    return out


def sanitize_config(text, available_files):
    """Return the config with dangerous directives removed. Raises ValueError
    if it refers to a file that isn't among available_files."""
    lines, block = [], None
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        stripped = raw.strip()
        if block:
            lines.append(raw)
            if stripped.lower() == "</" + block + ">":
                block = None
            continue
        m = re.match(r"^<([a-z0-9-]+)>$", stripped.lower())
        if m:
            block = m.group(1)
            lines.append(raw)
            continue
        words = _split_args(stripped)
        if not words:
            lines.append(raw)
            continue
        directive = words[0].lower().lstrip("-")
        if directive in BLOCKED or directive.startswith("management"):
            lines.append("# removed by qbt-samba: " + directive)
            continue
        if directive in FILE_ARGS and len(words) > 1 and words[1] != "[inline]":
            name = words[1]
            if "/" in name or "\\" in name or name not in available_files:
                raise ValueError("it needs the file \"{}\", which wasn't in the upload. "
                                 "Upload the whole zip from your VPN provider.".format(name))
        lines.append(raw)
    if block:
        raise ValueError("the <{}> block is never closed".format(block))
    return "\n".join(lines).rstrip("\n") + "\n"


def location_name(filename):
    name = os.path.splitext(filename)[0]
    name = re.sub(r"^TunnelBear[ _-]+", "", name, flags=re.I)
    return name.strip() or filename


def iface_ipv4(name):
    """The IPv4 address of a network interface, or None if it has none."""
    import fcntl
    import socket
    import struct
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        packed = fcntl.ioctl(sock.fileno(), 0x8915, struct.pack("256s", name.encode()[:15]))  # SIOCGIFADDR
        return socket.inet_ntoa(packed[20:24])
    except OSError:
        return None
    finally:
        sock.close()


class _Result:
    def __init__(self, returncode, stdout, stderr):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


class VpnManager:
    def __init__(self, config, state_dir, runner):
        self.config = config
        self.runner = runner
        self.lock = threading.RLock()
        self.dir = os.path.join(state_dir, "vpn")
        self.configs_dir = os.path.join(self.dir, "configs")
        self.settings_file = os.path.join(self.dir, "vpn.json")
        self.auth_file = os.path.join(self.dir, "auth.txt")
        self.active_file = os.path.join(self.dir, "active.conf")
        self.log_file = config.get("vpn_log", "/var/log/qbt-vpn.log")
        self.status_file = config.get("vpn_status", "/run/qbt-vpn.status")
        os.makedirs(self.configs_dir, mode=0o700, exist_ok=True)
        os.chmod(self.dir, 0o700)
        self.settings = self._load()

    # ---- persistence -----------------------------------------------------

    def _load(self):
        settings = {"config": "", "username": "", "enabled": False, "killswitch": False}
        try:
            with open(self.settings_file) as f:
                settings.update(json.load(f))
        except FileNotFoundError:
            pass
        return settings

    def _save(self):
        _atomic_write(self.settings_file, json.dumps(self.settings, indent=2))

    def configs(self):
        try:
            names = os.listdir(self.configs_dir)
        except FileNotFoundError:
            return []
        out = [{"file": n, "name": location_name(n)} for n in names if n.lower().endswith((".ovpn", ".conf"))]
        return sorted(out, key=lambda c: c["name"].lower())

    # ---- uploads ---------------------------------------------------------

    def upload(self, data):
        """Store an uploaded .zip (TunnelBear's download) or single .ovpn.
        Replaces the configs uploaded before."""
        if not isinstance(data, dict):
            raise _err(400, "Expected a JSON object")
        filename = os.path.basename(str(data.get("filename", "")).replace("\\", "/"))
        try:
            raw = base64.b64decode(str(data.get("content", "")), validate=True)
        except ValueError:
            raise _err(400, "The file didn't arrive intact; try again")
        if not raw:
            raise _err(400, "Choose a file to upload")
        if len(raw) > MAX_UPLOAD_BYTES:
            raise _err(413, "That file is too large for a VPN config")

        files = {}
        if raw[:4] == b"PK\x03\x04" or filename.lower().endswith(".zip"):
            try:
                zf = zipfile.ZipFile(io.BytesIO(raw))
            except zipfile.BadZipFile:
                raise _err(400, "That zip file couldn't be opened")
            for info in zf.infolist():
                if info.is_dir():
                    continue
                parts = info.filename.replace("\\", "/").split("/")
                name = parts[-1]
                if "__MACOSX" in parts or name.startswith(".") or not name.lower().endswith(FILE_EXTS):
                    continue
                if not FILE_RE.match(name) or name in files:
                    continue
                if info.file_size > MAX_FILE_BYTES or len(files) >= MAX_FILES:
                    raise _err(400, "The zip has files that are too large or too many files")
                files[name] = zf.read(info)
        else:
            if not filename.lower().endswith((".ovpn", ".conf")):
                raise _err(400, "Upload a .ovpn file or the .zip of config files from your VPN provider")
            if not FILE_RE.match(filename):
                raise _err(400, "Rename the file to use only letters, numbers, spaces, . _ - ( )")
            files[filename] = raw

        configs = [n for n in files if n.lower().endswith((".ovpn", ".conf"))]
        if not configs:
            raise _err(400, "No .ovpn files found in that upload")
        clean, problems = {}, []
        for name, content in files.items():
            if name in configs:
                try:
                    text = content.decode("utf-8")
                except UnicodeDecodeError:
                    text = content.decode("latin-1")
                try:
                    clean[name] = sanitize_config(text, set(files)).encode("utf-8")
                except ValueError as e:
                    problems.append("{} was skipped: {}".format(name, e))
            else:
                clean[name] = content
        if not any(n in configs for n in clean):
            raise _err(400, problems[0] if problems else "No usable .ovpn files in that upload")

        with self.lock:
            new = tempfile.mkdtemp(dir=self.dir, prefix=".configs-")
            os.chmod(new, 0o700)
            for name, content in clean.items():
                with open(os.path.join(new, name), "wb") as f:
                    os.fchmod(f.fileno(), 0o600)
                    f.write(content)
            old = self.configs_dir + ".old"
            shutil.rmtree(old, ignore_errors=True)
            if os.path.isdir(self.configs_dir):
                os.rename(self.configs_dir, old)
            os.rename(new, self.configs_dir)
            shutil.rmtree(old, ignore_errors=True)
            if self.settings["config"] not in clean:
                self.settings["config"] = ""
                self._save()
            return {"configs": self.configs(), "warnings": problems}

    # ---- settings --------------------------------------------------------

    def save_settings(self, data):
        if not isinstance(data, dict):
            raise _err(400, "Expected a JSON object")
        with self.lock:
            s = dict(self.settings)
            if "config" in data:
                cfg = str(data["config"] or "")
                if cfg and cfg not in {c["file"] for c in self.configs()}:
                    raise _err(400, "Pick a location from the list")
                s["config"] = cfg
            if "username" in data:
                user = str(data["username"] or "").strip()
                if len(user) > 256 or any(c in user for c in "\r\n\x00"):
                    raise _err(400, "The username can't contain line breaks")
                s["username"] = user
            password = data.get("password")
            if password:
                password = str(password)
                if len(password) > 256 or any(c in password for c in "\r\n\x00"):
                    raise _err(400, "The password can't contain line breaks and must be at most 256 characters")
            elif s["username"] != self.settings["username"] and self.has_password():
                raise _err(400, "Enter the password again when you change the username")
            if password:
                _atomic_write(self.auth_file, "{}\n{}\n".format(s["username"], password))
            elif self.has_password():
                # Keep the saved password, with the (possibly unchanged) username.
                with open(self.auth_file) as f:
                    old = f.read().split("\n")
                _atomic_write(self.auth_file, "{}\n{}\n".format(s["username"], old[1] if len(old) > 1 else ""))
            if "killswitch" in data:
                want = bool(data["killswitch"])
                if want and int(self.config.get("uid", 0)) == 0:
                    raise _err(400, "The kill switch needs qBittorrent to run as its own user, not root. "
                                    "Use 'Bind qBittorrent to the VPN' instead.")
                s["killswitch"] = want
            changed_conn = s["config"] != self.settings["config"] or s["username"] != self.settings["username"] or password
            self.settings = s
            self._save()
            if "killswitch" in data:
                self.apply_firewall()
            if changed_conn and s["enabled"]:
                self._start(restart=True)
            return self.status()

    def has_password(self):
        return os.path.isfile(self.auth_file)

    # ---- connect / disconnect -------------------------------------------

    def connect(self):
        with self.lock:
            if not self.settings["config"]:
                raise _err(400, "Upload your VPN config files and pick a location first")
            if not self.settings["username"] or not self.has_password():
                raise _err(400, "Enter your VPN username and password first")
            if not shutil.which("openvpn") and not self.config.get("vpn_skip_checks"):
                raise _err(503, "OpenVPN isn't installed; run update.sh in the container")
            if not os.path.exists("/dev/net/tun") and not self.config.get("vpn_skip_checks"):
                raise _err(503, LOG_HINTS[1][1])
            self.settings["enabled"] = True
            self._save()
            self._start(restart=True)
            return self.status()

    def disconnect(self):
        with self.lock:
            self.settings["enabled"] = False
            self._save()
            self.runner.run(["systemctl", "disable", "--now", UNIT])
            return self.status()

    def lan_networks(self):
        """(IPv4, IPv6) networks treated as the local network."""
        import ipaddress
        v4, v6 = list(LAN_V4), list(LAN_V6)
        for net in self.config.get("lan_networks") or []:
            try:
                n = ipaddress.ip_network(str(net).strip(), strict=False)
            except ValueError:
                log.warning("Ignoring lan_networks entry %r: not a network", net)
                continue
            (v4 if n.version == 4 else v6).append(str(n))
        return v4, v6

    def _lan_routes(self):
        """Routes that keep local networks (other VLANs and subnets behind
        your router, NAS boxes, the browser using the WebUI) off the tunnel.
        Without them, the VPN's default route would swallow replies to any
        address not on the container's own subnet."""
        import ipaddress
        nets = PRIVATE_ROUTES_V4 + [n for n in self.lan_networks()[0] if n not in LAN_V4]
        out = []
        for net in nets:
            n = ipaddress.ip_network(net)
            out.append("route {} {} net_gateway".format(n.network_address, _netmask(n.prefixlen)))
        return out

    def _write_active(self):
        src = os.path.join(self.configs_dir, self.settings["config"])
        with open(src, encoding="utf-8") as f:
            body = f.read()
        text = "\n".join([
            "# Written by qbt-samba from {}. Edit the VPN in the WebUI, not here.".format(self.settings["config"]),
            "cd " + self.configs_dir,
            body.rstrip("\n"),
            "",
            "# --- added by qbt-samba ---",
            "dev " + IFACE,
            "dev-type tun",
            "auth-user-pass " + self.auth_file,
            "auth-nocache",
            "script-security 1",
            "status {} 10".format(self.status_file),
            "log " + self.log_file,
            "verb 3",
            # TunnelBear's configs are IPv4 only; keep IPv6 off the tunnel.
            'pull-filter ignore "route-ipv6"',
            'pull-filter ignore "ifconfig-ipv6"',
            "# Keep the local network off the tunnel.",
        ] + self._lan_routes() + [""])
        _atomic_write(self.active_file, text)

    def _start(self, restart=False):
        self._write_active()
        # Clear systemd's "failed too often" lock from earlier attempts.
        self.runner.run(["systemctl", "reset-failed", UNIT])
        self.runner.run(["systemctl", "enable", UNIT])
        self.runner.run(["systemctl", "restart" if restart else "start", UNIT])

    def boot(self):
        """At boot, before qBittorrent starts: put the kill switch in place."""
        try:
            self.apply_firewall()
        except Exception:
            log.exception("Couldn't set up the VPN kill switch")

    # ---- status ----------------------------------------------------------

    def _unit_state(self):
        res = self.runner.run(["systemctl", "is-active", UNIT])
        return (res.stdout or "").strip() or "inactive"

    def _iface_ip(self):
        return iface_ipv4(IFACE)

    def _log_tail(self, max_bytes=16384):
        try:
            with open(self.log_file, "rb") as f:
                f.seek(0, os.SEEK_END)
                f.seek(max(0, f.tell() - max_bytes))
                return f.read().decode("utf-8", "replace")
        except OSError:
            return ""

    def last_error(self):
        tail = self._log_tail()
        # Only errors since the last successful connection count.
        done = tail.rfind("Initialization Sequence Completed")
        if done >= 0:
            tail = tail[done:]
        for needle, hint in LOG_HINTS:
            if needle in tail:
                return hint
        return None

    def _traffic(self):
        out = {}
        try:
            with open(self.status_file) as f:
                for line in f:
                    k, _, v = line.strip().partition(",")
                    if k in ("TUN/TAP read bytes", "TUN/TAP write bytes"):
                        out["received" if "read" in k else "sent"] = int(v)
        except (OSError, ValueError):
            pass
        return out

    def status(self):
        with self.lock:
            unit = self._unit_state()
            ip = self._iface_ip() if unit in ("active", "activating", "reloading") else None
            error = None
            if ip:
                state = "connected"
            elif unit in ("active", "activating", "reloading"):
                state = "connecting"
                error = self.last_error()
                if error:
                    state = "error"
            elif self.settings["enabled"]:
                state = "error"
                error = self.last_error() or "OpenVPN isn't running. See: journalctl -u qbt-vpn"
            else:
                state = "disconnected"
            cfg = self.settings["config"]
            return {
                "state": state,
                "error": error,
                "interface": IFACE,
                "vpn_ip": ip,
                "traffic": self._traffic() if ip else {},
                "location": location_name(cfg) if cfg else None,
                "settings": {
                    "config": cfg,
                    "username": self.settings["username"],
                    "has_password": self.has_password(),
                    "enabled": self.settings["enabled"],
                    "killswitch": self.settings["killswitch"],
                },
                "configs": self.configs(),
                "checks": {
                    "openvpn": bool(shutil.which("openvpn")) or bool(self.config.get("vpn_skip_checks")),
                    "tun": os.path.exists("/dev/net/tun") or bool(self.config.get("vpn_skip_checks")),
                    "killswitch_possible": int(self.config.get("uid", 0)) != 0,
                },
            }

    def public_ip(self):
        """Ask a public service which address the tunnel's traffic comes from."""
        import http.client
        ip = self._iface_ip()
        if not ip:
            raise _err(409, "The VPN isn't connected")
        conn = http.client.HTTPSConnection("api.ipify.org", 443, timeout=10, source_address=(ip, 0))
        try:
            conn.request("GET", "/?format=json")
            res = conn.getresponse()
            data = json.loads(res.read().decode() or "{}")
            return {"ip": data.get("ip"), "checked_at": int(time.time())}
        except (OSError, ValueError) as e:
            raise _err(502, "Couldn't check the address through the VPN: {}".format(e))
        finally:
            conn.close()

    # ---- kill switch -----------------------------------------------------

    def apply_firewall(self):
        """Block qBittorrent's user from sending anything except through the
        tunnel, to the local network, or to itself. Removes the rules when the
        kill switch is off."""
        uid = int(self.config.get("uid", 0))
        on = bool(self.settings.get("killswitch")) and uid != 0
        errors = []
        webui_port = urllib.parse.urlsplit(self.config.get("qbt_url", "")).port or 8090
        v4, v6 = self.lan_networks()
        for tool, lan in (("iptables", v4), ("ip6tables", v6)):
            def run(*a, tool=tool):
                try:
                    return self.runner.run([tool, "-w"] + list(a))
                except FileNotFoundError:
                    return _Result(127, "", tool + " is not installed")
            # Remove our jump (possibly several copies) and empty the chain.
            for _ in range(10):
                if run("-D", "OUTPUT", "-j", CHAIN).returncode != 0:
                    break
            run("-F", CHAIN)
            if not on:
                run("-X", CHAIN)
                continue
            run("-N", CHAIN)
            rules = [
                ["-m", "owner", "!", "--uid-owner", str(uid), "-j", "RETURN"],
                ["-o", "lo", "-j", "RETURN"],
                ["-o", IFACE, "-j", "RETURN"],
                # Answers from the WebUI, whatever address the browser is on
                # (another VLAN, Tailscale, IPv6). Samba mounts are made by the
                # kernel, not qBittorrent's user, so they're never blocked.
                ["-p", "tcp", "--sport", str(webui_port), "-j", "RETURN"],
            ] + [["-d", net, "-j", "RETURN"] for net in lan] + [["-j", "REJECT"]]
            for rule in rules:
                res = run("-A", CHAIN, *rule)
                if res.returncode != 0:
                    errors.append("{}: {}".format(tool, (res.stderr or "").strip()))
                    break
            else:
                res = run("-I", "OUTPUT", "1", "-j", CHAIN)
                if res.returncode != 0:
                    errors.append("{}: {}".format(tool, (res.stderr or "").strip()))
        if on and any(e.startswith("iptables:") for e in errors):
            raise _err(500, "Couldn't turn on the kill switch ({}). Is iptables installed?".format(errors[0]))
        for e in errors:
            log.warning("Kill switch: %s", e)
