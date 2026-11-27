"""Tool registry: builds the default tool set and maps name -> Tool."""
from __future__ import annotations

from core.types import ToolSpec
from tools.base import Tool
from tools.files import EditFileTool, ListDirTool, ReadFileTool
from tools.shell import RunShellTool
from tools.ssh_tool import SshExecTool
from tools.web_fetch import WebFetchTool
from tools.web_search import WebSearchTool


class Registry:
    def __init__(self, tools: list[Tool]):
        self._by_name = {t.name: t for t in tools}

    def get(self, name: str) -> Tool | None:
        return self._by_name.get(name)

    def specs(self) -> list[ToolSpec]:
        return [t.spec for t in self._by_name.values()]

    def names(self) -> list[str]:
        return list(self._by_name.keys())

    def classify(self, name: str, args: dict) -> str | None:
        """Return 'safe'|'sensitive'|'forbidden' for a known tool, else None."""
        tool = self._by_name.get(name)
        return tool.classify(args) if tool else None


def build_registry() -> Registry:
    return Registry([
        RunShellTool(),
        SshExecTool(),
        ReadFileTool(),
        ListDirTool(),
        EditFileTool(),
        # Web tools — let the agent research like Claude. web_search is keyless
        # (ddgs) and read-only (classify 'safe'); web_fetch has an SSRF guard that
        # pins the validated IP for the connection + an untrusted-content banner,
        # and classifies 'sensitive' so an outbound fetch is gated (egress/exfil).
        WebSearchTool(),
        WebFetchTool(),
    ])
