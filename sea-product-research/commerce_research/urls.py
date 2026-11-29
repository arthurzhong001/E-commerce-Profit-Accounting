"""Origin validation shared by platform plugins and browser transports."""
from urllib.parse import urlsplit


def origin(value):
    parsed = urlsplit(value)
    if parsed.username or parsed.password:
        raise ValueError("Credentials in target URLs are not accepted")
    if parsed.scheme != "https" and not (parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1", "::1")):
        raise ValueError("Use HTTPS, or an explicit loopback test origin")
    if not parsed.hostname:
        raise ValueError("Origin requires a host")
    return parsed.scheme.lower() + "://" + parsed.netloc.lower()
