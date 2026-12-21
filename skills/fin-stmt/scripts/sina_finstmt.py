#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""拉取 A 股上市公司三张财务报表（新浪财经），合并成一张宽表，并留下取数记录。

只用 Python 标准库，不用 pandas、不用 requests。R 版本见课件 inputs/FSsina.R。

用法：
  python scripts/sina_finstmt.py --codes 600550 600192
  python scripts/sina_finstmt.py --codes 600550 --ctrl all --periods 8 --outdir D:/data/fin

规矩：取不到的在日志里写「未取到」，不拿别的数补；原始返回原样存 raw/，不改数。
"""
import argparse
import csv
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime

SINA_URL = ("https://money.finance.sina.com.cn/corp/go.php/vDOWN_{table}"
            "/displaytype/4/stockid/{code}/ctrl/{ctrl}.phtml")
TABLES = {"BS": "BalanceSheet", "PS": "ProfitStatement", "CF": "CashFlow"}
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
           "Referer": "https://money.finance.sina.com.cn/corp/"}
CN_NUM = re.compile(r"^[一二三四五六七八九十]+、\s*")
DATE_OK = re.compile(r"^\d{8}$")
DATE_BAD = re.compile(r"^(19700101|0+)$")
PAREN = re.compile(r"[(（][^()（）]*[)）]")


def fetch(code, table, ctrl, timeout=30, retries=3, backoff=1.5):
    """下载一张表。成功返回 (文本, 'OK')；三次都不行返回 (None, 原因)。"""
    url = SINA_URL.format(table=TABLES[table], code=code, ctrl=ctrl)
    last = "未发起请求"
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
            text = raw.decode("gbk", "replace")
            head = text.split("\n", 1)[0]
            cols = [c.strip() for c in head.split("\t")[1:]]
            periods = [c for c in cols if DATE_OK.match(c) and not DATE_BAD.match(c)]
            if "报表日期" not in head:
                last = "返回的不是报表（限流或被挡）"
            elif len(raw) < 200:
                last = "返回过短（%d 字节）" % len(raw)
            elif not periods:
                last = "未取到（没有报告期列：代码不存在或这张表没数据）"
            else:
                return text, "OK"
        except urllib.error.HTTPError as exc:
            last = "HTTP %s" % exc.code
        except Exception as exc:
            last = "%s: %s" % (type(exc).__name__, exc)
        if attempt < retries:
            time.sleep(backoff * attempt)
    return None, last


def dates_ok(text):
    """返回里是否真有报告期列。新浪对不存在的代码会给一张只有 19700101 的空壳表。"""
    head = text.replace("\r\n", "\n").split("\n", 1)[0]
    cols = [c.strip() for c in head.split("\t")[1:]]
    return any(DATE_OK.match(c) and not DATE_BAD.match(c) for c in cols)


def parse(text, periods=None):
    """TSV 文本 → ({科目: {日期: 数值}}, [日期], 丢弃统计, 行数校验)。"""
    lines = text.replace("\r\n", "\n").split("\n")
    raw_lines = len(lines)
    items, dates, skipped, notes = {}, [], {}, {}

    def drop(key):
        skipped[key] = skipped.get(key, 0) + 1

    for i, ln in enumerate(lines):
        ln = ln.strip()
        if not ln:
            drop("空行")
            continue
        cells = ln.split("\t")
        name = CN_NUM.sub("", cells[0]).strip()
        if i == 0:
            keep = [d for d in cells[1:] if d and not DATE_BAD.match(d)]
            bad = len([d for d in cells[1:] if d and DATE_BAD.match(d)])
            if bad:
                notes["无效期列(19700101)"] = bad
            dates = keep
            drop("表头行")
            continue
        if name == "单位":
            drop("单位行")
            continue
        if len(cells) == 1:
            drop("分组标题行")          # 「流动资产」这类没有数值的分节名
            continue
        if not name:
            drop("空科目名")
            continue
        if name in items:
            drop("同名科目(留首次)")
            continue
        vals = cells[1:]
        row = {}
        for j, d in enumerate(dates):
            v = vals[j].strip() if j < len(vals) else ""
            if not v:
                continue
            try:
                row[d] = float(v.replace(",", ""))
            except ValueError:
                row[d] = v              # 不是数字就原文照录，不替它编
        items[name] = row
    if periods:
        dates = dates[:periods]
        items = {n: {d: v for d, v in row.items() if d in dates} for n, row in items.items()}
    parsed = len(items) + sum(skipped.values())
    check = {"总行数": raw_lines, "已计入": parsed,
             "对得上": "OK" if raw_lines == parsed else "要查（差 %d 行）" % (raw_lines - parsed),
             "列丢弃": json.dumps(notes, ensure_ascii=False)}
    return items, dates, skipped, check


def _norm(name):
    """科目名容错：新浪写「负债和所有者权益(或股东权益)总计」，教材写「负债和所有者权益总计」。"""
    return PAREN.sub("", name).strip()


def by_norm(items):
    out = {}
    for n, rowd in items.items():
        out.setdefault(_norm(n), rowd)
    return out


def reconcile(bs_items, dates, tol=1.0):
    """资产负债表勾稽：左边等于右边，两处对不上就是取错数或改过数。"""
    bs = by_norm(bs_items)
    specs = [
        ("资产总计 = 负债和所有者权益总计", ["资产总计"], ["负债和所有者权益总计"]),
        ("负债合计 + 所有者权益合计 = 负债和所有者权益总计",
         ["负债合计", "所有者权益合计"], ["负债和所有者权益总计"]),
    ]
    out = []
    for label, lefts, rights in specs:
        if any(k not in bs for k in lefts + rights):
            out.append({"校验": label, "报表日期": "-", "差额": "-",
                        "结论": "缺科目，跳过（科目名对不上，看 raw/）"})
            continue
        for d in dates:
            lhs = [bs[k].get(d) for k in lefts]
            rhs = bs[rights[0]].get(d)
            if not all(isinstance(x, float) for x in lhs + [rhs]):
                continue
            diff = round(sum(lhs) - rhs, 2)
            out.append({"校验": label, "报表日期": d, "差额": diff,
                        "结论": "过" if abs(diff) <= tol else "不平，要查"})
    return out


def merge_three(parsed, tag_order=("BS", "PS", "CF")):
    """三张表合成一行列名。两张表里同名的科目，加（BS）（PS）（CF）后缀区分。"""
    seen = {}
    for tag in tag_order:
        for n in parsed[tag]:
            seen.setdefault(n, []).append(tag)
    ambiguous = {n for n, t in seen.items() if len(t) > 1}
    names, renames = [], []
    for tag in tag_order:
        for n in parsed[tag]:
            key = "%s（%s）" % (n, tag) if n in ambiguous else n
            if key in names:
                continue
            names.append(key)
            if key != n:
                renames.append("%s → %s" % (n, key))
    return names, renames, ambiguous


def main():
    ap = argparse.ArgumentParser(description="新浪财经 · 上市公司三张财务报表取数")
    ap.add_argument("--codes", nargs="+", required=True, help="六位股票代码，空格隔开")
    ap.add_argument("--ctrl", default="part", choices=["part", "all"],
                    help="part=最近几期（默认），all=全部历史")
    ap.add_argument("--periods", type=int, help="只留最近 N 期")
    ap.add_argument("--outdir", default="fin_out", help="输出目录，默认 ./fin_out")
    ap.add_argument("--sleep", type=float, default=0.3, help="相邻请求之间停几秒，默认 0.3")
    ap.add_argument("--refresh", action="store_true", help="忽略 raw/ 里的缓存，重新下载")
    args = ap.parse_args()

    outdir = os.path.abspath(args.outdir)
    rawdir = os.path.join(outdir, "raw")
    os.makedirs(rawdir, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    logs, checks, rows, all_names = [], [], [], []

    for code in args.codes:
        parsed, dates_all = {}, []
        for tag in TABLES:
            raw = os.path.join(rawdir, "%s_%s.tsv" % (tag, code))
            if os.path.exists(raw) and not args.refresh:
                text, status = open(raw, encoding="gbk", errors="replace").read(), "缓存"
            else:
                text, status = fetch(code, tag, args.ctrl)
                if text:
                    open(raw, "w", encoding="gbk", errors="replace").write(text)
            rec = {"股票代码": code, "表": "%s(%s)" % (tag, TABLES[tag]), "状态": status,
                   "抓取时间": stamp, "本地文件": "raw/%s_%s.tsv" % (tag, code)}
            if text and not dates_ok(text):
                status = "未取到（没有报告期列：代码不存在或这张表没数据）"
                text = None
            if text:
                items, dates, skipped, check = parse(text, args.periods)
                parsed[tag] = items
                if dates and not dates_all:
                    dates_all = dates
                rec.update({"科目数": len(items), "期数": len(dates),
                            "行数校验": "%s=%s %s" % (check["总行数"], check["已计入"], check["对得上"]),
                            "丢弃": json.dumps(skipped, ensure_ascii=False),
                            "列丢弃": check["列丢弃"]})
                if tag == "BS":
                    checks.extend(reconcile(items, dates))
            logs.append(rec)
            time.sleep(args.sleep)

        ok = {t: parsed.get(t) for t in TABLES if parsed.get(t)}
        if not ok:
            rows.append([code, "未取到"])   # 留一行空壳，让缺的那支在表里看得见
            continue   # 不拿别的数补
        names, renames, ambiguous = merge_three(ok)
        for n in names:
            if n not in all_names:
                all_names.append(n)
        if renames:
            logs.append({"股票代码": code, "表": "跨表重名", "状态": "已加后缀区分",
                         "抓取时间": stamp, "丢弃": "；".join(renames[:12])})
        wide = {}
        for tag, items in ok.items():
            for n, rowd in items.items():
                key = "%s（%s）" % (n, tag) if n in ambiguous else n
                for d, v in rowd.items():
                    wide.setdefault(d, {})[key] = v
        for d in sorted(wide, reverse=True):
            rows.append([code, d] + [wide[d].get(n, "") for n in all_names])

    out_csv = os.path.join(outdir, "finstmt_all.csv")
    with open(out_csv, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh)
        head = ["股票代码", "报表日期"] + all_names
        w.writerow(head)
        for r in rows:
            w.writerow(list(r) + [""] * (len(head) - len(r)))
    out_log = os.path.join(outdir, "取数记录.json")
    json.dump({"生成时间": stamp, "来源": "money.finance.sina.com.cn", "ctrl": args.ctrl,
               "日志": logs, "勾稽校验": checks},
              open(out_log, "w", encoding="utf-8"), ensure_ascii=False, indent=2)

    n_codes = len({r[0] for r in rows if r[1] != "未取到"})
    miss = sorted({r[0] for r in rows if r[1] == "未取到"})
    bad = [l for l in logs if l["状态"] not in ("OK", "缓存", "已加后缀区分")]
    print("取到 %d 支 · 科目 %d 列 · 数据 %d 行 → %s" % (n_codes, len(all_names), len(rows), out_csv))
    print("取数 %d 项，未取到 %d 项%s" % (len([l for l in logs if l["表"] in
          {"BS(BalanceSheet)", "PS(ProfitStatement)", "CF(CashFlow)"}]), len(bad),
          "：" + "；".join("%s %s：%s" % (b["股票代码"], b["表"][:2], b["状态"]) for b in bad) if bad else ""))
    if miss:
        print("整支未取到 %d 支：%s → CSV 里留了「未取到」行，不要手写数字补上" % (len(miss), " ".join(miss)))
    if not n_codes:
        print("一支都没取到，先检查代码位数和网络，再考虑换源 —— 不要手写数字交差。")
    for c in checks[:8]:
        print("勾稽 %s @%s 差额 %s → %s" % (c["校验"], c["报表日期"], c["差额"], c["结论"]))
    print("留痕 → %s（原始返回在 raw/，别动它）" % out_log)
    return 0 if n_codes else 1


if __name__ == "__main__":
    sys.exit(main())
