"""The guarded log-download path behind the ``downloadLogs`` tool.

SPDX-License-Identifier: MIT

The endpoint answers with a redirect to a signed URL, so the download is not a
plain API call the generated tool can make. The path is split by
responsibility, one concern per module:

- ``retention`` - the per-server download registry and its eviction past
  ``MAX_RETAINED_DOWNLOADS``, shutdown reclaim, and temp-file removal.
- ``guard`` - SSRF vetting of the redirect chain (https-only, globally
  routable hosts, fail-closed resolution) and the per-connection network
  backend that dials only the vetted address.
- ``preview`` - the pure text accounting for the bounded preview (line and
  byte caps); no httpx, no os, no I/O.
- ``stream`` - streaming the response body to disk under the total-size cap,
  with typed mid-stream failures.
- ``redirects`` - the unauthenticated redirect-chain fetch, so the API key
  never crosses to a redirect target; one persistent bounded client serves
  every chain for keep-alive reuse.
- ``tool`` - the ``downloadLogs`` entrypoint: temp-file lifecycle, typed error
  mapping, and the payload the tool returns.

Import the surface from here (``from nextdns_mcp.tools.logs import
cleanup_successful_downloads``): ``__all__`` is that supported surface, and
nothing else is part of the package's contract. The internal rebinds below it
are not exports - they stay out of ``__all__`` - but they are still rebinds of
the owning module's names, the same objects and not copies. Only the
downloader is resolved on this package at call time, by ``server``'s
``_delegate_download_logs``. No registry context variable lives here: each
server's ``DownloadRegistry`` and redirect client are owned on its
``ServerResources`` by the composition layer, and
``current_download_registry``/``current_redirect_client_owner`` resolve the
owned objects from the serving server's request resources. Monkeypatching a
rebinding here would not reach the owning module's global; patch the owning
submodule instead.
"""

from ...errors import BODY_SLICE_BYTES
from ...transport import read_body_capped as read_body_capped
from .guard import (
    ALLOWED_DOWNLOAD_HOSTS,
    DownloadRedirectRefusedError,
    check_download_redirect_target,
)
from .preview import DOWNLOAD_PREVIEW_MAX_BYTES, DOWNLOAD_PREVIEW_MAX_LINES
from .redirects import (
    RedirectClientOwner,
    close_redirect_client,
    current_redirect_client_owner,
)
from .retention import (
    MAX_CONCURRENT_DOWNLOADS,
    MAX_IN_FLIGHT_DOWNLOAD_BYTES,
    MAX_RETAINED_DOWNLOADS,
    MAX_UNRECLAIMED_DOWNLOADS,
    DownloadBudgetExceededError,
    DownloadRegistry,
    MissingDownloadRegistryError,
    cleanup_successful_downloads,
    current_download_registry,
    note_successful_download,
    remove_temp_file,
)
from .stream import (
    DownloadTooLargeError,
    settle_task,
    write_stream_to_tempfile,
)
from .tool import (
    download_logs_to_tempfile,
)

__all__ = [
    "ALLOWED_DOWNLOAD_HOSTS",
    "BODY_SLICE_BYTES",
    "DOWNLOAD_PREVIEW_MAX_BYTES",
    "DOWNLOAD_PREVIEW_MAX_LINES",
    "MAX_CONCURRENT_DOWNLOADS",
    "MAX_IN_FLIGHT_DOWNLOAD_BYTES",
    "MAX_RETAINED_DOWNLOADS",
    "MAX_UNRECLAIMED_DOWNLOADS",
    "DownloadBudgetExceededError",
    "DownloadRedirectRefusedError",
    "DownloadRegistry",
    "DownloadTooLargeError",
    "MissingDownloadRegistryError",
    "RedirectClientOwner",
    "check_download_redirect_target",
    "cleanup_successful_downloads",
    "close_redirect_client",
    "current_download_registry",
    "current_redirect_client_owner",
    "download_logs_to_tempfile",
    "note_successful_download",
    "read_body_capped",
    "remove_temp_file",
    "settle_task",
    "write_stream_to_tempfile",
]
