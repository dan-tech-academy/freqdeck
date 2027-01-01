import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from .secrets import runtime_secrets
from .settings import Settings
from .storage import read_config, write_json


stopping = False


def stop(_signal, _frame):
    global stopping
    stopping = True


def main(mode: str) -> int:
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    source = Path("/var/lib/freqdeck/settings.enc")
    while not stopping:
        credentials = runtime_secrets(source.parent, os.environ)
        if credentials is not None:
            key = credentials["DECK_ENCRYPTION_KEY"]
            data = read_config(source, key)
            if data is not None:
                break
        time.sleep(1)
    else:
        return 0

    settings = Settings.model_validate(data)
    config = Path("/run/freqdeck/config.json")
    write_json(
        config,
        settings.config(
            api_password=credentials["FT_API_PASSWORD"],
            api_jwt=credentials["FT_API_JWT"],
            ws_token=credentials["FT_WS_TOKEN"],
            backtest=mode == "webserver",
        ),
    )
    args = ["freqtrade", mode, "--config", str(config)]
    process = subprocess.Popen(args)
    try:
        while not stopping and process.poll() is None:
            time.sleep(1)
            updated = read_config(source, key)
            if (
                updated is None
                or updated.get("revision") != settings.revision
                or updated.get("profile_id", "default") != settings.profile_id
            ):
                break
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=25)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        config.unlink(missing_ok=True)
    return process.returncode if not stopping else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
