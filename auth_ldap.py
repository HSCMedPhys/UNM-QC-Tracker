"""On-premises single sign-on against Active Directory / LDAP (no cloud identity provider).

Config (web.ldap):
  enabled: true
  url: ldaps://dc1.hospital.local          # ldaps:// (636) or ldap:// with start_tls: true
  ca_file: /app/certs/hospital-ca.pem      # CA that signed the domain controller certificate
  bind_format: "{username}@hospital.local"  # or "HOSPITAL\\{username}"
  base_dn: "DC=hospital,DC=local"
  user_filter: "(sAMAccountName={username})"
  group_roles:                              # AD group (CN or full DN) -> app role; highest role wins
    QC-Admins: admin
    Radiology-Physicists: physicist
    Radiologists: physician
    Radiology-Techs: tech
  default_role: viewer                      # role if no group matches; leave empty to refuse login
  site_attribute: physicalDeliveryOfficeName  # optional: user's default site

Users log in with their normal Windows password. The password is checked by the domain controller
and is never stored here. Local accounts keep working (use one as a break-glass administrator).
"""
from __future__ import annotations

import logging
import ssl

from .security import ROLES

log = logging.getLogger("qcapp.ldap")


class LdapResult(dict):
    """username, full_name, email, role, site"""


def _rank(role: str) -> int:
    return ROLES.index(role) if role in ROLES else -1


def role_for_groups(groups: list[str], mapping: dict, default: str | None) -> str | None:
    best = None
    for g in groups:
        cn = g.split(",")[0].split("=", 1)[-1] if "=" in g else g
        for key, role in (mapping or {}).items():
            if key.lower() in (g.lower(), cn.lower()) and (best is None or _rank(role) > _rank(best)):
                best = role
    return best or (default or None)


def authenticate(conf: dict, username: str, password: str) -> LdapResult | None:
    """Bind as the user; return their details and mapped role, or None if refused."""
    if not password or not username:
        return None  # an empty password would be an anonymous bind on many servers
    from ldap3 import ALL_ATTRIBUTES, SUBTREE, Connection, Server, Tls
    from ldap3.utils.conv import escape_filter_chars

    tls = None
    if conf.get("url", "").startswith("ldaps") or conf.get("start_tls"):
        tls = Tls(validate=ssl.CERT_REQUIRED, ca_certs_file=conf.get("ca_file"))
    server = Server(conf["url"], use_ssl=conf["url"].startswith("ldaps"), tls=tls,
                    connect_timeout=int(conf.get("timeout", 10)))
    user_dn = conf.get("bind_format", "{username}").format(username=username)
    try:
        conn = Connection(server, user=user_dn, password=password, auto_bind=False,
                          receive_timeout=int(conf.get("timeout", 10)))
        if conf.get("start_tls"):
            conn.open()
            conn.start_tls()
        if not conn.bind():
            return None
        flt = conf.get("user_filter", "(sAMAccountName={username})").format(username=escape_filter_chars(username))
        attrs = ["displayName", "mail", "memberOf", conf.get("site_attribute") or "cn"]
        conn.search(conf["base_dn"], flt, SUBTREE, attributes=attrs if attrs else ALL_ATTRIBUTES)
        if not conn.entries:
            return None
        e = conn.entries[0]
        groups = [str(g) for g in (e.memberOf.values if "memberOf" in e else [])]
        role = role_for_groups(groups, conf.get("group_roles") or {}, conf.get("default_role"))
        if not role:
            log.warning("LDAP user %s has no mapped group", username)
            return None
        site_attr = conf.get("site_attribute")
        return LdapResult(username=username.lower(), full_name=str(e.displayName) if "displayName" in e else "",
                          email=str(e.mail) if "mail" in e else None, role=role,
                          site=str(e[site_attr]) if site_attr and site_attr in e else None)
    except Exception:
        log.exception("LDAP authentication error")
        return None
    finally:
        try:
            conn.unbind()
        except Exception:
            pass
