#!/usr/bin/env python3
"""
Entry point for the EcoTracker-backed history logger + dashboard.

Polls an EcoTracker's own local HTTP API for live power readings - no serial port, no
optical probe. EcoTracker firmware gained native support for reading certain OSGP
meters directly, so this can run as a small service on any always-on Linux box on the
same LAN as the EcoTracker, rather than a Raspberry Pi wired to the meter itself.

Usage: python3 main.py [config.properties]
"""

import logging
import os
import signal
import sys

from ecotracker_reader import EcoTrackerReader

PLACEHOLDER_HOST = "YOUR_ECOTRACKER_IP_OR_HOSTNAME_HERE"

logger = logging.getLogger("Main")


def load_properties(path):
    """Reads a java.util.Properties-style 'key=value' file.

    Supports '#'/'!' comment lines, blank lines, ':' as an alternative separator and
    CRLF line endings. Backslash escapes and line continuations are not handled.
    """
    props = {}
    with open(path, "r", encoding="utf-8") as f:
        for raw_line in f.read().splitlines():
            line = raw_line.lstrip()
            if not line or line[0] in "#!":
                continue
            eq = line.find("=")
            colon = line.find(":")
            if eq < 0:
                sep = colon
            elif colon < 0:
                sep = eq
            else:
                sep = min(eq, colon)
            if sep < 0:
                continue
            key = line[:sep].strip()
            # Strip leading whitespace from the value but keep trailing.
            value = line[sep + 1:].lstrip()
            props[key] = value
    return props


def require(props, key, config_path):
    value = props.get(key)
    if value is None or not value.strip():
        sys.stderr.write("Missing required setting '%s' in %s\n" % (key, config_path))
        sys.exit(1)
    return value


def parse_int(props, key, default_value):
    value = props.get(key)
    if value is None or not value.strip():
        return default_value
    try:
        return int(value.strip())
    except ValueError:
        sys.stderr.write("Setting '%s' must be a number, got '%s' - using default %d\n"
                         % (key, value, default_value))
        return default_value


def main():
    config_path = sys.argv[1] if len(sys.argv) > 1 else "config.properties"

    if not os.access(config_path, os.R_OK):
        sys.stderr.write("Config file not found: %s\n" % os.path.abspath(config_path))
        sys.stderr.write("Copy config.properties.example to %s and fill in your EcoTracker's "
                         "IP address or hostname.\n" % config_path)
        sys.exit(1)

    try:
        props = load_properties(config_path)
    except OSError as e:
        sys.stderr.write("Could not read config file %s: %s\n" % (config_path, e))
        sys.exit(1)

    log_level = logging.getLevelName(props.get("logLevel", "INFO").strip().upper())
    if not isinstance(log_level, int):
        sys.stderr.write("Unknown logLevel '%s' - using INFO\n" % props.get("logLevel"))
        log_level = logging.INFO
    logging.basicConfig(stream=sys.stderr, level=log_level,
                        format="%(asctime)s %(levelname)-5s %(name)s - %(message)s")

    ecotracker_host = require(props, "ecotrackerHost", config_path)
    if ecotracker_host == PLACEHOLDER_HOST:
        sys.stderr.write("Please edit %s and set your EcoTracker's real IP address or "
                         "hostname.\n" % config_path)
        sys.exit(1)

    poll_interval_seconds = parse_int(props, "pollIntervalSeconds", 10)
    web_enabled = props.get("webEnabled", "true").strip().lower() not in ("false", "0", "no")
    web_bind = props.get("webBind", "0.0.0.0").strip()
    web_port = parse_int(props, "webPort", 8080)
    history_enabled = props.get("historyEnabled", "true").strip().lower() not in ("false", "0", "no")
    history_db_path = props.get("historyDbPath", "history.sqlite3").strip()
    history_sample_seconds = parse_int(props, "historySampleSeconds", 60)

    logger.info("Starting EcoTracker history logger + dashboard (config: %s)...", config_path)

    reader = EcoTrackerReader(ecotracker_host, poll_interval_seconds)

    def handle_signal(signum, _frame):
        logger.info("Shutting down... (signal %d)", signum)
        reader.request_stop()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    history_logger = None
    if history_enabled:
        from history import HistoryLogger
        history_logger = HistoryLogger(reader, history_db_path, history_sample_seconds)
        history_logger.start()

    dashboard_server = None
    if web_enabled:
        from dashboard import DashboardServer
        try:
            dashboard_server = DashboardServer(
                reader, web_bind, web_port,
                history_db_path=history_db_path if history_enabled else None)
            dashboard_server.start()
        except OSError as e:
            logger.error("Could not start dashboard web server on %s:%d: %s",
                        web_bind, web_port, e)

    try:
        reader.connect_and_run()
    finally:
        if dashboard_server is not None:
            dashboard_server.stop()
        if history_logger is not None:
            history_logger.stop()


if __name__ == "__main__":
    main()
