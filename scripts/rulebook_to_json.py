#!/usr/bin/env python3
"""构建期工具：把 rules/shanxi/rulebook.source.yaml 转写为 rulebook.json。

两处输出（同一次转写、字节一致）：仓库内 rules/shanxi/rulebook.json（CI 校验锚点）
与包内 src/tianji_power_mcp/rules/shanxi/rulebook.json（随包分发，供运行环境加载）。

设计口径（TRADING_DESIGN.md §4.4）：仓库人工维护 YAML，构建时转 JSON，
运行时 rulebook.py 只读 JSON、不解析 YAML。本脚本是构建/CI 工具，PyYAML
仅在构建/CI 环境安装，不写入 [project].dependencies。

source_notes 转写方案（JSON 无注释）：
- YAML 中带「占位待核对」的行内注释（以及紧邻上方的注释块、序列项的行内注释）
  被收集为明文字符串，写成同级键 ``<字段名>__source_notes``；
- 若字段本身是映射，其注释同样写成该映射父级里的 ``<字段名>__source_notes``，
  不改变原字段的值类型与层级；
- 序列项无法有同级键，其注释并入所属字段名（如 point_map）的 __source_notes；
- YAML 顶层原有的 source / source_notes 字段保持原名原值。

用法：python scripts/rulebook_to_json.py [--check]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

try:
    import yaml
except ImportError as exc:  # pragma: no cover - 构建期依赖缺失的提示路径
    raise SystemExit("需要构建期依赖 PyYAML：pip install pyyaml（开发 .venv / CI）") from exc

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SOURCE = ROOT / "rules" / "shanxi" / "rulebook.source.yaml"
DEFAULT_OUTPUT = ROOT / "rules" / "shanxi" / "rulebook.json"
# 包内副本：随 wheel/sdist 分发，供非 editable 安装后的运行环境加载；
# 与仓库内 JSON 由同一份 YAML 同一次转写写出，保证字节一致（content_hash 不漂移）。
PKG_OUTPUT = ROOT / "src" / "tianji_power_mcp" / "rules" / "shanxi" / "rulebook.json"
MARKER = "占位待核对"
NOTES_SUFFIX = "__source_notes"


def _inline_comment(line: str) -> str:
    """取 # 之后的注释文本；忽略引号内的 #。"""
    quote: str | None = None
    for index, char in enumerate(line):
        if char in ("'", '"'):
            quote = None if quote == char else (quote or char)
        elif char == "#" and quote is None:
            return line[index + 1 :].strip()
    return ""


def _notes_for_key(key_line: int, value_node: yaml.Node, lines: list[str]) -> list[str]:
    notes: list[str] = []
    inline = _inline_comment(lines[key_line])
    if MARKER in inline:
        notes.append(inline)
    # 紧邻上方的注释块（含设计 §5.2 的独立解释行）
    cursor = key_line - 1
    while cursor >= 0 and lines[cursor].lstrip().startswith("#"):
        comment = lines[cursor].lstrip()[1:].strip()
        if MARKER in comment and comment not in notes:
            notes.append(comment)
        cursor -= 1
    # 块序列的行内注释无法挂到元素上，统一并入字段级 source_notes
    if isinstance(value_node, yaml.SequenceNode):
        for item in value_node.value:
            comment = _inline_comment(lines[item.start_mark.line])
            if MARKER in comment and comment not in notes:
                notes.append(comment)
    return notes


def _apply_notes(node: yaml.Node, obj: Any, lines: list[str]) -> None:
    if isinstance(node, yaml.MappingNode):
        for key_node, value_node in node.value:
            key = key_node.value
            if not isinstance(obj, dict) or key not in obj:
                continue
            notes = _notes_for_key(key_node.start_mark.line, value_node, lines)
            if notes and isinstance(key, str) and not key.endswith(NOTES_SUFFIX):
                obj[key + NOTES_SUFFIX] = "；".join(notes)
            _apply_notes(value_node, obj[key], lines)
    elif isinstance(node, yaml.SequenceNode):
        for index, child in enumerate(node.value):
            if index < len(obj):
                _apply_notes(child, obj[index], lines)


def convert(source: Path) -> str:
    text = source.read_text(encoding="utf-8")
    plain = yaml.safe_load(text)
    if not isinstance(plain, dict):
        raise ValueError(f"rulebook 根节点必须是映射：{source}")
    composed = yaml.compose(text)
    if composed is None:
        raise ValueError(f"YAML 为空：{source}")
    _apply_notes(composed, plain, text.splitlines())
    return json.dumps(plain, ensure_ascii=False, indent=2, sort_keys=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--package-output", type=Path, default=PKG_OUTPUT, help="包内分发副本的输出路径")
    parser.add_argument("--check", action="store_true", help="只比对不写盘，不一致时返回 1")
    args = parser.parse_args(argv)

    rendered = convert(args.source)
    outputs = (args.output, args.package_output)
    if args.check:
        for output in outputs:
            existing = output.read_text(encoding="utf-8") if output.is_file() else ""
            if existing != rendered:
                print(f"不一致：{output} 需重新运行 rulebook_to_json.py", file=sys.stderr)
                return 1
            print(f"一致：{output}")
        return 0
    for output in outputs:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(rendered, encoding="utf-8")
        print(f"已生成：{output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
