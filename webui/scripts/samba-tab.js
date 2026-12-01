// qbt-samba: adds "Samba Shares..." and "VPN..." to the stock qBittorrent
// WebUI (Tools menu and toolbar). Loaded from private/index.html.
(function () {
    "use strict";

    var PAGES = [
        { key: "samba", id: "sambaSharesPage", title: "Samba Shares", url: "samba.html",
          icon: "images/samba-share.svg", link: "sambaSharesLink", button: "sambaSharesButton", width: 760, height: 620 },
        { key: "vpn", id: "qbtVpnPage", title: "VPN", url: "vpn.html",
          icon: "images/vpn-shield.svg", link: "qbtVpnLink", button: "qbtVpnButton", width: 720, height: 680 }
    ];

    function opener(page) {
        return function (e) {
            if (e) { e.preventDefault(); e.stopPropagation(); }
            if (typeof MochaUI === "undefined" || !MochaUI.Window) {
                window.open(page.url, "_blank");
                return;
            }
            if (document.getElementById(page.id)) {
                if (MochaUI.focusWindow) MochaUI.focusWindow(document.getElementById(page.id));
                return;
            }
            new MochaUI.Window({
                id: page.id,
                title: page.title,
                loadMethod: "iframe",
                contentURL: page.url,
                addClass: "windowFrame",
                scrollbars: true,
                maximizable: false,
                closable: true,
                paddingVertical: 0,
                paddingHorizontal: 0,
                width: Math.min(page.width, window.innerWidth - 40),
                height: Math.min(page.height, window.innerHeight - 80)
            });
        };
    }

    function icon(page, size, cls) {
        var img = document.createElement("img");
        img.src = page.icon;
        img.width = size; img.height = size; img.className = cls; img.alt = page.title;
        return img;
    }

    function inject() {
        var prefs = document.getElementById("preferencesLink");
        var btn = document.getElementById("preferencesButton");
        // Insert in reverse so the menu reads Samba Shares, then VPN.
        PAGES.slice().reverse().forEach(function (page) {
            var open = opener(page);
            if (!document.getElementById(page.link) && prefs && prefs.parentNode && prefs.parentNode.parentNode) {
                var li = document.createElement("li");
                var a = document.createElement("a");
                a.id = page.link;
                a.href = "#";
                a.appendChild(icon(page, 16, "MyMenuIcon"));
                a.appendChild(document.createTextNode(page.title + "..."));
                a.addEventListener("click", open);
                li.appendChild(a);
                prefs.parentNode.parentNode.insertBefore(li, prefs.parentNode.nextSibling);
            }
            if (!document.getElementById(page.button) && btn && btn.parentNode) {
                var b = document.createElement("a");
                b.id = page.button;
                b.href = "#";
                b.title = page.title;
                var img = icon(page, 24, "mochaToolButton");
                img.title = page.title;
                b.appendChild(img);
                b.addEventListener("click", open);
                btn.parentNode.insertBefore(b, btn.nextSibling);
            }
        });
    }

    window.qbtSambaOpen = opener(PAGES[0]);
    window.qbtVpnOpen = opener(PAGES[1]);
    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", inject);
    } else {
        inject();
    }
    // The stock UI can rebuild the toolbar late; try again once it's settled.
    window.addEventListener("load", function () { setTimeout(inject, 500); });
})();
