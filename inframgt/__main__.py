"""Entry point: python -m inframgt"""

import argparse
import logging

from . import __version__

log = logging.getLogger("inframgt")


def main(argv=None):
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(prog="inframgt",
                                     description="Lightweight read-only AI infra monitor")
    parser.add_argument("--config", default=None, help="Path to config.json")
    parser.add_argument("--host", default=None, help="Bind host override")
    parser.add_argument("--port", type=int, default=None, help="Bind port override")
    parser.add_argument("--no-history", action="store_true", help="Disable history DB")
    parser.add_argument("--version", action="version", version="inframgt " + __version__)
    args = parser.parse_args(argv)

    from .config import load_config
    from .poller import Poller
    from .server import create_server
    from .store import HistoryStore

    config = load_config(args.config)
    if args.host is not None:
        config["server"]["host"] = args.host
    if args.port is not None:
        config["server"]["port"] = args.port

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
