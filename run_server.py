#!/usr/bin/env python3
"""
MNF Club Private Server — Launcher
Starts the HTTP API server (port 80 or 8080) and all socket servers in parallel.

Usage:
    python3 run_server.py [--http-port 8080]

The socket server always uses the ports from servers_list.php:
    843   — Flash policy
    2000+ — World sockets (top/area/game/chat per world)
"""

import argparse
import asyncio
import logging
import sys
import threading

import db

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("mnf.launcher")


def patch_servers_list(http_port: int):
    """Update mnf_http.py's SERVERS_XML to use correct IP if needed."""
    pass  # default is 127.0.0.1 which is correct for local play


def run_http_thread(http_port: int):
    """Run the HTTP server in a background thread."""
    try:
        from http.server import HTTPServer
        from mnf_http import MNFHandler
        server = HTTPServer(("0.0.0.0", http_port), MNFHandler)
        log.info("[HTTP] Listening on 0.0.0.0:%d", http_port)
        server.serve_forever()
    except PermissionError:
        log.error("[HTTP] Permission denied on port %d — try sudo or use --http-port 8080", http_port)
        sys.exit(1)
    except OSError as e:
        log.error("[HTTP] Could not bind port %d: %s", http_port, e)
        sys.exit(1)


def run_admin_thread(admin_port: int):
    """Run the admin web panel in a background thread."""
    try:
        from admin_http import run_admin_server
        run_admin_server(admin_port)
    except OSError as e:
        log.error("[ADMIN] Could not bind port %d: %s", admin_port, e)


async def run_socket_server():
    from mnf_server import start_server
    await start_server()


def main():
    parser = argparse.ArgumentParser(description="MNF Club Private Server")
    parser.add_argument("--http-port",   type=int, default=80,
                        help="Port for the HTTP API (default: 80, use 8080 if not root)")
    parser.add_argument("--admin-port",  type=int, default=8888,
                        help="Port for the admin panel (default: 8888)")
    parser.add_argument("--no-admin",    action="store_true",
                        help="Disable the admin panel")
    parser.add_argument("--debug",       action="store_true",
                        help="Enable debug logging")
    args = parser.parse_args()

    if args.debug:
        logging.getLogger().setLevel(logging.DEBUG)

    log.info("=" * 60)
    log.info(" MNF Club Private Server")
    log.info("=" * 60)
    log.info("HTTP API     → http://0.0.0.0:%d", args.http_port)
    log.info("Flash policy → port 843")
    log.info("Worlds       → ports 2000-2060 (top/area/game/chat)")
    if not args.no_admin:
        log.info("Admin panel  → http://127.0.0.1:%d/", args.admin_port)
    log.info("")
    log.info("Point the game client to: 127.0.0.1 (or your LAN IP)")
    log.info("=" * 60)

    # Initialise the SQLite database (creates tables + seeds users if empty)
    db.init_db()
    log.info("[DB] Database ready: %s", db.DB_PATH)

    # Start HTTP in a daemon thread
    http_thread = threading.Thread(
        target=run_http_thread,
        args=(args.http_port,),
        daemon=True,
        name="HTTP-Server"
    )
    http_thread.start()

    # Start admin panel in a daemon thread (unless disabled)
    if not args.no_admin:
        admin_thread = threading.Thread(
            target=run_admin_thread,
            args=(args.admin_port,),
            daemon=True,
            name="Admin-Panel"
        )
        admin_thread.start()

    # Run async socket server on main thread
    try:
        asyncio.run(run_socket_server())
    except KeyboardInterrupt:
        log.info("[SHUTDOWN] Server stopped by user")


if __name__ == "__main__":
    main()
