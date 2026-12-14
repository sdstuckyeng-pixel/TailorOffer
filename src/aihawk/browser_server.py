"""Start the visible browser server with a viewport that follows its window."""

from __future__ import annotations

from typing import Any

from invisible_playwright.async_api import InvisiblePlaywright
from invisible_playwright_mcp.cli import main as serve
from invisible_playwright_mcp.mcp import session


class WindowSizedPlaywright(InvisiblePlaywright):
    def _default_context_kwargs(self) -> dict[str, Any]:
        options = super()._default_context_kwargs()
        # The profile's fixed viewport can be larger than the visible Firefox window, clipping the page on the right.
        options.pop("viewport", None)
        options.pop("screen", None)
        options["no_viewport"] = True
        return options


def main() -> None:
    # In this dedicated child process, keep the upstream server's session lifecycle and change only its browser launcher.
    session.InvisiblePlaywright = WindowSizedPlaywright
    serve()


if __name__ == "__main__":
    main()
