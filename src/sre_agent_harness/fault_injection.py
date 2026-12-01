from dataclasses import dataclass
from typing import Literal

FaultMode = Literal["timeout", "http_500", "corrupt_data"]


@dataclass
class FaultRule:
    tool_name: str
    mode: FaultMode
    remaining_failures: int = 1


class InjectedFaultError(Exception):
    def __init__(self, code: str, retryable: bool, hint: str) -> None:
        super().__init__(hint)
        self.code = code
        self.retryable = retryable
        self.hint = hint


class FaultInjector:
    def __init__(self) -> None:
        self._rules: dict[str, FaultRule] = {}

    def register(self, rule: FaultRule) -> None:
        self._rules[rule.tool_name] = rule

    def clear(self, tool_name: str | None = None) -> None:
        if tool_name is None:
            self._rules.clear()
        else:
            self._rules.pop(tool_name, None)

    def maybe_trigger(self, tool_name: str) -> FaultMode | None:
        rule = self._rules.get(tool_name)
        if rule is None or rule.remaining_failures <= 0:
            return None
        rule.remaining_failures -= 1
        if rule.mode == "timeout":
            raise InjectedFaultError(
                "INJECTED_TIMEOUT",
                True,
                f"Injected transient timeout on {tool_name}; safe to retry.",
            )
        if rule.mode == "http_500":
            raise InjectedFaultError(
                "INJECTED_500",
                True,
                f"Injected transient 500 error on {tool_name}; safe to retry.",
            )
        return "corrupt_data"
