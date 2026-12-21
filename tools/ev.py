#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ev.py — 量价趋势事件清单（index.html 的 const EVENTS）读写小工具。

用法:
  python3 tools/ev.py list [--tail N] [--full]
  python3 tools/ev.py add 'YYYY-MM-DD' '标签' tier '说明'

设计约束：index.html 里有 936KB（ECharts）与 1.38MB（rawData）两行超长
压缩代码，任何命令都绝不打印文件原文行——只输出解析出的事件字段。
list 默认输出 <5KB，供自动巡检（cron）直接消费，不炸上下文。
仅用 python3 标准库。
"""
import argparse
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HTML = os.path.join(ROOT, 'index.html')
CHK_DIR = os.path.join(ROOT, '.review-tmp')

# 与现有 76 条逐行同形：两空格缩进、单引号、tier 数字、尾逗号
ENTRY_RE = re.compile(r"^  \['((?:[^'\\]|\\.)*)','((?:[^'\\]|\\.)*)',(\d),'((?:[^'\\]|\\.)*)'\],$")

LIMIT = 4800        # list 输出字节预算（连表头留出余量，硬性 <5KB）
DEFAULT_ROWS = 80   # list 默认最多显示的行数（取数组末尾，即最近追加的）
DESC_MIN = 12       # 说明列人均字节低于此值就整列省略，不挤牙膏


def find_events(lines):
    """定位 const EVENTS=[ 起始行与闭合 ]; 行（0 起始下标）。"""
    for i, ln in enumerate(lines):
        if re.match(r'^const EVENTS\s*=\s*\[\s*$', ln):
            for j in range(i + 1, len(lines)):
                if lines[j].strip().startswith('];'):
                    return i, j
            sys.exit('ev.py: EVENTS 数组缺少闭合 ];，文件疑似损坏，拒绝操作')
    sys.exit('ev.py: 没找到 const EVENTS=[，文件疑似损坏，拒绝操作')


def parse_entries(lines, start, end):
    """解析 (start, end) 之间的条目；返回 (entries, 未解析行数)。"""
    entries, bad = [], 0
    for ln in lines[start + 1:end]:
        m = ENTRY_RE.match(ln)
        if m:
            entries.append(m.groups())
        elif ln.strip():
            bad += 1
    return entries, bad


def read_lines():
    try:
        with open(HTML, encoding='utf-8', newline='') as f:
            content = f.read()
    except OSError as e:
        sys.exit(f'ev.py: 读不了 {HTML}: {e}')
    return content.split('\n')


def trunc(s, k):
    """按字节截断，保证结果 ≤k 字节（含省略号 3 字节），不劈开多字节字符。"""
    b = s.encode('utf-8')
    if len(b) <= k:
        return s
    if k <= 3:
        return ''
    return b[:k - 3].decode('utf-8', 'ignore') + '…'


HEADER_RESERVE = 128  # 表头字节预留（含最长的“未按标准格式解析”提示）


def _bytes(lines):
    return sum(len(x.encode('utf-8')) + 1 for x in lines)


def render(entries, max_rows, full=False):
    """自适应截断，保证输出（连表头）<5KB。

    档位：原样 → 说明列按人均预算截断 → 说明整列省略 → 标签收窄 →
    只留最新的 K 行（最终硬兜底，永远不过 5KB）。
    返回 (行列表, 实际显示的行数)。
    """
    rows = list(entries) if full else entries[-max_rows:]
    n = len(rows)
    if n == 0:
        return [], 0
    budget = LIMIT - HEADER_RESERVE

    full_out = [f'{d} | {t} | {l} | {de}' for d, l, t, de in rows]
    if full or _bytes(full_out) <= budget:
        return full_out, n

    fixed = sum(len(f'{d} | {t} | {l} | '.encode('utf-8')) + 1
                for d, l, t, de in rows)
    per = (budget - fixed) // n
    if per >= DESC_MIN:
        out = [f'{d} | {t} | {l} | {trunc(de, per)}' for d, l, t, de in rows]
        if _bytes(out) <= budget:
            return out, n

    out = [f'{d} | {t} | {l}' for d, l, t, de in rows]
    if _bytes(out) <= budget:
        return out, n

    fixed = sum(len(f'{d} | {t} | '.encode('utf-8')) + 1
                for d, l, t, de in rows)
    per = max((budget - fixed) // n, 4)
    out = [f'{d} | {t} | {trunc(l, per)}' for d, l, t, de in rows]
    if _bytes(out) <= budget:
        return out, n

    # 硬兜底：每行最少 22 字节（日期 10 + “ | ”×2/tier 6 + 标签≈4 + 换行），只留最新的
    keep = max(budget // 22, 1)
    out = [f'{d} | {t} | {trunc(l, 4)}' for d, l, t, de in rows[-keep:]]
    while len(out) > 1 and _bytes(out) > budget:
        out.pop(0)
    return out, len(out)


def cmd_list(args):
    lines = read_lines()
    start, end = find_events(lines)
    entries, bad = parse_entries(lines, start, end)

    max_rows = args.tail if args.tail is not None else DEFAULT_ROWS
    body, shown = render(entries, max_rows, full=args.full)
    head = f'EVENTS 共 {len(entries)} 条'
    if args.full:
        head += ' · 全量'
    else:
        head += f' · 显示末尾 {shown} 条'
    if bad:
        head += f' · 有 {bad} 行未按标准格式解析（需人工检查）'
    print(head)
    for row in body:
        print(row)


def extract_blocks(content):
    """抽出全部 <script> 块正文；结构异常返回 None。"""
    opens = list(re.finditer(r'<script[^>]*>', content))
    closes = list(re.finditer(r'</script>', content))
    if len(opens) != len(closes) or not opens:
        return None
    blocks, prev_end = [], -1
    for o, c in zip(opens, closes):
        if o.start() < prev_end or c.start() < o.end():
            return None
        gt = content.index('>', o.start())
        blocks.append(content[gt + 1:c.start()])
        prev_end = c.end()
    return blocks


def syntax_check(content):
    """对（尚未写入的）文件内容跑 node --check。

    返回 (True, 说明) / (None, 跳过原因) / (False, 失败原因)。
    """
    node = shutil.which('node')
    if not node:
        return None, '无 node，跳过语法检查'
    blocks = extract_blocks(content)
    if blocks is None:
        return None, '<script> 块数或结构异常，跳过语法检查'
    os.makedirs(CHK_DIR, exist_ok=True)
    paths = []
    try:
        for i, b in enumerate(blocks):
            p = os.path.join(CHK_DIR, f'ev-chk-{i}.js')
            with open(p, 'w', encoding='utf-8', newline='') as f:
                f.write(b)
            paths.append(p)
        for i, p in enumerate(paths):
            r = subprocess.run([node, '--check', p],
                               capture_output=True, text=True)
            if r.returncode != 0:
                tail = (r.stderr or r.stdout or '').strip().splitlines()
                detail = tail[-1][:200] if tail else f'exit {r.returncode}'
                return False, f'node --check 第 {i + 1} 块失败: {detail}'
        return True, f'node --check × {len(blocks)} 块全部通过'
    finally:
        for p in paths:
            try:
                os.remove(p)
            except OSError:
                pass


def cmd_add(when, label, tier, desc):
    # —— 参数校验 ——
    try:
        datetime.strptime(when, '%Y-%m-%d')
    except ValueError:
        sys.exit(f'拒绝：日期 {when!r} 不是合法的 YYYY-MM-DD')
    if tier not in ('0', '1', '2'):
        sys.exit(f'拒绝：tier 必须是 0/1/2，收到 {tier!r}（0=里程碑 1=重要 2=次要）')
    label, desc = label.strip(), desc.strip()
    if not label or not desc:
        sys.exit('拒绝：标签与说明都不能为空')
    for name, v in (('标签', label), ('说明', desc)):
        if "'" in v or '\\' in v or '\n' in v or '\r' in v:
            sys.exit(f'拒绝：{name}含引号/反斜杠/换行（保持与现有清单同形，不引入转义）')

    lines = read_lines()
    start, end = find_events(lines)
    entries, _ = parse_entries(lines, start, end)

    # —— 查重：同日 + 同标签 ——
    for d, l, t, de in entries:
        if d == when and l == label:
            print(f'拒绝：同日同标签已存在 → {d} | {t} | {l} | {trunc(de, 60)}')
            sys.exit(1)

    new_line = f"  ['{when}','{label}',{tier},'{desc}'],"
    lines.insert(end, new_line)  # 插在闭合 ]; 之前，数组顺序无关渲染
    new_content = '\n'.join(lines)

    # —— 语法检查通过才落盘（不通过就不写，天然免回滚） ——
    ok, msg = syntax_check(new_content)
    if ok is False:
        print('拒绝写入：' + msg)
        sys.exit(1)

    tmp = HTML + '.ev-tmp'
    with open(tmp, 'w', encoding='utf-8', newline='') as f:
        f.write(new_content)
    os.replace(tmp, HTML)  # 同目录原子替换

    print(f'已追加 EVENTS 第 {len(entries) + 1} 条（index.html 第 {end + 1} 行）:')
    print(f'  {when} | {tier} | {label} | {trunc(desc, 60)}')
    print('语法检查: ' + (msg if ok is None else msg))


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog='ev.py',
        description='量价趋势事件清单读写工具（index.html const EVENTS）')
    sub = parser.add_subparsers(dest='cmd', required=True)

    p_list = sub.add_parser('list', help='紧凑清单，默认最近 80 条、<5KB')
    p_list.add_argument('--tail', type=int, metavar='N',
                        help='只显示数组末尾 N 条（最近追加的）')
    p_list.add_argument('--full', action='store_true',
                        help='全量输出，不做 5KB 截断（人工用，别进 cron）')

    p_add = sub.add_parser('add', help='安全追加一条事件')
    p_add.add_argument('when', metavar='YYYY-MM-DD')
    p_add.add_argument('label', metavar='标签')
    p_add.add_argument('tier', metavar='tier', help='0=里程碑 1=重要 2=次要')
    p_add.add_argument('desc', metavar='说明')

    args = parser.parse_args(argv)
    if args.cmd == 'list':
        if args.tail is not None and args.tail <= 0:
            sys.exit('ev.py: --tail N 的 N 必须 ≥1')
        cmd_list(args)
    else:
        cmd_add(args.when, args.label, args.tier, args.desc)


if __name__ == '__main__':
    main()
