"""Validation and encryption for the dedicated employee identifier fields."""
import os
import re
from datetime import date
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException

from app.core.obys_runtime import _vault_key

_CENTURIES = dict.fromkeys("90", 1800) | dict.fromkeys("1256", 1900) | dict.fromkeys("3478", 2000)
_INPUT = re.compile(r"([0-9]{6})-?([0-9]{7})")
MASKED = re.compile(r"[0-9]{6}-[0-9]\*{6}")


def parse(value: Any) -> tuple[str, date]:
    match = _INPUT.fullmatch(value.strip()) if isinstance(value, str) else None
    if match:
        front, back = match.groups()
        try:
            birth = date(_CENTURIES[back[0]] + int(front[:2]), int(front[2:4]), int(front[4:]))
            return f"{front}-{back}", birth
        except ValueError:
            pass
    raise HTTPException(400, "주민등록번호 13자리와 생년월일을 확인하십시오")


def _vault() -> Fernet:
    key = _vault_key(os.environ)
    if key is None:
        raise HTTPException(409, "주민등록번호 암호화 키를 사용할 수 없습니다")
    return Fernet(key)


def encrypt(number: str) -> dict[str, str]:
    return {
        "resident_no_enc": _vault().encrypt(number.encode("ascii")).decode("ascii"),
        "resident_no_masked": number[:8] + "******",
    }


def decrypt(ciphertext: str) -> str:
    try:
        return _vault().decrypt(ciphertext.encode("ascii")).decode("ascii")
    except (InvalidToken, UnicodeError, AttributeError):
        raise HTTPException(409, "저장된 주민등록번호를 확인할 수 없습니다") from None


def masked(value: Any) -> str:
    return value if isinstance(value, str) and MASKED.fullmatch(value) else ""


def without_ciphertext(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: without_ciphertext(item) for key, item in value.items() if key != "resident_no_enc"}
    if isinstance(value, list):
        return [without_ciphertext(item) for item in value]
    return value


def reject_duplicate(value: Any, number: str) -> None:
    """Reject a submitted identifier copied into another persisted field."""
    if isinstance(value, dict):
        for key, item in value.items():
            reject_duplicate(key, number)
            reject_duplicate(item, number)
    elif isinstance(value, (list, tuple)):
        for item in value:
            reject_duplicate(item, number)
    elif isinstance(value, (str, int)):
        candidate = str(value)
        if number in candidate or number.replace("-", "") in candidate:
            raise HTTPException(400, "주민등록번호는 전용 입력란에만 입력하십시오")
