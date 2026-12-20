---
name: fix-wifi
description: Diagnose and repair a broken internet connection step by step, explaining what was wrong.
triggers: ["fix my wifi", "fix the wifi", "internet is not working", "no internet", "wifi is broken", "fix my internet"]
tools: [run_command, system_health, web_search]
---
Work through this ladder and STOP as soon as the connection works. Explain the cause in plain words at the end.
All run_command calls below are read-only unless noted; the fixing commands need the user's confirmation.

1. Check the link: run_command("nmcli -t -f DEVICE,TYPE,STATE,CONNECTION device"). If the wifi device is "unavailable" check run_command("rfkill list") - if soft-blocked, run_command("rfkill unblock wifi").
2. If wifi is disconnected: run_command("nmcli radio wifi") - if "disabled", run_command("nmcli radio wifi on"). Then run_command("nmcli -t -f SSID,SIGNAL,SECURITY device wifi list --rescan yes") and reconnect to the known network with the strongest signal: run_command("nmcli connection up <name>").
3. Check the gateway: run_command("ip route show default") then run_command("ping -c 2 -W 2 <gateway>"). If the gateway doesn't answer, the problem is the router or the wifi link - suggest restarting the router.
4. Check the internet: run_command("ping -c 2 -W 2 1.1.1.1"). If this fails but the gateway works, the ISP or router WAN is down.
5. Check DNS: run_command("resolvectl query archlinux.org") or run_command("getent hosts archlinux.org"). If IP pings work but names fail, it's DNS: offer to restart the resolver with run_command("systemctl restart systemd-resolved") (needs confirmation) or to set 1.1.1.1 on the connection.
6. Still broken: offer to restart NetworkManager with run_command("systemctl restart NetworkManager") (needs confirmation) and re-test step 4.
7. Captive portal: if pings work but websites don't load, tell the user to open http://neverssl.com to trigger the login page.
Summarise: what was wrong, what you changed, and whether it works now.
