"""URL validation shared by the catalog reader and local editor."""
from urllib.parse import urlsplit


def url(value):
    if not isinstance(value, str):
        raise ValueError("URL inválida.")
    value = value.strip().rstrip("/")
    parts = urlsplit(value)
    if (len(value) > 1000 or any(c.isspace() or c in '\\\"$' for c in value)
            or parts.scheme not in {"http", "https"} or not parts.hostname
            or parts.username is not None or parts.query or parts.fragment):
        raise ValueError("Informe uma URL HTTP(S) sem credenciais, parâmetros ou fragmento.")
    return value
