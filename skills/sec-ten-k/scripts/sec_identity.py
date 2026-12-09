"""Configure the requesting organization and contact for SEC downloads."""
import json
import os
from pathlib import Path
import re
import sys
import tempfile


def contact_file():
    return Path.home() / ".filing-atlas" / "sec-contact.json"


def organization_name(value):
    if not isinstance(value, str) or not value.isascii() or not value.isprintable() or not value.strip():
        raise ValueError("请填写机构的英文名、拼音或常用缩写，使用单行可打印 ASCII 字符。")
    return " ".join(value.split())


def contact_email(value):
    if isinstance(value, str):
        value = value.strip(" ")
        local, _, domain = value.rpartition("@")
        if (re.fullmatch(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+", local)
                and not (local.startswith(".") or local.endswith(".") or ".." in local)
                and re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
                                 r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+", domain)):
            return value
    raise ValueError("请填写可联系的完整邮箱，例如 contact@example.org。")


def configure_contact():
    def ask(prompt, validate):
        while True:
            try:
                return validate(input(prompt))
            except ValueError as error:
                print(error, file=sys.stderr)

    path = contact_file()
    print(f"SEC 下载请求会携带机构和邮箱，配置保存在本机 {path}。")
    org = ask("你的机构（英文名称或缩写）: ", organization_name)
    email = ask("可联系的邮箱: ", contact_email)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
    try:
        temporary.write_text(json.dumps({"organization": org, "email": email}) + "\n", encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return f"{org} {email}"


def resolve_user_agent(explicit=None, *, interactive=False):
    override = explicit or os.getenv("SEC_USER_AGENT") or os.getenv("EDGAR_IDENTITY")
    if override:
        if not isinstance(override, str) or not override.isascii() or not override.isprintable():
            raise ValueError("SEC 联系标识须为单行可打印 ASCII 文本。")
        org, _, email = override.strip().rpartition(" ")
        try:
            organization_name(org)
            contact_email(email.strip("<>()"))
        except ValueError as error:
            raise ValueError("SEC 联系标识请使用“机构英文名 联系邮箱”。") from error
        return override.strip()

    path = contact_file()
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        return f"{organization_name(saved['organization'])} {contact_email(saved['email'])}"
    except FileNotFoundError:
        if interactive:
            return configure_contact()
        raise ValueError("请先运行 python run.py --configure-sec，或设置 SEC_USER_AGENT 为机构名称和联系邮箱。") from None
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError(f"SEC 联系配置 {path} 无效，可运行 python run.py --configure-sec 重新填写。") from error
