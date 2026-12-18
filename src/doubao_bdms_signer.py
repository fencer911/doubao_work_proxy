#!/usr/bin/env python3
"""Stateful Python wrapper around the recovered DoubaoWork FID 150 signer."""

from __future__ import annotations

import argparse
import json
import random
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO


WORK_DIR = Path(__file__).resolve().parent.parent / "work"
if str(WORK_DIR) not in sys.path:
    sys.path.insert(0, str(WORK_DIR))

from doubao_bdms_primitives import Fid150Context, fid150_sign, fnv1a_utf16  # noqa: E402


@dataclass(frozen=True)
class SigningProfile:
    salt: str
    browser_name: str
    state_word: int
    signal_word: int
    integrity: list[int]
    tamper_byte: int
    own_permission_granted: bool
    own_permission_readonly: bool
    proto_permission_granted: bool
    proto_permission_readonly: bool
    environment: dict[str, Any]

    @classmethod
    def from_mapping(cls, value: dict[str, Any]) -> "SigningProfile":
        permissions = value["permissions"]
        return cls(
            salt=str(value.get("salt", "dhzx")),
            browser_name=str(value["browser_name"]),
            state_word=int(value["state_word"]),
            signal_word=int(value["signal_word"]),
            integrity=[int(item) for item in value["integrity"]],
            tamper_byte=int(value["tamper_byte"]),
            own_permission_granted=bool(permissions["own_granted"]),
            own_permission_readonly=bool(permissions["own_readonly"]),
            proto_permission_granted=bool(permissions["proto_granted"]),
            proto_permission_readonly=bool(permissions["proto_readonly"]),
            environment=dict(value["environment"]),
        )

    def to_mapping(self) -> dict[str, Any]:
        return {
            "salt": self.salt,
            "browser_name": self.browser_name,
            "state_word": self.state_word,
            "signal_word": self.signal_word,
            "integrity": self.integrity,
            "tamper_byte": self.tamper_byte,
            "permissions": {
                "own_granted": self.own_permission_granted,
                "own_readonly": self.own_permission_readonly,
                "proto_granted": self.proto_permission_granted,
                "proto_readonly": self.proto_permission_readonly,
            },
            "environment": self.environment,
        }


class DoubaoBogusSigner:
    """Keep the FID 150 request counter while signing successive requests."""

    def __init__(
        self,
        profile: SigningProfile,
        *,
        counter: int = 0,
        random_source: random.Random | random.SystemRandom | None = None,
    ) -> None:
        self.profile = profile
        self.counter = counter
        self.random_source = random_source or random.SystemRandom()

    def sign(
        self,
        *,
        query: str,
        body: str,
        user_agent: str,
        page_id: int,
        aid: int,
        sdk_version: str = "1.0.1.20-alpha.14",
        now_ms: int | None = None,
        previous_timestamp: int | None = None,
        vendor_ink: int | None = None,
        random_values: list[float] | None = None,
    ) -> tuple[str, int]:
        current = int(time.time() * 1000) if now_ms is None else int(now_ms)
        previous = current if previous_timestamp is None else int(previous_timestamp)
        ink = current - 1 if vendor_ink is None else int(vendor_ink)
        values = random_values or [self.random_source.random() for _ in range(128)]
        counter_before = self.counter
        self.counter += 1
        context = Fid150Context(
            salt=self.profile.salt,
            now_ms=current,
            previous_timestamp=previous,
            counter_before=counter_before,
            browser_name=self.profile.browser_name,
            state_word=self.profile.state_word,
            signal_word=self.profile.signal_word,
            integrity=self.profile.integrity,
            vendor_ink=ink,
            tamper_byte=self.profile.tamper_byte,
            own_permission_granted=self.profile.own_permission_granted,
            own_permission_readonly=self.profile.own_permission_readonly,
            proto_permission_granted=self.profile.proto_permission_granted,
            proto_permission_readonly=self.profile.proto_permission_readonly,
            environment=self.profile.environment,
            random_values=values,
        )
        return fid150_sign(
            query,
            body,
            user_agent,
            page_id,
            aid,
            sdk_version,
            context,
        )


def _full_from_parity_log(path: Path) -> dict[str, Any]:
    result = None
    for line in path.read_text(encoding="utf-8").splitlines():
        record = json.loads(line)
        if record.get("event") == "parity_result":
            result = record["results"]["full"]
    if result is None:
        raise ValueError("full parity context not found")
    return result


def profile_from_parity_log(path: Path) -> SigningProfile:
    result = _full_from_parity_log(path)["context"]
    permissions = result["permissions"]
    salt = "".join(chr(unit) for unit in result["saltCodeUnits"])
    return SigningProfile(
        salt=salt,
        browser_name=result["browserName"],
        state_word=result["stateWord"],
        signal_word=result["signalWord"],
        integrity=result["integrity"],
        tamper_byte=result["tamperByte"],
        own_permission_granted=permissions["ownGranted"],
        own_permission_readonly=permissions["ownReadonly"],
        proto_permission_granted=permissions["protoGranted"],
        proto_permission_readonly=permissions["protoReadonly"],
        environment=result["environment"],
    )


def _read_json(path: str) -> dict[str, Any]:
    stream: TextIO
    if path == "-":
        stream = sys.stdin
        value = json.load(stream)
    else:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("input must be a JSON object")
    return value


def _selftest() -> None:
    log_path = WORK_DIR / "bdms-helper-parity-20260927.jsonl"
    full = _full_from_parity_log(log_path)
    raw_context = full["context"]
    profile = profile_from_parity_log(log_path)
    signer = DoubaoBogusSigner(
        profile,
        counter=raw_context["counterBefore"],
        random_source=random.Random(1),
    )
    signature, random_count = signer.sign(
        query="alpha=1&msToken=fixed",
        body="{}",
        user_agent="Fixed-UA",
        page_id=26930,
        aid=1044603,
        now_ms=full["nowMs"],
        previous_timestamp=raw_context["previousTimestamp"],
        vendor_ink=raw_context["vendorInk"],
        random_values=[(index + 1) / 257 for index in range(128)],
    )
    assert random_count == full["randomCount"]
    assert len(signature) == full["signatureLength"]
    assert fnv1a_utf16(signature) == full["signatureFnv1a"]
    assert signer.counter == raw_context["counterBefore"] + 1


def main() -> None:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)

    profile_parser = subparsers.add_parser("profile-from-log")
    profile_parser.add_argument("path", type=Path)

    sign_parser = subparsers.add_parser("sign")
    sign_parser.add_argument("--input", default="-")

    subparsers.add_parser("selftest")
    args = parser.parse_args()

    if args.command == "profile-from-log":
        profile = profile_from_parity_log(args.path)
        print(json.dumps(profile.to_mapping(), ensure_ascii=False, separators=(",", ":")))
        return
    if args.command == "selftest":
        _selftest()
        print("selftest: ok")
        return

    request = _read_json(args.input)
    profile = SigningProfile.from_mapping(request["profile"])
    signer = DoubaoBogusSigner(profile, counter=int(request.get("counter", 0)))
    signature, random_count = signer.sign(
        query=str(request["query"]),
        body=str(request.get("body", "")),
        user_agent=str(request["user_agent"]),
        page_id=int(request["page_id"]),
        aid=int(request["aid"]),
        sdk_version=str(request.get("sdk_version", "1.0.1.20-alpha.14")),
        now_ms=request.get("now_ms"),
        previous_timestamp=request.get("previous_timestamp"),
        vendor_ink=request.get("vendor_ink"),
        random_values=request.get("random_values"),
    )
    print(
        json.dumps(
            {
                "a_bogus": signature,
                "length": len(signature),
                "random_count": random_count,
                "next_counter": signer.counter,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
    )


if __name__ == "__main__":
    main()
