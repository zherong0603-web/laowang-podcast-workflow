"""Transport used by the daily runner for a publisher-configured voice."""
import json
import os
from pathlib import Path
import urllib.request
from urllib.parse import urlsplit

ROOT = Path(os.environ.get("PODCAST_ROOT", Path(__file__).resolve().parents[2])).expanduser().resolve()


def publication_config(root):
    """A private configuration file fully replaces the example configuration."""
    local = root / "podcast_config.local.json"
    path = local if local.is_file() else root / "podcast_config.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


voice = publication_config(ROOT).get("voice", {})
MODEL = voice.get("model", "qwen-audio-3.1-tts-flash")
VOICE = voice.get("id", "")
BASE = voice.get("api_base", "https://dashscope.aliyuncs.com/api/v1").rstrip("/")


def validate_endpoint(base=None):
    base = BASE if base is None else base
    parts = urlsplit(base)
    if (parts.scheme != "https" or parts.username or parts.password or parts.query or parts.fragment
            or parts.path != "/api/v1" or parts.port not in (None, 443)
            or not ((parts.hostname or "").endswith(".aliyuncs.com") or parts.hostname == "maas.qianwenaiapi.com")):
        raise ValueError("EXPECTED_HTTPS_ALIYUN_API_BASE")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def api(key, path, body, *, base=None):
    base = BASE if base is None else base
    validate_endpoint(base)
    request = urllib.request.Request(base + path, data=json.dumps(body).encode(), headers={
        'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'})
    timeout = 180 if path.endswith('/SpeechSynthesizer') else 55
    with urllib.request.build_opener(NoRedirect).open(request, timeout=timeout) as response:
        return json.load(response)
