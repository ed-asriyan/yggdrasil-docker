# Yggdrasil Public Peer - Env-Driven Docker Setup
Clean, env-vars configurable Docker deployment of a public [Yggdrasil](https://yggdrasil-network.github.io) peer: a clearnet node that other nodes connect to over `tls://`, `quic://`, `tcp://` and `wss://`.

Forget about manual `yggdrasil.conf` edits. This setup generates the node configuration from a single `.env` file, serves the `wss://` transport through Caddy with an automatically provisioned Let's Encrypt certificate, and can pick its own outgoing peers from [yggpeers](https://gitfield.org/fsky/yggpeers) instances.

The node runs [yggstack](https://github.com/yggdrasil-network/yggstack) (the Yggdrasil core with a userspace network stack): no TUN device, no `NET_ADMIN`, no `/dev/net/tun`, so it works on any VPS, LXC/OpenVZ included.

## Prerequisites
**Mandatory:**
* **Docker and Docker Compose** installed.
* A **public IP address** (IPv4 and/or IPv6).
* A **domain name** (DNS A/AAAA record) pointing to the server: the `wss://` transport needs a publicly trusted certificate, browser (WebAssembly) clients refuse anything else.
* **Ports `80` and `443`** free: Caddy uses them for ACME challenges and `wss://`.
* The transport ports (`8443/tcp` and `8443/udp` by default) open in the firewall.

## 🚀 Quick Start
1. Download the deployment files:
   ```bash
   mkdir yggdrasil && cd yggdrasil
   curl -O https://raw.githubusercontent.com/ed-asriyan/yggdrasil-docker/master/docker-compose.yml
   curl -sSL https://raw.githubusercontent.com/ed-asriyan/yggdrasil-docker/master/.env > .env
   ```
2. Configure the environment variables (uncommented lines are mandatory settings that must be configured by the user, commented lines are optional):
   ```bash
   vim .env
   ```
3. Start the node:
   ```bash
   docker compose up -d
   ```
4. Print the peer addresses (see [Peer Addresses](#-peer-addresses)):
   ```bash
   cat addresses.txt
   ```
5. _(optional)_ Add them to [public-peers](https://github.com/yggdrasil-network/public-peers) so that other nodes can find the peer.

**Applying changes after startup:** modify `.env` and run `docker compose up -d` again. The configuration of the node and of Caddy is regenerated on every `up`.

## 📇 Peer Addresses
On every start the `addresses` service prints ready-to-use peer URIs and the node identity, one per line, and saves them to `./addresses.txt`:
```
YGGDRASIL_PEER <transport> <uri>
YGGDRASIL_NODE <field> <value>
```
* `<transport>` — `tls`, `quic`, `tcp` (only the enabled ones) and `wss`.
* `<field>` — `public_key` and `address` (the node's Yggdrasil IPv6 address).

Example:
```
YGGDRASIL_PEER tls tls://ygg.example.net:8443
YGGDRASIL_PEER quic quic://ygg.example.net:8443
YGGDRASIL_PEER wss wss://ygg.example.net/ygg
YGGDRASIL_NODE public_key 2a3e...c901
YGGDRASIL_NODE address 200:1234:5678::1
```
Clients may pin the key by appending `?key=<public_key>` to a URI.

The format is stable and meant for scripts, e.g.:
```bash
docker compose logs --no-log-prefix addresses | awk '$1 == "YGGDRASIL_PEER" { print $3 }'
```

## 🔌 Transports
| Transport | Setting | Default | Notes |
|-----------|---------|---------|-------|
| `tls://` | `YGG_PORT_TLS` | `8443` | |
| `quic://` | `YGG_PORT_QUIC` | `8443` (UDP) | |
| `tcp://` | `YGG_PORT_TCP` | disabled | Cleartext. |
| `wss://` | `YGG_PORT_WSS`, `YGG_WS_PATH` | `443`, `/ygg` | Through Caddy, see below. |

An empty value disables a transport. `tls`, `quic` and `tcp` are bound on the host directly, on IPv4 and IPv6.

**WebSocket.** Yggdrasil has no `wss://` listener of its own, only `ws://`. The node listens for `ws://` on `127.0.0.1` and Caddy terminates TLS in front of it with a Let's Encrypt certificate, so `wss://` looks like an ordinary HTTPS site: only `YGG_WS_PATH` leads to the node, every other path answers `404`. Use a random path. Cross-origin handshakes are allowed (`?origin=*` on the listener), so browser clients can connect from any web page. Every `wss://` peer is seen by the node as coming from `127.0.0.1`.

## 🌐 Outgoing Peers
A public peer should be connected to the network by itself, not only through the nodes that connect to it. Two settings, both optional, can be combined:

* `YGG_PEERS` — space-separated peer URIs the node always connects to.
* `YGGPEERS_INSTANCES` — space-separated base URLs of [yggpeers](https://gitfield.org/fsky/yggpeers) instances; the `peers` service then picks public peers by itself, like [YggMesh](https://github.com/ed-asriyan/YggMesh) does:
  1. up peers (`tls`, `quic`, `tcp`) are fetched from every instance, and a peer is kept only if a majority of the instances that answered report it;
  2. this node itself and the hosts of `YGG_PEERS` are dropped, one URI per host is kept (`tls` > `quic` > `tcp`), IPv6 literals are dropped when the host has no IPv6 route;
  3. the candidates are ranked by ping, and the fastest fill `YGGPEERS_COUNT` (which counts `YGG_PEERS` too);
  4. the peers are applied through the admin socket, without restarting the node: inbound peers are never dropped;
  5. every `YGGPEERS_CHECK_INTERVAL` minutes the chosen peers are checked: a peer that stays down is blacklisted and replaced; every `YGGPEERS_RERANK_INTERVAL` days the whole selection is redone.

  An instance can be in the clearnet (`https://yggpeers.example.org`) or inside Yggdrasil (`http://[200:1234::1]`, `http://<public key>.pk.ygg`). The latter are reached through the node's own SOCKS proxy, so they work only once the node has a peer: next to them set `YGG_PEERS` or a clearnet instance (the configuration is refused otherwise).

The chosen peers are saved to `./ygg_state/auto_peers` and are used from the very start after a restart.

## 🔑 Node Identity
The private key defines the node's public key and Yggdrasil address. If `YGG_PRIV_KEY` is empty, a key is generated on the first start and kept in `./ygg_state/private_key`. Keep it: a new key means a new address and new `?key=` for clients.

## 🔐 Custom ACME CA
Certificates are issued by Let's Encrypt by default. To use another ACME CA (Let's Encrypt staging, ZeroSSL, a private CA, ...), set its directory URL in `.env`:
```
ACME_CA=https://acme-staging-v02.api.letsencrypt.org/directory
```

## 🖧 Networking
The node, Caddy and the `peers` service use the host network (`network_mode: host`): the listeners get native IPv4/IPv6 and the real addresses of the peers, and the set of ports follows `.env` without Docker port mappings. Besides the public ports, two ports are taken on `127.0.0.1` of the host: `YGG_WS_INTERNAL_PORT` (`18080`, WebSocket listener behind Caddy) and `YGG_SOCKS_PORT` (`18081`, SOCKS proxy into Yggdrasil for the `peers` service).

> **⚠️ Co-hosting:** ports `80` and `443` are taken by Caddy. Running this next to another deployment that binds them (e.g. [simplex-servers-docker](https://github.com/ed-asriyan/simplex-servers-docker)) needs a single shared reverse proxy or a different `YGG_PORT_WSS`.

## 💾 State Persistence
The private key and the automatically chosen peers live in `./ygg_state`, Caddy's certificates in the `caddy_data` volume.

## 🚚 Migrating to Another Server
1. Stop the node on the old host:
   ```bash
   docker compose down
   ```
2. Copy the deployment folder (`docker-compose.yml`, `.env`, `ygg_state`) to the new server, e.g.:
   ```bash
   scp -r user@old-server:/path/to/yggdrasil user@new-server:/path/to/destination/
   ```
3. Point the DNS record to the new server and start the node there:
   ```bash
   cd /path/to/destination/yggdrasil
   docker compose up -d
   ```
   Caddy obtains a new certificate on the first start.

## 🧪 Tests
`.github/workflows/e2e.yml` runs `tests/e2e.py` on pull requests and pushes to `master`. The test brings the deployment up with [Pebble](https://github.com/letsencrypt/pebble) as the ACME CA (`tests/compose.ci.yml`) next to a few yggstack test nodes and a mock yggpeers instance, and checks that:
1. the `YGGDRASIL_PEER` / `YGGDRASIL_NODE` lines are printed;
2. a client node is up over `tls`, `quic`, `tcp` and `wss` at the same time;
3. `wss://` has the ACME certificate, accepts a cross-origin handshake and answers `404` elsewhere;
4. the discovery picks the right peer from a clearnet and a Yggdrasil instance, and replaces it when it goes down;
5. the key and the chosen peers survive `docker compose down` / `up`.

Logs are uploaded as workflow artifacts. To run locally (needs Docker, Python 3 and ports `80`, `17000`-`17200` free):
```bash
echo "127.0.0.1 ygg.test" | sudo tee -a /etc/hosts
python3 tests/e2e.py
```
