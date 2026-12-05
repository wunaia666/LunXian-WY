import argparse
import os

from waitress import serve

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "ledger.settings")
from ledger.wsgi import application
from ledger.backup import start_daily_backups

parser = argparse.ArgumentParser(description="启动车辆往来管理系统")
parser.add_argument("--port", type=int, default=8876)
args = parser.parse_args()
private = os.environ.get("LEDGER_PRIVATE_HOST", "")
lan_mode = os.environ.get("LEDGER_LAN_MODE", "").lower() in ("1", "true", "yes")
lan_ip = os.environ.get("LEDGER_LAN_IP", "")
if private:
    access_url = f"https://{private}"
elif lan_mode and lan_ip:
    access_url = f"http://{lan_ip}:{args.port}"
elif lan_mode:
    access_url = f"http://本机局域网地址:{args.port}"
else:
    access_url = f"http://127.0.0.1:{args.port}"
print(f"车辆往来管理系统已启动，访问地址为 {access_url}", flush=True)
worker = start_daily_backups()
try:
    serve(application, host="0.0.0.0" if lan_mode else "127.0.0.1", port=args.port, threads=8, max_request_body_size=32_000_000,
          **({"trusted_proxy": "127.0.0.1", "trusted_proxy_headers": {"x-forwarded-proto", "x-forwarded-for"}} if private else {}))
finally:
    worker.set()
