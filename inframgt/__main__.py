"""Entry point: python -m inframgt"""

import argparse
import copy
import ipaddress
import json
import logging
import os
import signal
import sys
import threading
from pathlib import Path

from . import __version__

log = logging.getLogger("inframgt")

_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


def _resolve_config_path(explicit=None):
    """Same resolution order as config.load_config: explicit argument, then
    INFRAMGT_CONFIG, then ./config.json."""
    if explicit:
        return explicit
    return os.environ.get("INFRAMGT_CONFIG") or "config.json"


def _is_loopback_host(host):
    if not isinstance(host, str):
        return False
    if host.strip().lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip()).is_loopback
    except ValueError:
        return False


def _resolve_bind_host(host=None, use_tailscale=False):
    """Resolve CLI --host vs --tailscale with consistent precedence.

    --host always overrides --tailscale without probing Tailscale.
    Returns (resolved_host_or_None, error_message_or_None).
    """
    from . import config as config_mod

    if host is not None:
        try:
            return config_mod.validate_host(host), None
        except ValueError as e:
            return None, "config error: %s" % e
    if use_tailscale:
        ts_ip = config_mod.tailscale_ip()
        if ts_ip is None:
            return None, "Tailscale not detected: install Tailscale or use --host"
        return ts_ip, None
    return None, None


def _do_init(explicit_path=None, use_tailscale=False, host=None, port=None):
    """Write a starter config.json seeded with auto-discovered local services.

    Never overwrites an existing config. With host, the generated server.host
    is set to that value (it overrides use_tailscale). With use_tailscale and
    no host, server.host is set to the detected Tailscale IPv4 address; if
    Tailscale is not detected the command fails before writing anything.
    Also honors --port when supplied. Returns the process exit code."""
    from . import config as config_mod

    bind_host, err = _resolve_bind_host(host=host, use_tailscale=use_tailscale)
    if err is not None:
        print(err, file=sys.stderr)
        return 1
    if port is not None:
        try:
            port = config_mod.validate_port(port)
        except ValueError as e:
            print("config error: %s" % e, file=sys.stderr)
            return 1

    p = Path(_resolve_config_path(explicit_path))
    if p.exists():
        print("config already exists at %s" % p)
        return 0
    cfg = copy.deepcopy(config_mod.DEFAULT_CONFIG)
    if bind_host is not None:
        cfg["server"]["host"] = bind_host
    if port is not None:
        cfg["server"]["port"] = port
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
        print("cannot write config file %s: %s" % (p, e), file=sys.stderr)
        return 1
    print("wrote starter config to %s (auto-discovered %d node(s), %d endpoint(s))"
          % (p.resolve(), added["nodes"], added["endpoints"]))
    print("next steps: run 'python -m inframgt' to start the dashboard, "
          "or 'python -m inframgt --check' to validate.")
    return 0


def _do_check(config, no_history=True):
    """Validate the config, run one dry-run poll cycle and print a plain-text summary.

    Does not start the HTTP server and does not write to SQLite by default.
    Returns the process exit code."""
    from .poller import Poller, build_overview
    from .store import HistoryStore

    print("config OK (%s)" % config.get("_config_path", "?"))
    history_cfg = config.get("history", {})
    enabled = bool(history_cfg.get("enabled", True)) and not no_history
    store = None
    poller = None
    try:
        store = HistoryStore(history_cfg.get("db_path", "data/inframgt.db"), enabled=enabled)
        poller = Poller(config, store)
        state = poller.poll_once()
        overview = build_overview(state, store)
    except Exception as e:
        print("check failed: %s" % (str(e) or e.__class__.__name__), file=sys.stderr)
        return 1
    finally:
        if poller is not None:
            poller.stop()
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
    parser = argparse.ArgumentParser(prog="inframgt",
                                     description="Lightweight read-only AI infra monitor")
    parser.add_argument("--config", default=None, help="Path to config.json")
    parser.add_argument("--host", default=None, help="Bind host override")
    parser.add_argument("--port", type=int, default=None, help="Bind port override")
    parser.add_argument("--no-history", action="store_true", help="Disable history DB")
    parser.add_argument("--log-level", default="INFO", type=str.upper, choices=_LOG_LEVELS,
                        help="Logging verbosity (default: INFO)")
    parser.add_argument("--init", action="store_true",
                        help="Write a starter config.json with auto-discovered local services and exit")
    parser.add_argument("--tailscale", action="store_true",
                        help="Bind to this machine's Tailscale IPv4 address")
    parser.add_argument("--check", action="store_true",
                        help="Validate config, run one dry-run poll cycle and print a summary (no server)")
    parser.add_argument("--version", action="version", version="inframgt " + __version__)
    args = parser.parse_args(argv)

    level = getattr(logging, args.log_level, logging.INFO)
    logging.basicConfig(level=level,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("inframgt").setLevel(level)

    if args.init:
        return _do_init(args.config, use_tailscale=args.tailscale,
                        host=args.host, port=args.port)

    from .config import load_config, validate_port
    from .poller import Poller
    from .server import create_server
    from .store import HistoryStore

    try:
        config = load_config(args.config, create_if_missing=not args.check)
    except ValueError as e:
        print("config error: %s" % e, file=sys.stderr)
        return 1

    bind_host, err = _resolve_bind_host(host=args.host, use_tailscale=args.tailscale)
    if err is not None:
        print(err, file=sys.stderr)
        return 1
    if bind_host is not None:
        config["server"]["host"] = bind_host
    if args.port is not None:
        try:
            config["server"]["port"] = validate_port(args.port)
        except ValueError as e:
            print("config error: %s" % e, file=sys.stderr)
            return 1

    auth_env = (config.get("server", {}).get("auth_token_env") or "").strip()
    if auth_env and not (os.environ.get(auth_env) or "").strip():
        print(
            "config error: server.auth_token_env=%r is configured, but environment "
            "variable %s is unset or empty; refusing to start with authentication disabled"
            % (auth_env, auth_env),
            file=sys.stderr,
        )
        return 1

    if args.check:
        # --check is dry-run by default: do not write samples/events to SQLite.
        return _do_check(config, no_history=True)

    bind_target = config["server"]["host"]
    if not _is_loopback_host(bind_target) and not config["server"].get("allowed_cidrs") and not auth_env:
        log.warning(
            "binding to non-loopback address %s with empty allowed_cidrs and no auth_token_env; "
            "dashboard and API are accessible without authentication",
            bind_target,
        )

    history_cfg = config.get("history", {})
    if args.no_history:
        history_cfg["enabled"] = False
    enabled = bool(history_cfg.get("enabled", True))
    store = HistoryStore(history_cfg.get("db_path", "data/inframgt.db"), enabled=enabled)
    poller = Poller(config, store)
    server = None
    try:
        server = create_server(config, poller, store,
                               host=config["server"]["host"], port=config["server"]["port"])
    except OSError as e:
        poller.stop()
        store.close()
        print("server error: cannot bind %s:%s: %s"
              % (config["server"]["host"], config["server"]["port"], e), file=sys.stderr)
        return 1
    except Exception:
        poller.stop()
        store.close()
        raise

    host, port = server.server_address[0], server.server_address[1]
    history_desc = (store.db_path if getattr(store, "enabled", False) else "disabled")
    log.info("inframgt %s listening on http://%s:%s | nodes: %d | endpoints: %d | history: %s",
             __version__, host, port, len(config.get("nodes", [])),
             len(config.get("endpoints", [])), history_desc)

    prev_sigterm = None
    sigterm = getattr(signal, "SIGTERM", None)
    if sigterm is not None and threading.current_thread() is threading.main_thread():
        stopping = threading.Event()

        def _handle_sigterm(signum, frame):
            if not stopping.is_set():
                stopping.set()
                threading.Thread(target=server.shutdown, name="inframgt-shutdown", daemon=True).start()

        prev_sigterm = signal.signal(sigterm, _handle_sigterm)

    poller.start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if prev_sigterm is not None and sigterm is not None:
            try:
                signal.signal(sigterm, prev_sigterm)
            except Exception:
                pass
        poller.close_subscribers()
        poller.stop()
        server.server_close()
        store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
