#!/usr/bin/env python3
"""
把 MFi 凭证还原到指定目录。

两种来源（优先用文件，避免长 base64 粘贴被截断）：
    python3 restore_identity.py App/BundledIdentity identity.zip
    IDENTITY_ZIP_B64=xxxx python3 restore_identity.py App/BundledIdentity
"""
import base64
import io
import os
import sys
import zipfile

WANTED = ("certificate.p7b", "leaf.cer", "private.x963")


def load_zip_bytes(source_path: str | None) -> bytes:
    if source_path:
        if not os.path.isfile(source_path):
            print(f"错误：找不到 {source_path}")
            raise SystemExit(1)
        data = open(source_path, "rb").read()
        print(f"从文件读取：{source_path}（{len(data)} 字节）")
        return data

    raw = os.environ.get("IDENTITY_ZIP_B64", "")
    stripped = "".join(raw.split())

    if not stripped:
        print("错误：既没有 identity.zip 文件，也没有配置 Secret IDENTITY_ZIP_B64")
        raise SystemExit(1)

    non_ascii = [c for c in raw if ord(c) > 127]
    if non_ascii:
        print(f"错误：Secret 里有 {len(non_ascii)} 个非 ASCII 字符（例如「{non_ascii[0]}」）。")
        print("      这说明粘贴进去的不是 base64 字符串。")
        print("      建议直接把 identity.zip 上传到仓库根目录，免去粘贴。")
        raise SystemExit(1)

    if len(stripped) < 1000:
        print(f"错误：Secret 只有 {len(stripped)} 个字符，正常应约 1740 —— 内容被截断了。")
        print("      建议直接把 identity.zip 上传到仓库根目录，免去粘贴。")
        raise SystemExit(1)

    stripped += "=" * ((-len(stripped)) % 4)
    try:
        data = base64.b64decode(stripped, validate=True)
    except Exception as error:                                    # noqa: BLE001
        print(f"错误：IDENTITY_ZIP_B64 解码失败：{error}")
        raise SystemExit(1)
    print(f"从 Secret 解码：{len(data)} 字节")
    return data


def main() -> int:
    dest = sys.argv[1] if len(sys.argv) > 1 else "App/BundledIdentity"
    source = sys.argv[2] if len(sys.argv) > 2 else None

    data = load_zip_bytes(source)

    if len(data) < 200 or data[:2] != b"PK":
        print(f"错误：内容不是有效 zip（{len(data)} 字节）")
        return 1

    os.makedirs(dest, exist_ok=True)
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as error:
        print(f"错误：zip 已损坏：{error}")
        return 1

    with archive:
        names = [n for n in archive.namelist() if not n.endswith("/")]
        print(f"zip 内文件：{names}")
        for name in names:
            base = os.path.basename(name)
            if base in WANTED:
                with archive.open(name) as src, open(os.path.join(dest, base), "wb") as out:
                    out.write(src.read())

    missing = [n for n in WANTED if not os.path.isfile(os.path.join(dest, n))]
    if missing:
        print(f"错误：zip 里缺少 {missing}")
        return 1

    for name in WANTED:
        print(f"{name}: {os.path.getsize(os.path.join(dest, name))} 字节")
    print("OK：三件套齐全")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
