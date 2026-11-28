"""Command-line entry point: `python -m tado_monitor [serve|login|status|demo]`."""

from __future__ import annotations

import argparse
import logging
import logging.handlers
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path

from .api import TadoClient
from .auth import TadoAuth
from .collector import Collector
from .config import Config, load_config
from .server import App, serve
from .storage import Storage


def setup_logging(cfg: Config, verbose: bool) -> None:
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    console = logging.StreamHandler()
    console.setFormatter(fmt)
    file = logging.handlers.RotatingFileHandler(cfg.log_path, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    file.setFormatter(fmt)
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    root.addHandler(console)
    root.addHandler(file)


def cmd_serve(cfg: Config) -> None:
    storage = Storage(cfg.db_path)
    auth = TadoAuth(cfg.token_path)
    collector = Collector(cfg, auth, TadoClient(auth, storage), storage)
    if not auth.authenticated:
        logging.info("Not logged in yet: open the dashboard and click 'Connect tado account'")
    collector.start()
    serve(App(cfg, storage, auth, collector))


def cmd_login(cfg: Config) -> int:
    auth = TadoAuth(cfg.token_path)
    if auth.authenticated:
        print("Already logged in. Delete data/tokens.json to log in with another account.")
        return 0
    status = auth.start_login()
    print("Open this link and confirm the login in your browser:")
    print(f"  {status['verification_url']}")
    print(f"  (code: {status['user_code']})")
    print("Waiting for confirmation...")
    if auth.wait_for_login(timeout=status["expires_at"] - time.time() + 15):
        print("Logged in. Start the monitor with: python -m tado_monitor")
        return 0
    print("Login did not complete (expired or refused). Try again.")
    return 1


def cmd_status(cfg: Config) -> int:
    storage = Storage(cfg.db_path)
    auth = TadoAuth(cfg.token_path)
    home = storage.get_meta("home")
    rate = storage.get_meta("rate_limit") or {}
    print(f"Logged in:      {'yes' if auth.authenticated else 'no'}")
    print(f"Home:           {home['name'] if home else '-'}")
    print(f"Rooms:          {', '.join(z['name'] for z in storage.zones()) or '-'}")
    print(f"Readings:       {storage.reading_count()}")
    print(f"API calls (24h): {storage.count_api_calls(time.time() - 86400)}")
    if rate:
        when = datetime.fromtimestamp(rate["updated_at"]).strftime("%Y-%m-%d %H:%M")
        print(f"Quota left:     {rate.get('remaining')} (reported {when})")
    for zone_id, latest in storage.latest_readings().items():
        print(f"  zone {zone_id}: {latest.get('temperature')} C, {latest.get('humidity')} %")
    return 0


def cmd_demo(cfg: Config) -> None:
    from .demo import seed_demo

    cfg.data_dir = cfg.data_dir.parent / "data-demo"
    shutil.rmtree(cfg.data_dir, ignore_errors=True)
    storage = Storage(cfg.db_path)
    logging.info("Generating demo data in %s", cfg.data_dir)
    seed_demo(storage)
    serve(App(cfg, storage, None, None))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tado_monitor", description="tado room temperature & humidity monitor")
    parser.add_argument("command", nargs="?", default="serve", choices=["serve", "login", "status", "demo"])
    parser.add_argument("--config", type=Path, default=Path("config.json"), help="path to config.json")
    parser.add_argument("--port", type=int, help="override the dashboard port")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    if args.port:
        cfg.port = args.port
    if args.command in ("serve", "demo"):
        setup_logging(cfg, args.verbose)

    if args.command == "login":
        return cmd_login(cfg)
    if args.command == "status":
        return cmd_status(cfg)
    if args.command == "demo":
        cmd_demo(cfg)
    else:
        cmd_serve(cfg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
