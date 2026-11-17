from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable


ROLE_LABELS = {
    "employee": "公司员工",
    "supplier": "供应商",
    "unknown": "待确认",
    "system": "系统记录",
}


@dataclass(frozen=True)
class Person:
    person_id: str
    display_name: str
    role: str
    aliases: tuple[str, ...] = ()
    is_current_user: bool = False

    @property
    def role_label(self) -> str:
        return ROLE_LABELS.get(self.role, self.role)

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.person_id,
            "name": self.display_name,
            "role": self.role,
            "role_label": self.role_label,
            "aliases": list(self.aliases),
            "is_current_user": self.is_current_user,
        }


def _clean(value: object) -> str:
    return re.sub(r"\s+", "", str(value or "")).casefold()


def _slug(value: str) -> str:
    value = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", "-", value).strip("-")
    return value.casefold() or "unknown"


def _label_name(value: object) -> str:
    """Extract the person portion from labels such as ``示例供应商e769``."""
    text = str(value or "").strip()
    if "@" in text:
        text = text.split("@", 1)[0].strip()
    return text


_PARENTHESIZED_EMPLOYEE = re.compile(
    r"[A-Za-z][A-Za-z ._-]{0,30}[（(][^（）()]*[\u4e00-\u9fff][^（）()]*[）)]"
)

# WeCom room ids / unresolved internal ids: 30+ chars, no spaces, no CJK.
_RAW_ID = re.compile(r"[A-Za-z0-9_-]{24,}")


class ParticipantRegistry:
    """Configurable employee/supplier directory used for all report grouping.

    The archive payload does not always carry a sender on nested chatrecord
    items.  We therefore keep explicit identity matches separate from
    low-confidence text mentions, and surface unresolved names as unknown
    instead of guessing a supplier or employee.
    """

    def __init__(self, config: dict[str, Any]):
        self.config = config
        self.current_user = self._person_from(config.get("current_user"), "current_user", "employee", True)
        self.people: list[Person] = [self.current_user]
        for item in config.get("employees") or []:
            self.people.append(self._person_from(item, "employee", "employee", False))
        # 数据组：内部员工，岗位是数据。role 仍按 employee 处理，
        # 以保持「内外部」判断逻辑不变（那是看有没有 supplier，不看部门）。
        for item in config.get("data") or []:
            self.people.append(self._person_from(item, "data", "employee", False))
        # Internal departments with their own target role.
        for item in config.get("operations") or []:
            self.people.append(self._person_from(item, "operations", "operations", False))
        for item in config.get("developers") or []:
            self.people.append(self._person_from(item, "developer", "developer", False))
        # Colleagues outside the three working roles: internal, not a supplier,
        # but not yet assigned to development / operations / data.
        for item in config.get("colleagues") or []:
            self.people.append(self._person_from(item, "colleague", "colleague", False))
        for item in config.get("suppliers") or []:
            self.people.append(self._person_from(item, "supplier", "supplier", False))
        # Keep the first configured person for an alias and avoid accidental
        # collisions when an employee and supplier share a short name.
        self._aliases: dict[str, Person] = {}
        for person in self.people:
            for alias in (person.display_name, *person.aliases):
                key = _clean(alias)
                if key and key not in self._aliases:
                    self._aliases[key] = person
        self._match_aliases = sorted(self._aliases, key=len, reverse=True)

    @staticmethod
    def _person_from(value: Any, default_id: str, default_role: str, current: bool) -> Person:
        if isinstance(value, str):
            value = {"name": value}
        value = value if isinstance(value, dict) else {}
        name = str(value.get("name") or value.get("display_name") or default_id)
        aliases = tuple(str(x) for x in (value.get("aliases") or []) if str(x).strip())
        person_id = str(value.get("id") or _slug(name))
        return Person(person_id, name, str(value.get("role") or default_role), aliases, current)

    @classmethod
    def from_file(cls, path: Path) -> "ParticipantRegistry":
        data = json.loads(path.read_text(encoding="utf-8"))
        return cls(data)

    def resolve(self, value: object) -> Person:
        # WeChat contacts carry a remark such as "示例供应商0c13" or "示例供应商e769".
        # They are external regardless of the name, so this check runs before
        # the employee directory: a supplier whose English name collides with a
        # colleague must never be picked up as that colleague.
        raw_text = str(value or "").strip()
        if "@" in raw_text:
            return Person(f"supplier:{_slug(raw_text)}", raw_text, "supplier")
        key = _clean(value)
        if key in self._aliases:
            return self._aliases[key]
        label_key = _clean(_label_name(value))
        if label_key in self._aliases:
            return self._aliases[label_key]
        inferred = self.infer(value)
        if inferred is not None:
            return inferred
        fallback = self.infer_fallback(value)
        if fallback is not None:
            return fallback
        return Person(f"unknown:{_slug(str(value))}", str(value or "未标注"), "unknown")

    def infer(self, value: object) -> Person | None:
        """Apply safe, user-configured naming heuristics after exact aliases.

        Employees are named ``English(中文)`` in both group and 1:1 chats.
        Both half-width ``()`` and full-width ``（）`` brackets occur in real
        WeCom nicknames, so both are accepted.
        """
        text = str(value or "").strip()
        pattern = str((self.config.get("heuristics") or {}).get("employee_parenthesized_name") or "")
        if pattern == "english_name_with_chinese_parentheses" and _PARENTHESIZED_EMPLOYEE.match(text):
            return Person(f"employee:{_slug(text)}", text, "employee")
        return None

    def infer_fallback(self, value: object) -> Person | None:
        """Anyone not named like an employee is treated as a supplier.

        The operator's rule: employee nicknames carry a Chinese name in
        brackets; everything else in these chats is a supplier.  Unparsed
        senders (empty or a raw room id) stay unknown instead of being
        mislabelled.
        """
        text = str(value or "").strip()
        if not text:
            return None
        if _RAW_ID.fullmatch(text):
            return None
        if any(word in text for word in ("机器人", "系统消息", "企业微信团队")):
            return Person(f"system:{_slug(text)}", text, "system")
        return Person(f"supplier:{_slug(text)}", text, "supplier")

    def match_known(self, value: object) -> Person | None:
        key = _clean(value)
        return self._aliases.get(key) or self._aliases.get(_clean(_label_name(value)))

    def extract_known(self, text: str) -> list[Person]:
        text_key = _clean(text)
        found: list[Person] = []
        seen: set[str] = set()
        for alias in self._match_aliases:
            if alias and alias in text_key:
                person = self._aliases[alias]
                if person.person_id not in seen:
                    seen.add(person.person_id)
                    found.append(person)
        return found

    def extract_text_tokens(self, text: str) -> list[str]:
        """Extract likely @mentions/quoted names for unresolved review.

        These tokens are intentionally not assigned a role.  The user can add
        an alias to participants.json and rerun the process command.
        """
        if not text:
            return []
        patterns = [
            r"@([^\s，,。！？!?：:；;、)）\]]+)",
            r"[“\"']\s*([^\n：:]{1,40})\s*[：:]",
        ]
        found: list[str] = []
        for pattern in patterns:
            for match in re.findall(pattern, text):
                token = str(match).strip().strip("@")
                # A quoted form such as Member86ba5(廖亚楠) may contain a configured
                # alias without being an exact alias itself.
                if token and token not in found and not self.match_known(token) and not self.infer(token) and not self.extract_known(token):
                    found.append(token)
        return found

    def extract_at_mentions(self, text: str) -> tuple[list[Person], list[str]]:
        """Return identities explicitly preceded by @ and unresolved tokens."""
        people: list[Person] = []
        unresolved: list[str] = []
        for match in re.findall(r"@([^\s，,。！？!?：:；;、)）\]]+)", text or ""):
            token = str(match).strip().strip("@")
            known = self.match_known(token) or self.infer(token)
            if known:
                if known.person_id not in {person.person_id for person in people}:
                    people.append(known)
            elif token and token not in unresolved:
                unresolved.append(token)
        return people, unresolved

    def people_from_values(self, values: Iterable[object]) -> list[Person]:
        found: list[Person] = []
        seen: set[str] = set()
        for value in values:
            if not value:
                continue
            person = self.resolve(value)
            if person.person_id not in seen:
                seen.add(person.person_id)
                found.append(person)
        return found

    def role_summary(self, people: Iterable[Person]) -> str:
        roles = {person.role for person in people}
        if not roles:
            return "unknown"
        order = {"employee": 0, "supplier": 1, "unknown": 2, "system": 3}
        return "+".join(sorted(roles, key=lambda role: order.get(role, 99)))

    def role_label(self, people: Iterable[Person]) -> str:
        roles = {person.role for person in people}
        if roles == {"employee"}:
            return "公司员工"
        if roles == {"supplier"}:
            return "供应商"
        if not roles:
            return "待确认"
        return "混合/待确认"

    def to_dict(self) -> dict[str, Any]:
        return {
            "current_user": self.current_user.as_dict(),
            "people": [person.as_dict() for person in self.people],
        }


def role_label(role: str) -> str:
    return ROLE_LABELS.get(role, role)

