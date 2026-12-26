import json
import urllib.request


def main():
    try:
        with urllib.request.urlopen(
            "http://127.0.0.1:8000/health/", timeout=3
        ) as response:
            payload = json.loads(response.read(128))
            if response.status == 200 and payload == {"status": "ok"}:
                return
    except (OSError, ValueError):
        pass
    raise SystemExit(1)


if __name__ == "__main__":
    main()
