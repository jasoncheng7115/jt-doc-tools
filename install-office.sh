#!/usr/bin/env bash
# Install a web Office server (Collabora Online "COOL", OxOffice Online "OxOOL" or Nextcloud Office
# Document Server "NCODS", built from Euro-Office DocumentServer) for the jt-doc-tools Office Editor,
# on a separate Linux host.
#
#   curl -fsSL https://cdn.jsdelivr.net/gh/jasoncheng7115/jt-doc-tools@main/install-office.sh \
#     | sudo bash -s -- --kind cool --jtdt https://doc.example.com
#
# Options:
#   --kind cool|oxool|ncods  which server to install (required); ncods runs in Docker
#   --jtdt URL               the jt-doc-tools address this server must call back to (required);
#                            only this host is allowed to serve documents to the editor
#   --server-name NAME       public host name of this server behind your reverse proxy (optional;
#                            for ncods it fixes the editor addresses to https://NAME)
#   --ca FILE                extra CA certificate (PEM) to trust, when jt-doc-tools uses an internal CA
#   --no-cjk-fonts           do not install Noto CJK fonts (COOL only; OxOOL bundles its own)
#   --dry-run                print what would be done, change nothing
#
# Supported: Ubuntu 24.04 (all three), Ubuntu 22.04 / Debian 12 (COOL only). OSSII publishes OxOOL v5
# only for Ubuntu 24.04 (and EL8 rpm, not handled here).
#
# The server listens on plain HTTP port 9980 with TLS terminated by your reverse proxy
# (browsers refuse an http editor inside an https page). See the summary at the end.
set -euo pipefail

KIND=""
JTDT=""
SERVER_NAME=""
CA_FILE=""
CJK=1
DRY=0

die()  { echo "ERROR: $*" >&2; exit 1; }
info() { echo "==> $*"; }
run()  { if [ "${DRY}" = 1 ]; then echo "[dry-run] $*"; else "$@"; fi; }
# apt prints hundreds of lines, and vendor package scripts print messages that look like errors on a fresh
# install (OxOOL's preinst: "Failed to stop oxool.service: Unit oxool.service not loaded"). Keep that in a
# log; on failure show the end of it so the cause is still on screen.
LOG=/var/log/jtdt-install-office.log
quiet() {
  if [ "${DRY}" = 1 ]; then echo "[dry-run] $*"; return 0; fi
  echo "--- $(date '+%F %T') $*" >> "${LOG}"
  if ! "$@" >> "${LOG}" 2>&1; then
    echo "ERROR: $* failed; the last lines of ${LOG}:" >&2
    tail -n 40 "${LOG}" >&2
    exit 1
  fi
}

while [ $# -gt 0 ]; do
  case "$1" in
    --kind) KIND="${2:-}"; shift 2 ;;
    --jtdt) JTDT="${2:-}"; shift 2 ;;
    --server-name) SERVER_NAME="${2:-}"; shift 2 ;;
    --ca) CA_FILE="${2:-}"; shift 2 ;;
    --no-cjk-fonts) CJK=0; shift ;;
    --dry-run) DRY=1; shift ;;
    -h|--help) sed -n '2,24p' "$0" 2>/dev/null || true; exit 0 ;;
    *) die "unknown option: $1" ;;
  esac
done

case "${KIND}" in cool|oxool|ncods) ;; *) die "--kind must be cool, oxool or ncods" ;; esac
[ -n "${JTDT}" ] || die "--jtdt https://<your jt-doc-tools address> is required"

# --jtdt: scheme://host[:port] only, no credentials / path / spaces (it goes into the server config)
JTDT="${JTDT%/}"
case "${JTDT}" in
  https://*|http://*) ;;
  *) die "--jtdt must start with https:// (or http:// for a LAN test)" ;;
esac
HOSTPORT="${JTDT#*://}"
case "${HOSTPORT}" in */*|*@*|*" "*|"") die "--jtdt must be only scheme://host[:port], e.g. https://doc.example.com" ;; esac
printf '%s' "${HOSTPORT}" | grep -Eq '^[A-Za-z0-9.-]+(:[0-9]{1,5})?$' || die "--jtdt has an invalid host name: ${HOSTPORT}"
SCHEME="${JTDT%%://*}"
case "${HOSTPORT}" in
  *:*) WOPI_HOST="${JTDT}" ;;
  *) if [ "${SCHEME}" = https ]; then WOPI_HOST="${JTDT}:443"; else WOPI_HOST="${JTDT}:80"; fi ;;
esac
if [ -n "${SERVER_NAME}" ]; then
  printf '%s' "${SERVER_NAME}" | grep -Eq '^[A-Za-z0-9.-]+$' || die "--server-name has an invalid host name"
fi
if [ -n "${CA_FILE}" ]; then
  [ -r "${CA_FILE}" ] || die "--ca file not readable: ${CA_FILE}"
  grep -q 'BEGIN CERTIFICATE' "${CA_FILE}" || die "--ca must be a PEM certificate"
fi

[ "$(id -u)" = 0 ] || [ "${DRY}" = 1 ] || die "run as root (sudo)"
# OxOOL shares the oxofficelib-* / oxoffice-ure packages with the OxOffice desktop suite (which
# jt-doc-tools' own installer puts on its host). The desktop suite upgrades that shared core to a
# version OxOOL v5 was not built for, and OxOOL then crashes on every spreadsheet while text
# documents still open fine. So OxOOL needs a host without the desktop suite.
if [ "${KIND}" = oxool ]; then
  desk="$(dpkg-query -W -f='${Package} ${Status}\n' 'oxoffice-writer' 'oxoffice-calc' 'oxoffice-impress' 2>/dev/null \
          | awk '/install ok installed/ {print $1}' | tr '\n' ' ' || true)"
  core="$(dpkg-query -W -f='${Version}' oxofficelib-core 2>/dev/null || true)"
  if [ -n "${desk}" ] || [ "${core%%.*}" -ge 11 ] 2>/dev/null; then
    die "the OxOffice desktop suite is installed here (${desk:-oxofficelib-core ${core}}); OxOOL cannot share a host with it (spreadsheets crash). Use a separate host, or remove all oxoffice* packages first."
  fi
fi
[ -r /etc/os-release ] || die "cannot read /etc/os-release"
# shellcheck disable=SC1091
. /etc/os-release
OS="${ID:-}-${VERSION_ID:-}"
case "${KIND}:${OS}" in
  cool:ubuntu-24.04|cool:ubuntu-22.04|cool:debian-12|oxool:ubuntu-24.04|ncods:ubuntu-24.04) ;;
  *) die "${KIND} is not supported on ${PRETTY_NAME:-${OS}} by this script (see the header for supported systems)" ;;
esac
[ "$(dpkg --print-architecture 2>/dev/null || echo unknown)" = amd64 ] || die "only amd64 (x86_64) is supported"

info "checking network"
for u in https://pkgs.collaboraoffice.com https://www.oxoffice.com.tw https://ghcr.io; do
  if [ "${KIND}" = cool ] && [ "${u}" != https://pkgs.collaboraoffice.com ]; then continue; fi
  if [ "${KIND}" = oxool ] && [ "${u}" != https://www.oxoffice.com.tw ]; then continue; fi
  if [ "${KIND}" = ncods ] && [ "${u}" != https://ghcr.io ]; then continue; fi
  # any HTTP answer (even 403) means the host is reachable; 000 = no connection. Quiet on purpose:
  # a "curl: (22) ... 403" line here made the install look broken.
  code=$(curl -sL -o /dev/null --max-time 15 -w '%{http_code}' "${u}/" 2>/dev/null || true)
  case "${code}" in [2345]??) ;; *) die "cannot reach ${u} (check the network / proxy)";; esac
done

export DEBIAN_FRONTEND=noninteractive

# ---------------------------------------------------------------------------------------------
# NCODS (Euro-Office DocumentServer) in Docker. Layout under /opt/ncods (root only):
#   compose.yaml, config/local-production-linux.json (our settings, read after the image's own
#   local.json, which the entrypoint rewrites on every start), data/ (generated secrets and the
#   WOPI proof keys), lib/, logs/, and a named volume for the bundled PostgreSQL.
# ---------------------------------------------------------------------------------------------
# Pinned by digest, never "latest": a new image can change the WOPI behaviour this relies on.
NCODS_IMAGE="${NCODS_IMAGE:-ghcr.io/euro-office/documentserver:v9.3.8@sha256:0f19cb676d48f85b826e199ac9e773ea12130f7d32bfc9a45e86aea320441b8a}"
if [ "${KIND}" = ncods ]; then
  D=/opt/ncods
  info "updating the package lists (details: ${LOG})"
  quiet apt-get update -q
  info "installing Docker (Ubuntu packages)"
  quiet apt-get install -y -q curl ca-certificates python3 docker.io docker-compose-v2
  run systemctl enable --now docker
  run install -d -m 0750 "${D}" "${D}/config" "${D}/data" "${D}/lib" "${D}/logs"
  JTDT_NAME="${HOSTPORT%%:*}"
  NCODS_CFG=$(cat <<'PY'
import json, sys
jtdt_name, server_name = sys.argv[1], sys.argv[2]
cfg = {"services": {"CoAuthoring": {
    # WOPI host allow list: first match wins; only jt-doc-tools, everything else refused
    "ipfilter": {"rules": [{"address": jtdt_name, "allowed": True}, {"address": "*", "allowed": False}],
                 "useforrequest": False, "errorcode": 403},
    "request-filtering-agent": {"allowPrivateIPAddress": False, "allowMetaIPAddress": False}}}}
if server_name:
    cfg["wopi"] = {"host": "https://" + server_name}
print(json.dumps(cfg, indent=2))
PY
)
  CA_MOUNT=""
  CA_ENV=""
  if [ -n "${CA_FILE}" ]; then
    run install -m 0644 "${CA_FILE}" "${D}/config/wopi-ca.pem"
    CA_MOUNT="      - ./config/wopi-ca.pem:/etc/ssl/ncods/wopi-ca.pem:ro"
    CA_ENV="      NODE_EXTRA_CA_CERTS: /etc/ssl/ncods/wopi-ca.pem"
  fi
  if [ "${DRY}" = 1 ]; then
    echo "[dry-run] write ${D}/config/local-production-linux.json: ipfilter allows only ${JTDT_NAME}${SERVER_NAME:+, wopi.host https://${SERVER_NAME}}"
    echo "[dry-run] write ${D}/compose.yaml: ${NCODS_IMAGE}, port 9980 -> 80"
  else
    if [ -f "${D}/compose.yaml" ]; then cp -p "${D}/compose.yaml" "${D}/compose.yaml.bak-$(date +%Y%m%d-%H%M%S)"; fi
    python3 -c "${NCODS_CFG}" "${JTDT_NAME}" "${SERVER_NAME}" > "${D}/config/local-production-linux.json"
    {
      echo "name: ncods"
      echo "services:"
      echo "  ncods:"
      echo "    image: ${NCODS_IMAGE}"
      echo "    container_name: ncods"
      echo "    restart: unless-stopped"
      echo "    ports:"
      echo "      - \"9980:80\""
      echo "    environment:"
      echo "      WOPI_ENABLED: \"true\""
      echo "      JWT_ENABLED: \"true\""
      echo "      ADMINPANEL_ENABLED: \"false\""
      echo "      EXAMPLE_ENABLED: \"false\""
      echo "      METRICS_ENABLED: \"false\""
      echo "      ALLOW_PRIVATE_IP_ADDRESS: \"false\""
      echo "      ALLOW_META_IP_ADDRESS: \"false\""
      echo "      USE_UNAUTHORIZED_STORAGE: \"false\""
      if [ -n "${CA_ENV}" ]; then echo "${CA_ENV}"; fi
      echo "    volumes:"
      echo "      - ./config/local-production-linux.json:/etc/euro-office/documentserver/local-production-linux.json:ro"
      echo "      - ./data:/var/www/euro-office/Data"
      echo "      - ./lib:/var/lib/euro-office/documentserver"
      echo "      - ./logs:/var/log/euro-office/documentserver"
      echo "      - pgdata:/var/lib/postgresql"
      if [ -n "${CA_MOUNT}" ]; then echo "${CA_MOUNT}"; fi
      echo "    logging:"
      echo "      driver: json-file"
      echo "      options: { max-size: \"10m\", max-file: \"5\" }"
      echo "volumes:"
      echo "  pgdata:"
    } > "${D}/compose.yaml"
    # the services inside the container run as their own user: the settings file (no secrets in it)
    # must be readable by everyone, or they exit with EACCES
    chmod 0640 "${D}/compose.yaml"
    chmod 0644 "${D}/config/local-production-linux.json"
  fi
  info "pulling ${NCODS_IMAGE%%@*} (several GB, can take a while)"
  run docker compose -f "${D}/compose.yaml" pull -q
  # logs/ and lib/ are mounted over directories that already have content in the image (log
  # subdirectories that supervisord needs, App_Data): copy it out the first time, or the services
  # do not start ("directory ... adminpanel/out.log does not exist").
  for pair in "logs:/var/log/euro-office/documentserver" "lib:/var/lib/euro-office/documentserver"; do
    sub="${pair%%:*}"; src="${pair#*:}"
    if [ -z "$(ls -A "${D}/${sub}" 2>/dev/null)" ]; then
      run docker run --rm --entrypoint sh -v "${D}/${sub}:/seed" "${NCODS_IMAGE}" -c "cp -a ${src}/. /seed/"
    fi
  done
  info "starting NCODS (the first start takes about 3 minutes)"
  run docker compose -f "${D}/compose.yaml" up -d
  if [ "${DRY}" = 0 ]; then
    ok=0
    for _ in $(seq 1 120); do
      if [ "$(curl -fsS --max-time 3 http://127.0.0.1:9980/healthcheck 2>/dev/null)" = true ] \
         && curl -fsS -o /dev/null --max-time 5 http://127.0.0.1:9980/hosting/discovery 2>/dev/null; then ok=1; break; fi
      sleep 3
    done
    [ "${ok}" = 1 ] || die "NCODS did not answer on http://127.0.0.1:9980/hosting/discovery within 6 minutes (docker logs ncods)"
  fi
  IPS="$(hostname -I 2>/dev/null | tr ' ' '\n' | grep -E '^[0-9]+\.' | tr '\n' ' ' || true)"
  cat <<SUMMARY

========================================================================
 NCODS is running in Docker and listening on http://<this host>:9980
 Only ${JTDT_NAME} may serve documents to it (ipfilter in
 ${D}/config/local-production-linux.json; after editing: cd ${D} && docker compose restart).
 The admin panel and the example page are off. NCODS saves a document back
 to jt-doc-tools only after the last editor has closed it.

 Next steps
 1. Reverse proxy (HTTPS) in front of this host, e.g. nginx:
      location / {
          proxy_pass http://<this host>:9980;
          proxy_http_version 1.1;
          proxy_set_header Upgrade \$http_upgrade;
          proxy_set_header Connection "upgrade";
          proxy_set_header Host \$host;
          proxy_set_header X-Forwarded-Host \$host;
          proxy_set_header X-Forwarded-Proto https;
          proxy_read_timeout 36000s;
          client_max_body_size 210m;
      }
      # never reachable from outside (conversion needs no token in this version):
      location ~ ^/(cool|lool)/convert-to|^/(converter|coauthoring|docbuilder|admin|example|info|internal)(/|\$) { return 403; }
    Docker's published port bypasses ufw: allow port 9980 only from the proxy
    (iptables chain DOCKER-USER).
 2. In jt-doc-tools: Settings > Office Editor settings > Add server
      Type: ncods   URL: https://<the proxy name for this host>
      Allowed source IPs: the address jt-doc-tools sees for this server.
        This host's addresses: ${IPS:-unknown}
    Then press "Test connection" and "Save".
 Files: ${D} (compose.yaml, config/; data/ holds the generated secrets: keep it private)
========================================================================
SUMMARY
  exit 0
fi

info "updating the package lists (details: ${LOG})"
quiet apt-get update -q
quiet apt-get install -y -q curl ca-certificates python3
run install -d -m 0755 /etc/apt/keyrings

if [ "${KIND}" = cool ]; then
  SVC=coolwsd; CONF=/etc/coolwsd/coolwsd.xml; CFGTOOL=coolconfig
  info "adding the Collabora Online (CODE) repository"
  # The key URL in Collabora's docs redirects to a page that answers 500; pkgs.collaboraoffice.com is the real one.
  run curl -fsSL -o /etc/apt/keyrings/collaboraonline-release-keyring.gpg \
      https://pkgs.collaboraoffice.com/downloads/gpg/collaboraonline-release-keyring.gpg
  if [ "${DRY}" = 0 ]; then
    [ -s /etc/apt/keyrings/collaboraonline-release-keyring.gpg ] || die "the Collabora signing key download is empty"
    cat > /etc/apt/sources.list.d/collaboraonline.sources <<'EOF'
Types: deb
URIs: https://pkgs.collaboraoffice.com/repos/CollaboraOnline/CODE-deb
Suites: ./
Signed-By: /etc/apt/keyrings/collaboraonline-release-keyring.gpg
EOF
  fi
  quiet apt-get update -q
  PKGS="coolwsd code-brand"
  # CODE bundles no Chinese / Japanese fonts; documents would show empty boxes without them.
  if [ "${CJK}" = 1 ]; then PKGS="${PKGS} fonts-noto-cjk"; fi
  info "installing ${PKGS}"
  # shellcheck disable=SC2086
  quiet apt-get install -y -q ${PKGS}
else
  SVC=oxool; CONF=/etc/oxool/oxoolwsd.xml; CFGTOOL=oxoolconfig
  info "adding the OxOffice Online (OSSII) repository"
  # -L is required: the site redirects http to https, and without it the redirect page is saved instead.
  run curl -fsSL -o /etc/apt/keyrings/OSSII.asc https://www.oxoffice.com.tw/deb/OSSII.key
  if [ "${DRY}" = 0 ]; then
    grep -q 'BEGIN PGP PUBLIC KEY' /etc/apt/keyrings/OSSII.asc || die "the OSSII signing key download is not a key"
    echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/OSSII.asc] https://www.oxoffice.com.tw/deb/ubuntu/noble/oxool-community-v5/ noble main" \
      > /etc/apt/sources.list.d/oxool-community-v5-noble.list
  fi
  quiet apt-get update -q
  info "installing oxool (pulls in OxOffice; a few minutes)"
  quiet apt-get install -y -q oxool
fi

if [ -n "${CA_FILE}" ]; then
  info "trusting the extra CA ${CA_FILE}"
  run install -m 0644 "${CA_FILE}" /usr/local/share/ca-certificates/jtdt-office-extra-ca.crt
  run update-ca-certificates
fi

if [ "${DRY}" = 0 ]; then
  [ -f "${CONF}" ] || die "${CONF} not found after install"
  cp -p "${CONF}" "${CONF}.bak-$(date +%Y%m%d-%H%M%S)"
fi

info "configuring ${CONF}"
# TLS ends at the reverse proxy; the server verifies jt-doc-tools' certificate when it calls back.
run "${CFGTOOL}" set ssl.enable false
run "${CFGTOOL}" set ssl.termination true
if [ -n "${SERVER_NAME}" ]; then run "${CFGTOOL}" set server_name "${SERVER_NAME}"; fi

# Only jt-doc-tools may serve documents (alias_groups mode="groups" with one group); REST POST
# (convert-to and friends) only from localhost; the document engine may not fetch other hosts.
# Certificate verification on, using the system CA store.
PYEDIT=$(cat <<'PY'
import sys, xml.etree.ElementTree as ET
conf, wopi_host, kind = sys.argv[1], sys.argv[2], sys.argv[3]
tree = ET.parse(conf, parser=ET.XMLParser(target=ET.TreeBuilder(insert_comments=True)))   # keep the comments
root = tree.getroot()

def child(parent, tag):
    el = parent.find(tag)
    if el is None:
        el = ET.SubElement(parent, tag)
    return el

storage = child(root, "storage")
wopi = child(storage, "wopi")
for h in list(wopi.findall("host")):          # default "allow private ranges" entries
    wopi.remove(h)
ag = child(wopi, "alias_groups")
ag.set("mode", "groups")
for g in list(ag):
    ag.remove(g)
grp = ET.SubElement(ag, "group")
host = ET.SubElement(grp, "host", {"desc": "jt-doc-tools", "allow": "true"})
host.text = wopi_host
net = child(root, "net")
pa = child(net, "post_allow")
for h in list(pa):
    pa.remove(h)
ET.SubElement(pa, "host", {"desc": "localhost only"}).text = "::1"
ET.SubElement(pa, "host", {"desc": "localhost only"}).text = "127.0.0.1"
la = net.find("lok_allow")
if la is not None:
    for h in list(la):
        la.remove(h)
ssl = child(root, "ssl")
child(ssl, "ssl_verification").text = "true"
ca = "/etc/ssl/certs/ca-certificates.crt"
for parent in (ssl, child(storage, "ssl")):
    el = parent.find("ca_file_path")
    if el is not None:
        el.text = ca
tree.write(conf, encoding="UTF-8", xml_declaration=True)
print("alias_groups -> " + wopi_host)
PY
)
if [ "${DRY}" = 1 ]; then
  echo "[dry-run] edit ${CONF}: alias_groups mode=groups host=${WOPI_HOST}; post_allow localhost; lok_allow empty; ssl_verification true"
else
  python3 -c "${PYEDIT}" "${CONF}" "${WOPI_HOST}" "${KIND}"
fi

# Admin console: replace the default / empty password with a random one (printed below and also kept in a
# root-only file -- printing it only once at the end of a long install log was too easy to miss).
ADMIN_PW=""
ADMIN_OK=0
ADMIN_FILE="/root/${KIND}-admin-password.txt"
if [ "${DRY}" = 0 ]; then
  ADMIN_PW="$(head -c 18 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 20)"
  if printf 'admin\n%s\n%s\n' "${ADMIN_PW}" "${ADMIN_PW}" | "${CFGTOOL}" set-admin-password >/dev/null 2>&1; then
    ADMIN_OK=1
    # set-admin-password only writes the hashed secure_password; OxOOL ships a plaintext default
    # (admin / admin) in admin_console/password that keeps working until it is cleared.
    python3 - "${CONF}" <<'PY' || { ADMIN_OK=0; ADMIN_PW="(set, but the old plaintext password could not be cleared: check admin_console in ${CONF})"; }
import sys, xml.etree.ElementTree as ET
conf = sys.argv[1]
tree = ET.parse(conf, parser=ET.XMLParser(target=ET.TreeBuilder(insert_comments=True)))
ac = tree.getroot().find("admin_console")
sp = ac.find("secure_password") if ac is not None else None
if sp is None or not (sp.text or "").strip():
    sys.exit(1)
pw = ac.find("password")
if pw is not None:
    pw.text = ""
tree.write(conf, encoding="UTF-8", xml_declaration=True)
PY
  else
    ADMIN_PW="(could not set; run: sudo ${CFGTOOL} set-admin-password)"
  fi
  if [ "${ADMIN_OK}" = 1 ]; then
    # 0600 root:root from the start (umask in a subshell), never world-readable even for a moment
    if ( umask 077 && printf '%s admin console\nuser: admin\npassword: %s\n\nreset: sudo %s set-admin-password && sudo systemctl restart %s\n' \
          "${KIND}" "${ADMIN_PW}" "${CFGTOOL}" "${SVC}" > "${ADMIN_FILE}" ); then
      chmod 600 "${ADMIN_FILE}" 2>/dev/null || true
    else
      ADMIN_FILE=""
    fi
  else
    ADMIN_FILE=""
  fi
fi

# OxOOL: a "jtdt" integration theme. jt-doc-tools sends theme=jtdt when the server's theme field is set,
# and OxOOL (use_integration_theme, on by default) then loads browser/dist/jtdt/branding-*.css instead of the
# defaults. Each file imports the default one, so nothing else changes; desktop / tablet add a rule that keeps
# the other people's name labels visible while co-editing (OxOOL hides them after 3 seconds) and makes them
# larger (9px -> 13px). The directory is not part of the oxool package, so upgrades leave it alone.
THEME_DIR=/usr/share/oxool/browser/dist/jtdt
if [ "${KIND}" = oxool ]; then
  info "adding the jtdt theme (co-editing name labels stay visible): ${THEME_DIR}"
  if [ "${DRY}" = 1 ]; then
    echo "[dry-run] write ${THEME_DIR}/branding.css, branding-desktop.css, branding-tablet.css, branding-mobile.css"
  else
    LABEL_RULE='.leaflet-cursor-header{visibility:visible !important;height:auto !important;margin-top:-20px !important;padding:2px 6px !important;font-size:13px !important;line-height:16px !important;white-space:nowrap;border-radius:4px 4px 4px 0}'
    mkdir -p "${THEME_DIR}"
    for f in branding branding-desktop branding-tablet branding-mobile; do
      {
        echo "/* jt-doc-tools theme: the default ${f}.css, plus (desktop / tablet) co-editing name labels that stay visible */"
        echo "@import url(\"../${f}.css\");"
        case "${f}" in branding-desktop|branding-tablet) echo "${LABEL_RULE}" ;; esac
      } > "${THEME_DIR}/${f}.css"
    done
    chmod 755 "${THEME_DIR}"
    chmod 644 "${THEME_DIR}"/*.css
  fi
fi

if command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then
  info "restarting ${SVC}"
  run systemctl enable "${SVC}" >/dev/null 2>&1 || true
  run systemctl restart "${SVC}"
  if [ "${DRY}" = 0 ]; then
    # The service needs a few seconds after the restart before it listens on 9980: the first probes are
    # expected to fail, so keep curl quiet here (a customer reported the "Failed to connect" line as an
    # install error). A real failure still stops below with the journal hint.
    info "waiting for ${SVC} to answer on 127.0.0.1:9980"
    ok=0
    for _ in $(seq 1 60); do
      if curl -fsS -o /dev/null --max-time 3 http://127.0.0.1:9980/hosting/discovery 2>/dev/null; then ok=1; break; fi
      sleep 2
    done
    [ "${ok}" = 1 ] || die "${SVC} did not answer on http://127.0.0.1:9980/hosting/discovery within 2 minutes (journalctl -u ${SVC})"
  fi
else
  info "no systemd here: start ${SVC} yourself"
fi

THEME_HINT=""
[ "${KIND}" = oxool ] && THEME_HINT="
    Theme (optional): jtdt  -- keeps the other people's name labels visible while co-editing"
IPS="$(hostname -I 2>/dev/null | tr ' ' '\n' | grep -E '^[0-9]+\.' | tr '\n' ' ' || true)"
PATHS="/browser/, /hosting/, /cool/"
[ "${KIND}" = oxool ] && PATHS="/browser/, /hosting/, /oxool/, /lool/"
cat <<EOF

========================================================================
 ${KIND} is installed and listening on http://<this host>:9980
 Only ${WOPI_HOST} may serve documents to it.
 Admin console password (user "admin"): ${ADMIN_PW:-n/a}${ADMIN_FILE:+
   (also saved in ${ADMIN_FILE}, readable by root only; delete it once recorded)}
 Forgot it later? sudo ${CFGTOOL} set-admin-password && sudo systemctl restart ${SVC}

 Next steps
 1. Reverse proxy (HTTPS) in front of this host, e.g. nginx:
      location / {
          proxy_pass http://<this host>:9980;
          proxy_http_version 1.1;
          proxy_set_header Upgrade \$http_upgrade;
          proxy_set_header Connection "upgrade";
          proxy_set_header Host \$host;
          proxy_read_timeout 36000s;
          client_max_body_size 210m;
      }
      # block the admin console and conversion API from outside:
      location ~ ^/(cool|lool|oxool)/(convert-to|adminws)|^/browser/dist/admin/ { return 403; }
    The editor uses ${PATHS} — they need the WebSocket upgrade above.
 2. In jt-doc-tools: Settings > Office Editor settings > Add server
      Type: ${KIND}   URL: https://<the proxy name for this host>
      Allowed source IPs: the address jt-doc-tools sees for this server.
        This host's addresses: ${IPS:-unknown}
        (behind a reverse proxy it can be the proxy's address instead)
    Then press "Test connection" and "Save".${THEME_HINT}
 Config backup: ${CONF}.bak-*
========================================================================
EOF
