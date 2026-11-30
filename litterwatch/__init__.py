import os as _os

# The packaged app has no system certificate store that Python's OpenSSL can read, so
# point every HTTPS client (aiohttp, urllib) at the certificates bundled with certifi.
# This must run before aiohttp is imported: it builds its SSL context at import time.
try:
    import certifi as _certifi

    _os.environ.setdefault("SSL_CERT_FILE", _certifi.where())
except ImportError:  # running from source without certifi: use the system defaults
    pass

__version__ = "1.0.dev"  # the build sets 1.0.<build number>
