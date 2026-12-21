# Running Imaging QC inside the hospital network only

Imaging QC is designed to work with **no connection outside the hospital network**: no internet, no vendor
link, no cloud sign-in, no licence server, no telemetry, no automatic updates. This page is the setup to give
to IT. The app's own page **Support & self-test > Network** lists the exact connections for your configuration.

## 1. Connections the app needs

| Direction | Purpose | From | To | Port |
|---|---|---|---|---|
| Inbound | Staff browsers | Hospital workstations, or the reverse proxy | QC server | TCP 443 (or 8000 behind a proxy) |
| Inbound | QC images | PACS router only | QC server | TCP 11112 (DICOM, optionally TLS) |
| Outbound (optional) | E-mail notices | QC server | Internal SMTP relay only | TCP 25/587 |
| Outbound (optional) | Sign-in | QC server | On-prem domain controllers | TCP 636 (LDAPS) |
| Outbound (optional) | Clock | QC server | Hospital NTP server | UDP 123 |
| Outbound (optional) | Self-test PACS echo | QC server | PACS | TCP 104 (or PACS port) |
| **Everything else** | | | | **Block, both directions** |

There is no outbound connection to the internet in any feature. If the firewall log ever shows the QC server
trying to reach an outside address, treat it as a security incident.

## 2. Server firewall (default deny)

### Linux (nftables)

```
# /etc/nftables.d/imaging-qc.nft  -- replace the addresses with yours
define STAFF_NETS   = { 10.0.0.0/8 }
define PACS_ROUTER  = 10.20.1.15
define SMTP_RELAY   = 10.20.2.25
define DCS          = { 10.20.3.10, 10.20.3.11 }
define NTP          = 10.20.3.5
define ADMIN_HOSTS  = { 10.20.9.0/24 }

table inet imagingqc {
  chain input {
    type filter hook input priority 0; policy drop;
    iif lo accept
    ct state established,related accept
    ip saddr $STAFF_NETS  tcp dport 443   accept
    ip saddr $PACS_ROUTER tcp dport 11112 accept
    ip saddr $ADMIN_HOSTS tcp dport 22    accept
  }
  chain output {
    type filter hook output priority 0; policy drop;
    oif lo accept
    ct state established,related accept
    ip daddr $SMTP_RELAY tcp dport { 25, 587 } accept
    ip daddr $DCS        tcp dport 636         accept
    ip daddr $NTP        udp dport 123         accept
    ip daddr $PACS_ROUTER tcp dport 104        accept
    udp dport 53 ip daddr { 10.20.3.10, 10.20.3.11 } accept   # internal DNS only, if names are used
    log prefix "imagingqc-blocked-out " drop
  }
}
```

### Windows Server (PowerShell, run as administrator)

```
Set-NetFirewallProfile -All -DefaultInboundAction Block -DefaultOutboundAction Block
New-NetFirewallRule -DisplayName "QC web"   -Direction Inbound  -Protocol TCP -LocalPort 443   -RemoteAddress 10.0.0.0/8  -Action Allow
New-NetFirewallRule -DisplayName "QC DICOM" -Direction Inbound  -Protocol TCP -LocalPort 11112 -RemoteAddress 10.20.1.15  -Action Allow
New-NetFirewallRule -DisplayName "QC SMTP"  -Direction Outbound -Protocol TCP -RemotePort 587  -RemoteAddress 10.20.2.25  -Action Allow
New-NetFirewallRule -DisplayName "QC LDAPS" -Direction Outbound -Protocol TCP -RemotePort 636  -RemoteAddress 10.20.3.10,10.20.3.11 -Action Allow
New-NetFirewallRule -DisplayName "QC NTP"   -Direction Outbound -Protocol UDP -RemotePort 123  -RemoteAddress 10.20.3.5   -Action Allow
```

Add the same rules on the network firewall in front of the server's VLAN, so a mistake on the server alone
cannot open a path.

### Docker

Publish ports on the server's internal address only (`"10.20.30.50:443:8000"`, not `"8000:8000"`). Docker
writes its own iptables rules, so put the outbound block on the host (`DOCKER-USER` chain) or the network
firewall:

```
iptables -I DOCKER-USER -s 172.16.0.0/12 -d 10.20.2.25 -p tcp --dport 587 -j ACCEPT
iptables -A DOCKER-USER -s 172.16.0.0/12 -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
iptables -A DOCKER-USER -s 172.16.0.0/12 -j DROP
```

## 3. Check that it is closed

Run on the QC server after the rules are in place. Each outside test should time out.

```
curl -m 5 https://example.com          # expect: timeout / failure
nc -vz -w 5 8.8.8.8 53                  # expect: timeout
python -m qcapp selftest                # expect: receiver, database, relay OK
```

The app also refuses to load anything from outside: its pages are served with
`Content-Security-Policy: default-src 'self'`, and all scripts, fonts and charts are bundled.

## 4. Getting help without opening a connection

1. **Self-test** (Support & self-test > Run self-test, or `python -m qcapp selftest`): checks the DICOM port,
   PACS link, database, disk, mail relay, certificates and clock, and says what to do.
2. **Diagnostic bundle** (Support & self-test > Preview contents > Download, or `python -m qcapp diagnostics`):
   a .zip with the self-test, recent errors, the log and the configuration with passwords removed. It never
   contains images or patient identifiers; host names, IPs and e-mails are masked by default. An admin
   previews it, downloads it, and sends it by the hospital's approved route.
3. **Offline updates**: signed packages copied in by IT and checked against the publisher's public key
   before anything is installed (`python -m qcapp update verify|apply|rollback`). The app never downloads.

## 5. Patient data stays out

QC studies should only ever contain phantoms. Every incoming image is checked; if the patient name or ID
does not look like a phantom registration, the identifiers are removed before the image is stored
(`privacy.on_patient_data: strip`), or the series is held for review (`quarantine`) or not stored at all
(`reject`). Each event is recorded in the audit trail without the identifiers. Ask PACS administrators to
route only QC studies (for example by a "QC" or "PHANTOM" patient name, or by station and study description).
