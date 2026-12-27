#!/bin/bash
# Entrypoint used by docker-compose.sleep.yml. See sleeper.py for the design.
#
# Fails open: if Python is missing from a future image, or the gate crashes,
# this carries on and starts the server. The worst case is a server that never
# sleeps, not one that never starts.

if command -v python3 >/dev/null; then
  # Backgrounded so this shell can still act on a signal. As PID 1 it would
  # otherwise ignore Docker's SIGTERM, and stopping a sleeping container would
  # hang for the whole stop_grace_period.
  python3 /sleep/sleeper.py gate &
  gate=$!
  trap 'kill "$gate" 2>/dev/null; exit 0' TERM INT
  wait "$gate"
  trap - TERM INT

  python3 /sleep/sleeper.py watch &
else
  echo "[sleep] python3 is not in this image, so the server will never sleep"
fi

# exec, so the image's own wrapper becomes PID 1 exactly as it is without any
# of this. Docker's stop signal, STOP_DURATION and the world save on shutdown
# all depend on that.
exec /image/scripts/start "$@"
