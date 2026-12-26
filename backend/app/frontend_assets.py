"""Serve the frontend bundle behind a prefix-stripping proxy."""

from fastapi.staticfiles import StaticFiles
from starlette.types import Scope


class FrontendStaticFiles(StaticFiles):
    def get_path(self, scope: Scope) -> str:
        # Mount includes the external root in e.g. /meridian/assets, but
        # the proxy already stripped /meridian from the request path.
        # Adjust only the lookup copy, leaving the request URL untouched.
        # A nested asset name can itself begin with the external prefix.
        # The proxy contract always strips it, so never strip it twice.
        if scope["path"].startswith("/assets/"):
            scope = {**scope, "root_path": "/assets"}
        return super().get_path(scope)
