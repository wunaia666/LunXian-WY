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
print(f"车辆往来管理系统已启动，{'专用网络地址为 https://' + private if private else '本机地址为 http://127.0.0.1:' + str(args.port)}", flush=True)
worker = start_daily_backups()
try:
    serve(application, host="127.0.0.1", port=args.port, threads=8, max_request_body_size=32_000_000,
          **({"trusted_proxy": "127.0.0.1", "trusted_proxy_headers": {"x-forwarded-proto", "x-forwarded-for"}} if private else {}))
finally:
    worker.set()
