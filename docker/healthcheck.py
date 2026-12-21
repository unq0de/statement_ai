"""Container health check. Exits non-zero when /health/ is not OK."""

import os
from urllib.request import Request, urlopen

# Django rejects requests for unknown hosts, so ask for one it accepts.
host = os.environ.get('ALLOWED_HOSTS', '').split(',')[0].strip().lstrip('.')
request = Request('http://127.0.0.1:8001/health/', headers={'Host': host or 'localhost'})
urlopen(request, timeout=5).close()  # noqa: S310 - fixed local URL
