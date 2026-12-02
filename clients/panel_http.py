"""Control panel transport: the capture server's HTTP API.

    server_get / server_post   the capture server   (SERVER_URL; /config)

Blocking urllib calls, meant for the panel's worker threads - never the Tk
main loop. The base URL is read from panel_settings on every call, so a test
can point the panel somewhere else without re-importing it.
"""

import json
import urllib.error
import urllib.request

import panel_settings as settings


def server_get(path, timeout=3):
    """GET from the capture server. Raises on any failure - the caller's
    "server unreachable" state is built from the exception."""
    with urllib.request.urlopen(settings.HTTP_URL + path, timeout=timeout) as r:
        return json.loads(r.read())


def server_post(path, payload, timeout=10):
    """POST JSON to the capture server -> (doc, error_detail).

    An HTTP error comes back as its `detail` text, which is what the panel
    shows; a connection failure still raises.
    """
    data = json.dumps(payload).encode()
    req = urllib.request.Request(settings.HTTP_URL + path, data=data, method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read()), None
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        try:
            return None, json.loads(body).get("detail", body)
        except ValueError:
            return None, body
