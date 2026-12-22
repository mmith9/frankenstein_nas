import urllib.request
import json

CONTROL_URL = "http://127.0.0.1:9801"

class StorageCLI:
    def __init__(self, url=CONTROL_URL):
        self.url = url

    def send(self, cmd_str):
        """Sends a structured instruction to franken_daemon over localhost HTTP."""
        payload = json.dumps({"cmd": cmd_str}).encode("utf-8")
        req = urllib.request.Request(
            self.url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                body = json.loads(resp.read().decode("utf-8"))
                return body["status"], body["data"]
        except Exception as e:
            print(f"❌ Error communicating with franken_daemon ({self.url}): {e}")
            sys.exit(1)
