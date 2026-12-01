// qbt-samba: the VPN window in the qBittorrent WebUI.
(function () {
    "use strict";

    // The installer replaces this with the configured port.
    var PORT = "__QBT_SAMBA_PORT__";
    if (PORT.indexOf("__") === 0) PORT = "8099";
    var API = location.protocol + "//" + location.hostname + ":" + PORT + "/api";

    var $ = function (id) { return document.getElementById(id); };
    var form = $("vpnForm");
    var current = null;   // last status from the service
    var pollTimer = null;

    function api(method, path, body) {
        var opts = { method: method, credentials: "include", headers: {} };
        if (body !== undefined) {
            opts.headers["Content-Type"] = "application/json";
            opts.body = JSON.stringify(body);
        }
        return fetch(API + path, opts).then(function (res) {
            return res.json().catch(function () { return {}; }).then(function (data) {
                if (!res.ok) throw new Error(data.error || ("Request failed (" + res.status + ")"));
                return data;
            });
        }, function () {
            throw new Error("Can't reach the add-on service on port " + PORT +
                ". Check it's running: systemctl status qbt-samba");
        });
    }

    function qbtGet(path) {
        return fetch("api/v2/" + path, { credentials: "same-origin" }).then(function (res) {
            if (!res.ok) throw new Error(res.statusText);
            return res.json();
        });
    }

    function qbtPrefs(prefs) {
        return fetch("api/v2/app/setPreferences", {
            method: "POST",
            credentials: "same-origin",
            headers: { "Content-Type": "application/x-www-form-urlencoded" },
            body: new URLSearchParams({ json: JSON.stringify(prefs) }).toString()
        }).then(function (res) { if (!res.ok) throw new Error(res.statusText || "qBittorrent refused the change"); });
    }

    function banner(message, kind) {
        var b = $("banner");
        if (!message) { b.hidden = true; return; }
        b.textContent = message;
        b.className = "banner" + (kind ? " " + kind : "");
        b.hidden = false;
    }

    function result(message, ok) {
        var r = $("formResult");
        if (!message) { r.hidden = true; return; }
        r.textContent = message;
        r.className = "result " + (ok ? "ok" : "bad");
        r.hidden = false;
    }

    function busy(button, on, label) {
        if (on) { button.dataset.label = button.textContent; button.textContent = label; button.disabled = true; }
        else { button.textContent = button.dataset.label || button.textContent; button.disabled = false; }
    }

    function size(n) {
        if (n == null) return "-";
        var units = ["B", "KB", "MB", "GB", "TB"], i = 0;
        while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
        return n.toFixed(i ? 1 : 0) + " " + units[i];
    }

    // ---- status --------------------------------------------------------------

    var LABELS = {
        connected: ["Connected", "status on"],
        connecting: ["Connecting...", "status wait"],
        disconnected: ["Off", "status off"],
        error: ["Error", "status bad"]
    };

    function render(s) {
        current = s;
        var l = LABELS[s.state] || LABELS.disconnected;
        $("stateBadge").textContent = l[0];
        $("stateBadge").className = l[1];
        $("statLocation").textContent = s.location || "-";
        $("statIp").textContent = s.vpn_ip || "-";
        if (!s.vpn_ip) $("statPublic").textContent = "-";
        $("statTraffic").textContent = s.vpn_ip
            ? "down " + size(s.traffic.received) + ", up " + size(s.traffic.sent) : "-";
        var err = $("stateError");
        err.textContent = s.error || "";
        err.hidden = !s.error;

        var on = s.settings.enabled;
        $("connectBtn").hidden = on;
        $("disconnectBtn").hidden = !on;
        $("checkIpBtn").hidden = s.state !== "connected";

        var problems = [];
        if (!s.checks.openvpn) problems.push("OpenVPN isn't installed in this container. Run update.sh to install it.");
        if (!s.checks.tun) problems.push("This container has no TUN device, so the VPN can't start. On the Proxmox host, add /dev/net/tun to the container (README, 'VPN') and restart it.");
        if (problems.length) banner(problems.join(" "));
        else if ($("banner").className === "banner") banner(null);

        // Location list and saved account (don't overwrite what's being typed).
        var sel = $("configSelect");
        var files = s.configs.map(function (c) { return c.file; }).join("\n");
        if (sel.dataset.files !== files) {
            sel.dataset.files = files;
            sel.replaceChildren();
            sel.appendChild(new Option(s.configs.length ? "Choose a location" : "Upload config files first", ""));
            s.configs.forEach(function (c) { sel.appendChild(new Option(c.name, c.file)); });
            sel.value = s.settings.config || "";
        }
        if (!form.dataset.loaded) {
            form.dataset.loaded = "1";
            sel.value = s.settings.config || "";
            form.elements.username.value = s.settings.username || "";
        }
        $("passwordHint").textContent = s.settings.has_password
            ? "Saved. Leave blank to keep it." : "Your TunnelBear account password.";

        var kill = $("killToggle");
        kill.checked = s.settings.killswitch;
        kill.disabled = !s.checks.killswitch_possible;
        if (!s.checks.killswitch_possible) {
            $("killHint").textContent = "Not available: qBittorrent runs as root here. Use 'Bind qBittorrent to the VPN' instead.";
        }
        schedule(s.state === "connecting" ? 3000 : 15000);
    }

    function load() {
        return api("GET", "/vpn").then(render).catch(function (e) { banner(e.message); schedule(15000); });
    }

    function schedule(ms) {
        clearTimeout(pollTimer);
        pollTimer = setTimeout(load, ms);
    }

    function loadBinding() {
        return qbtGet("app/preferences").then(function (p) {
            var bound = p.current_network_interface || "";
            var t = $("bindToggle");
            t.checked = bound === "qbtvpn";
            t.dataset.other = bound && bound !== "qbtvpn" ? bound : "";
        }).catch(function () { /* older qBittorrent: leave unchecked */ });
    }

    // ---- actions -------------------------------------------------------------

    $("connectBtn").addEventListener("click", function () {
        var b = $("connectBtn");
        result(null);
        busy(b, true, "Connecting...");
        api("POST", "/vpn/connect").then(render)
            .catch(function (e) { banner(e.message); })
            .then(function () { busy(b, false); });
    });

    $("disconnectBtn").addEventListener("click", function () {
        var b = $("disconnectBtn");
        busy(b, true, "Disconnecting...");
        api("POST", "/vpn/disconnect").then(function (s) {
            render(s);
            if (s.settings.killswitch || $("bindToggle").checked) {
                banner("VPN is off. Leak protection is on, so qBittorrent won't transfer anything until you connect again.", "info");
            }
        }).catch(function (e) { banner(e.message); })
            .then(function () { busy(b, false); });
    });

    $("checkIpBtn").addEventListener("click", function () {
        var b = $("checkIpBtn");
        busy(b, true, "Checking...");
        api("POST", "/vpn/check-ip").then(function (r) { $("statPublic").textContent = r.ip || "-"; })
            .catch(function (e) { banner(e.message); })
            .then(function () { busy(b, false); });
    });

    $("configFile").addEventListener("change", function () {
        var input = $("configFile");
        var file = input.files[0];
        if (!file) return;
        result(null);
        var reader = new FileReader();
        reader.onload = function () {
            var content = String(reader.result).split(",")[1] || "";
            result("Uploading " + file.name + "...", true);
            api("POST", "/vpn/upload", { filename: file.name, content: content }).then(function (r) {
                var msg = "Added " + r.configs.length + " location" + (r.configs.length === 1 ? "" : "s") + ".";
                if (r.warnings.length) msg += " " + r.warnings.join(" ");
                result(msg, !r.warnings.length);
                input.value = "";
                return load();
            }).catch(function (e) { result(e.message, false); });
        };
        reader.onerror = function () { result("Couldn't read that file.", false); };
        reader.readAsDataURL(file);
    });

    form.addEventListener("submit", function (e) {
        e.preventDefault();
        var b = $("saveBtn");
        var data = { config: form.elements.config.value, username: form.elements.username.value.trim() };
        if (form.elements.password.value) data.password = form.elements.password.value;
        result(null);
        busy(b, true, "Saving...");
        api("PUT", "/vpn", data).then(function (s) {
            form.elements.password.value = "";
            result(s.settings.enabled ? "Saved. Reconnecting with the new settings." : "Saved. Click Connect to start the VPN.", true);
            render(s);
        }).catch(function (err) { result(err.message, false); })
            .then(function () { busy(b, false); });
    });

    $("bindToggle").addEventListener("change", function () {
        var t = $("bindToggle");
        var on = t.checked;
        t.disabled = true;
        qbtPrefs({ current_network_interface: on ? "qbtvpn" : "", current_interface_address: "" })
            .then(function () {
                banner(on ? "qBittorrent now only uses the VPN (interface qbtvpn)." : "qBittorrent can use any network again.", "info");
            })
            .catch(function (e) { t.checked = !on; banner("Couldn't change qBittorrent's network interface: " + e.message); })
            .then(function () { t.disabled = false; });
    });

    $("killToggle").addEventListener("change", function () {
        var t = $("killToggle");
        var on = t.checked;
        t.disabled = true;
        api("PUT", "/vpn", { killswitch: on }).then(function (s) {
            render(s);
            banner(on ? "Kill switch on: qBittorrent can only reach the internet through the VPN." : "Kill switch off.", "info");
        }).catch(function (e) { t.checked = !on; banner(e.message); })
            .then(function () { t.disabled = !current || !current.checks.killswitch_possible; });
    });

    load();
    loadBinding();
})();
