"""The http action: one request, success when the status is the expected one."""

from __future__ import annotations

import ssl
import urllib.error
import urllib.request

from ..errors import DemoError
from . import StageRun


def probe(run: StageRun, spec: dict) -> None:
    url = str(spec["url"])
    expected = spec.get("expect_status", 200)
    expected = set(expected) if isinstance(expected, list) else {expected}
    context = ssl._create_unverified_context() if spec.get("insecure_tls") else None
    request = urllib.request.Request(url, method="GET", headers={"User-Agent": "suse-demo"})
    try:
        with urllib.request.urlopen(request, timeout=15, context=context) as response:
            status = response.status
    except urllib.error.HTTPError as exc:
        status = exc.code
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        run.log.write(f"GET {url}: {exc}\n")
        raise DemoError(f"GET {url}: {getattr(exc, 'reason', exc)}") from None
    run.log.write(f"GET {url}: {status}\n")
    if status not in expected:
        raise DemoError(f"GET {url} returned {status}, expected {sorted(expected)}")
