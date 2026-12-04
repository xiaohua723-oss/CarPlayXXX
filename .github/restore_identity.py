#!/usr/bin/env python3
"""
从环境变量 IDENTITY_ZIP_B64 还原 MFi 凭证到指定目录。

用法：
    IDENTITY_ZIP_B64=xxxx python3 restore_identity.py App/BundledIdentity

特性：容忍被折行/带空白的粘贴；解码失败时给出可读提示；只释放三个白名单文件。
"""
import base64
import io
import os
import sys
import zipfile

WANTED = ("certificate.p7b", "leaf.cer", "private.x963")


def main() -> int:
    dest = sys.argv[1] if len(sys.argv) > 1 else "App/BundledIdentity"
    raw = os.environ.get("IDENTITY_ZIP_B64", "")

    s = "".join(raw.split())
    if not s:
        print("错误：未配置 Secret IDENTITY_ZIP_B64")
        return 1
    s += "=" * ((-len(s)) % 4)

    try:
        data = base64.b64decode(s, validate=True)
    except Exception as error:                                    # noqa: BLE001
        print(f"错误：IDENTITY_ZIP_B64 解码失败：{error}")
        print(f"      原始长度 {len(raw)}，去空白后 {len(s)}（正常约 1740 字符）")
        print("      说明 Secret 内容被截断，请重新生成并一次性粘贴整行。")
        return 1

    if len(data) < 200 or data[:2] != b"PK":
        print(f"错误：解出的内容不是有效 zip（{len(data)} 字节），请重新生成 Secret。")
        return 1

    os.makedirs(dest, exist_ok=True)
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as error:
        print(f"错误：zip 已损坏：{error}")
        return 1

    with archive:
        names = [name for name in archive.namelist() if not name.endswith("/")]
        print(f"zip 内文件：{names}")
        for name in names:
            base = os.path.basename(name)
            if base in WANTED:
                with archive.open(name) as source, open(os.path.join(dest, base), "wb") as target:
                    target.write(source.read())

    missing = [name for name in WANTED if not os.path.isfile(os.path.join(dest, name))]
    if missing:
        print(f"错误：zip 里缺少 {missing}")
        return 1

    for name in WANTED:
        print(f"{name}: {os.path.getsize(os.path.join(dest, name))} 字节")
    print("OK：三件套齐全")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
