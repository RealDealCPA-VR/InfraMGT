"""Entry point: python -m inframgt"""

import argparse
import copy
import json
import logging
import os
import sys
from pathlib import Path

from . import __version__

log = logging.getLogger("inframgt")


def _resolve_config_path(explicit=None):
    """Same resolution order as config.load_config: explicit argument, then
    INFRAMGT_CONFIG, then ./config.json."""
    if explicit:
        return explicit
    return os.environ.get("INFRAMGT_CONFIG") or "config.json"


def _do_init(explicit_path=None, use_tailscale=False):
    """Write a starter config.json seeded with auto-discovered local services.

    Never overwrites an existing config. With use_tailscale, the generated
    server.host is set to the detected Tailscale IPv4 address; if Tailscale is
    not detected the command fails before writing anything. Returns the
    process exit code."""
    from . import config as config_mod

    if use_tailscale:
        ts_ip = config_mod.tailscale_ip()
        if ts_ip is None:
            print("Tailscale not detected: install Tailscale or use --host")
            return 1
    else:
        ts_ip = None

    p = Path(_resolve_config_path(explicit_path))
    if p.exists():
        print("config already exists at %s" % p)
        return 0
    cfg = copy.deepcopy(config_mod.DEFAULT_CONFIG)
    if ts_ip:
        cfg["server"]["host"] = ts_ip
    env_flag = os.environ.get("INFRAMGT_NO_DISCOVERY", "")
    if env_flag and env_flag.lower() not in ("0", "false", "no", "off"):
        discovered = {"nodes": [], "endpoints": []}
    else:
        discovered = config_mod.probe_local()
    added = config_mod.apply_auto_discovery(cfg, discovered)
    try:
        if str(p.parent):
            p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    except OSError as e:
        print("cannot write config file %s: %s" % (p, e))
        return 1
    print("wrote starter config to %s (auto-discovered %d node(s), %d endpoint(s))"
          % (p.resolve(), added["nodes"], added["endpoints"]))
    print("next steps: run 'python -m inframgt' to start the dashboard, "
          "or 'python -m inframgt --check' to validate.")
    return 0


def _do_check(config, no_history=False):
    """Validate the config, run one poll cycle and print a plain-text summary.

    Does not start the HTTP server. Returns the process exit code."""
    from .poller import Poller, build_overview
    from .store import HistoryStore

    print("config OK (%s)" % config.get("_config_path", "?"))
    history_cfg = config.get("history", {})
    enabled = bool(history_cfg.get("enabled", True)) and not no_history
    store = None
    try:
        store = HistoryStore(history_cfg.get("db_path", "data/inframgt.db"), enabled=enabled)
        poller = Poller(config, store)
        state = poller.poll_once()
        overview = build_overview(state, store)
    except Exception as e:
        print("check failed: %s" % (e or e.__class__.__name__))
        return 1
    finally:
        if store is not None:
            store.close()

    nodes = overview["summary"]["nodes"]
    eps = overview["summary"]["endpoints"]
    models = overview["summary"]["models"]
    print("status: %s" % overview.get("status", "?"))
    print("nodes: %d/%d online" % (nodes.get("online", 0), nodes.get("total", 0)))
    print("endpoints: %d/%d healthy" % (eps.get("healthy", 0), eps.get("total", 0)))
    print("models: %d loaded / %d available" % (models.get("loaded", 0), models.get("available", 0)))
    print("events (24h): %s" % overview["summary"].get("events_24h"))
    errors = []
    for n in overview.get("nodes") or []:
        if n.get("error"):
            errors.append("node %s: %s" % (n.get("id"), n["error"]))
    for ep in overview.get("endpoints") or []:
        if ep.get("error"):
            errors.append("endpoint %s: %s" % (ep.get("id"), ep["error"]))
    if errors:
        print("errors (%d):" % len(errors))
        for line in errors[:5]:
            print("  " + line)
        if len(errors) > 5:
            print("  ... and %d more" % (len(errors) - 5))
    else:
        print("errors: none")
    return 0


def main(argv=None):
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(prog="inframgt",
                                     description="Lightweight read-only AI infra monitor")
    parser.add_argument("--config", default=None, help="Path to config.json")
    parser.add_argument("--host", default=None, help="Bind host override")
    parser.add_argument("--port", type=int, default=None, help="Bind port override")
    parser.add_argument("--no-history", action="store_true", help="Disable history DB")
    parser.add_argument("--init", action="store_true",
                        help="Write a starter config.json with auto-discovered local services and exit")
    parser.add_argument("--tailscale", action="store_true",
                        help="Bind to this machine's Tailscale IPv4 address")
    parser.add_argument("--check", action="store_true",
                        help="Validate config, run one poll cycle and print a summary (no server)")
    parser.add_argument("--version", action="version", version="inframgt " + __version__)
    args = parser.parse_args(argv)

    if args.init:
        return _do_init(args.config, use_tailscale=args.tailscale)

    from .config import load_config
    from .poller import Poller
    from .server import create_server
    from .store import HistoryStore

    try:
        config = load_config(args.config)
    except ValueError as e:
        print("config error: %s" % e)
        return 1
    if args.tailscale:
        from .config import tailscale_ip
        ip = tailscale_ip()
        if ip is None:
            print("Tailscale not detected: install Tailscale or pass --host")
            sys.exit(1)
        config["server"]["host"] = ip
    if args.host is not None:
        config["server"]["host"] = args.host
    if args.port is not None:
        config["server"]["port"] = args.port

    if args.check:
        return _do_check(config, no_history=args.no_history)

    history_cfg = config.get("history", {})
    enabled = bool(history_cfg.get("enabled", True)) and not args.no_history
    store = HistoryStore(history_cfg.get("db_path", "data/inframgt.db"), enabled=enabled)
    poller = Poller(config, store)
    server = create_server(config, poller, store,
                           host=config["server"]["host"], port=config["server"]["port"])
    host, port = server.server_address[0], server.server_address[1]
    history_desc = (store.db_path if getattr(store, "enabled", False) else "disabled")
    log.info("inframgt %s listening on http://%s:%s | nodes: %d | endpoints: %d | history: %s",
             __version__, host, port, len(config.get("nodes", [])),
             len(config.get("endpoints", [])), history_desc)
    print("inframgt %s listening on http://%s:%s (nodes: %d, endpoints: %d, history: %s)"
          % (__version__, host, port, len(config.get("nodes", [])),
             len(config.get("endpoints", [])), history_desc))

    poller.start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        poller.stop()
        server.server_close()
        store.close()


if __name__ == "__main__":
    main()
