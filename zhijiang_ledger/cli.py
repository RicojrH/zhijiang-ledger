"""枝江记账本统一命令行入口."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import List, Optional

from .auto_reviewer import auto_review_items
from .config import load_config
from .db import LedgerDB
from .gemini_bridge import export_gemini_batches, import_gemini_response
from .llm_extractor import extract_candidates_via_llm
from .local_extractor import extract_candidates_locally
from .matcher import match_fulfillments_from_corpus
from .miner import mine_candidates
from .sync_delta import apply_delta, build_manifest, export_delta
from .updater import audit_ledger_health, backfill_missing_contexts, run_one_click_update


def cmd_init_db(args: argparse.Namespace) -> None:
    cfg = load_config()
    db = LedgerDB(cfg.ledger_db_path)
    print(f"[OK] 已初始化独立欠账库: {db.db_path}")


def cmd_mine(args: argparse.Namespace) -> None:
    cfg = load_config()
    db = LedgerDB(cfg.ledger_db_path)
    tiers = [t.strip() for t in args.tiers.split(",") if t.strip()]
    members = [m.strip() for m in args.members.split(",") if m.strip()] if args.members else None
    print(f"[INFO] 正在以只读模式扫描《枝江数据库》: {cfg.corpus_db_path}")
    res = mine_candidates(
        cfg.corpus_db_path,
        db,
        since_date=args.since,
        until_date=args.until,
        members=members,
        tiers=tiers,
        min_priority=args.min_priority,
        limit_episodes=args.limit,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))


def cmd_export_gemini(args: argparse.Namespace) -> None:
    cfg = load_config()
    db = LedgerDB(cfg.ledger_db_path)
    res = export_gemini_batches(
        db,
        cfg.exports_dir,
        batch_size=args.batch_size,
        max_batches=args.max_batches,
        min_priority=args.min_priority,
        category_hint=args.category,
        member=args.member,
        only_pending=not args.include_exported,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))


def cmd_import_gemini(args: argparse.Namespace) -> None:
    cfg = load_config()
    db = LedgerDB(cfg.ledger_db_path)
    target = Path(args.input)
    files: List[Path] = []
    if target.is_dir():
        for ext in ("*.json", "*.txt", "*.md"):
            files.extend(sorted(target.glob(ext)))
    elif target.is_file():
        files = [target]
    else:
        raise FileNotFoundError(f"找不到导入文件或目录: {target}")

    if not files:
        print(f"[WARN] 目录中未找到可导入文件: {target}")
        return

    for f in files:
        raw = f.read_text(encoding="utf-8")
        res = import_gemini_response(db, raw, source_name=f.name, auto_publish=args.auto_publish)
        print(f"[IMPORTED] {f.name} -> {json.dumps(res, ensure_ascii=False)}")


def cmd_extract_local(args: argparse.Namespace) -> None:
    cfg = load_config()
    db = LedgerDB(cfg.ledger_db_path)
    res = extract_candidates_locally(
        db,
        min_priority=args.min_priority,
        limit=args.limit,
        auto_publish=args.auto_publish,
        dry_run=args.dry_run,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))


def cmd_extract_llm(args: argparse.Namespace) -> None:
    cfg = load_config()
    db = LedgerDB(cfg.ledger_db_path)
    api_key = args.api_key or cfg.llm_api_key
    base_url = args.base_url or cfg.llm_base_url
    model = args.model or cfg.llm_model
    res = extract_candidates_via_llm(
        db,
        api_key=api_key,
        base_url=base_url,
        model=model,
        min_priority=args.min_priority,
        batch_size=args.batch_size,
        limit=args.limit,
        auto_publish=args.auto_publish,
        dry_run=args.dry_run,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))


def cmd_match(args: argparse.Namespace) -> None:
    cfg = load_config()
    db = LedgerDB(cfg.ledger_db_path)
    res = match_fulfillments_from_corpus(cfg.corpus_db_path, db)
    print(json.dumps(res, ensure_ascii=False, indent=2))


def cmd_auto_review(args: argparse.Namespace) -> None:
    cfg = load_config()
    db = LedgerDB(cfg.ledger_db_path)
    res = auto_review_items(
        db,
        cfg.corpus_db_path,
        approve_min_conf=args.min_conf,
        reject_max_conf=args.reject_conf,
        auto_match_fulfillments=not args.no_match,
        dry_run=args.dry_run,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))


def cmd_export_static(args: argparse.Namespace) -> None:
    cfg = load_config()
    db = LedgerDB(cfg.ledger_db_path)
    out = Path(args.output) if args.output else (cfg.project_root / "frontend" / "data" / "ledger_snapshot.json")
    snap = db.export_public_snapshot(out, cfg.meta, project_root=cfg.project_root)
    print(f"[OK] 已导出公开静态快照 ({snap['total']} 条公开欠账) -> {out}")


def cmd_sync_manifest(args: argparse.Namespace) -> None:
    cfg = load_config()
    db = LedgerDB(cfg.ledger_db_path)
    manifest = build_manifest(db)
    print(json.dumps(manifest, ensure_ascii=False, separators=(",", ":")))


def cmd_export_delta(args: argparse.Namespace) -> None:
    cfg = load_config()
    db = LedgerDB(cfg.ledger_db_path)
    remote_manifest = {}
    if args.remote_manifest:
        mpath = Path(args.remote_manifest)
        if mpath.exists():
            raw = mpath.read_text(encoding="utf-8").strip()
            if raw:
                remote_manifest = json.loads(raw)
    res = export_delta(
        db,
        remote_manifest,
        Path(args.out),
        include_deletes=not args.no_deletes,
        max_items=args.max_items,
    )
    print(json.dumps(res, ensure_ascii=False))


def cmd_apply_delta(args: argparse.Namespace) -> None:
    cfg = load_config()
    db = LedgerDB(cfg.ledger_db_path)
    snap_path = cfg.project_root / "frontend" / "data" / "ledger_snapshot.json"
    res = apply_delta(
        db,
        Path(args.delta_file),
        refresh_static=not args.no_static,
        meta=cfg.meta,
        snapshot_path=snap_path,
        project_root=cfg.project_root,
    )
    print(json.dumps(res, ensure_ascii=False))


def cmd_update_all(args: argparse.Namespace) -> None:
    cfg = load_config()
    db = LedgerDB(cfg.ledger_db_path)
    print(f"[START] 枝江记账本一键增量更新流水线（源库: {cfg.corpus_db_path}）")
    res = run_one_click_update(
        db,
        cfg,
        incremental=not args.full,
        since_date=args.since,
        min_priority=args.min_priority,
        export_batch_size=args.batch_size,
        export_max_batches=args.max_batches,
        run_local_extract=not args.no_local_extract,
        run_export_batches=args.with_batches,
        run_export_static=not args.no_static,
    )
    for st in res["steps"]:
        mark = "OK" if st["ok"] else "WARN"
        print(f"  [{mark}] {st['label']} ({st['elapsed_sec']}s): {st['summary']}")
    health_text = "通过 (0 异常)" if res["health"]["healthy"] else f"{res['health']['issues_count']} 处待修"
    print(f"[DONE] 全流程耗时 {res['total_elapsed_sec']}s，健康状态: {health_text}")


def cmd_audit_health(args: argparse.Namespace) -> None:
    cfg = load_config()
    db = LedgerDB(cfg.ledger_db_path)
    if args.fix:
        bf = backfill_missing_contexts(db, cfg.corpus_db_path if cfg.corpus_db_path.exists() else None, dry_run=False)
        print("[FIX]", json.dumps(bf, ensure_ascii=False))
    res = audit_ledger_health(db, cfg.corpus_db_path if cfg.corpus_db_path.exists() else None)
    print(json.dumps(res, ensure_ascii=False, indent=2))


def cmd_serve(args: argparse.Namespace) -> None:
    import uvicorn

    cfg = load_config()
    host = args.host or cfg.host
    port = args.port or cfg.port
    app_target = "backend.app:public_app" if args.public_only else "backend.app:local_app"
    print(f"[SERVE] 枝江记账本启动中 -> http://{host}:{port}/")
    if not args.public_only:
        print(f"[DEBUG] 本地后端运维台 -> http://{host}:{port}/debug")
    uvicorn.run(app_target, host=host, port=port, reload=args.reload)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="zhijiang-ledger", description="枝江记账本 CLI")
    sub = p.add_subparsers(dest="command", required=True)

    sp = sub.add_parser("init-db", help="初始化独立的 ledger.db")
    sp.set_defaults(func=cmd_init_db)

    sp = sub.add_parser("mine", help="只读挖掘《枝江数据库》中的全品类欠账候选片段")
    sp.add_argument("--since", default=None, help="起始日期 YYYY-MM-DD（用于增量挖掘）")
    sp.add_argument("--until", default=None, help="截止日期 YYYY-MM-DD")
    sp.add_argument("--members", default=None, help="限定成员，逗号分隔如 嘉然,乃琳")
    sp.add_argument("--tiers", default="tier1,tier2,tier3", help="召回词层级，默认 tier1,tier2,tier3（可选加 tier4）")
    sp.add_argument("--min-priority", type=int, default=70, help="最低优先级分数，默认 70")
    sp.add_argument("--limit", type=int, default=0, help="最多写入候选数（0=不限）")
    sp.set_defaults(func=cmd_mine)

    sp = sub.add_parser("export-gemini", help="导出可直接粘贴到 Gemini 网页版的批次提示词文件")
    sp.add_argument("--batch-size", type=int, default=25, help="每批候选片段数量，默认 25")
    sp.add_argument("--max-batches", type=int, default=20, help="本次最多导出批次数，默认 20")
    sp.add_argument("--min-priority", type=int, default=75, help="最低优先级门槛，默认 75")
    sp.add_argument("--category", default=None, help="限定品类提示如 song/dance/game")
    sp.add_argument("--member", default=None, help="限定成员如 乃琳")
    sp.add_argument("--include-exported", action="store_true", help="包含已导出的候选")
    sp.set_defaults(func=cmd_export_gemini)

    sp = sub.add_parser("import-gemini", help="导入 Gemini 网页版返回的 JSON 文件或目录")
    sp.add_argument("input", help="JSON/TXT/MD 文件路径，或存放多个返回文件的目录")
    sp.add_argument("--auto-publish", action="store_true", help="导入后直接标记为 owed（默认进入 pending_review 待审队列）")
    sp.set_defaults(func=cmd_import_gemini)

    sp = sub.add_parser("extract-local", help="零 AI 本地规则提取：将高优 pending 候选直接结构化入库")
    sp.add_argument("--min-priority", type=int, default=75, help="最低优先级门槛，默认 75")
    sp.add_argument("--limit", type=int, default=500, help="本次最多扫描候选数，默认 500")
    sp.add_argument("--auto-publish", action="store_true", help="提取后直接公开为 owed（默认交由 auto-review 审校）")
    sp.add_argument("--dry-run", action="store_true", help="仅预览提取结果，不写数据库")
    sp.set_defaults(func=cmd_extract_local)

    sp = sub.add_parser("extract-llm", help="直连 DeepSeek 等 OpenAI 兼容国内大模型批量提取并入库")
    sp.add_argument("--api-key", default=None, help="API Key（默认读取 .env 中的 LLM_API_KEY）")
    sp.add_argument("--base-url", default=None, help="接口地址（默认 https://api.deepseek.com/v1）")
    sp.add_argument("--model", default=None, help="模型名（默认 deepseek-chat）")
    sp.add_argument("--min-priority", type=int, default=75, help="最低优先级门槛，默认 75")
    sp.add_argument("--batch-size", type=int, default=30, help="每次 API 请求打包候选数，默认 30")
    sp.add_argument("--limit", type=int, default=300, help="本次最多扫描候选数，默认 300")
    sp.add_argument("--auto-publish", action="store_true", help="提取后直接公开为 owed（默认交由 auto-review 审校）")
    sp.add_argument("--dry-run", action="store_true", help="仅预览提取结果，不写数据库")
    sp.set_defaults(func=cmd_extract_llm)

    sp = sub.add_parser("match-fulfillments", help="在《枝江数据库》中只读检索疑似已还债成果线索")
    sp.set_defaults(func=cmd_match)

    sp = sub.add_parser("auto-review", help="纯代码自动审校（去重合并 + 高置信自动公开 + BV换源修正 + 自动匹配还债）")
    sp.add_argument("--min-conf", type=float, default=0.85, help="自动通过公开的最低置信度，默认 0.85")
    sp.add_argument("--reject-conf", type=float, default=0.55, help="自动忽略误报的最高置信度，默认 0.55")
    sp.add_argument("--no-match", action="store_true", help="跳过自动还债线索检索")
    sp.add_argument("--dry-run", action="store_true", help="仅预览审校结果，不写数据库")
    sp.set_defaults(func=cmd_auto_review)

    sp = sub.add_parser("export-static", help="导出纯静态 JSON 快照（可直接托管到 Cloudflare Pages / GitHub Pages）")
    sp.add_argument("--output", default=None, help="输出文件路径，默认 frontend/data/ledger_snapshot.json")
    sp.set_defaults(func=cmd_export_static)

    sp = sub.add_parser("sync-manifest", help="导出当前账本的轻量内容签名清单（供增量热同步比对）")
    sp.set_defaults(func=cmd_sync_manifest)

    sp = sub.add_parser("export-delta", help="对比远端清单，导出新增/变动/删除账目的 gzip 增量补丁包")
    sp.add_argument("--remote-manifest", default=None, help="远端 manifest JSON 文件路径（为空则导出全量账目补丁）")
    sp.add_argument("--out", required=True, help="输出增量补丁路径（如 data/tmp_sync/ledger_delta.json.gz）")
    sp.add_argument("--max-items", type=int, default=0, help="单批最多导出条目数（0=不限）")
    sp.add_argument("--no-deletes", action="store_true", help="不包含本地已删除条目的删除指令")
    sp.set_defaults(func=cmd_export_delta)

    sp = sub.add_parser("apply-delta", help="在云端 WAL 模式下热应用增量补丁并自动刷新静态快照（零停服）")
    sp.add_argument("delta_file", help="增量补丁 .json.gz 文件路径")
    sp.add_argument("--no-static", action="store_true", help="跳过自动刷新 frontend/data/ledger_snapshot.json")
    sp.set_defaults(func=cmd_apply_delta)

    sp = sub.add_parser("update-all", help="一键增量更新（零 AI：增量挖掘 + 本地规则提取 + 自动审校与还债匹配 + 刷新快照 + 健康巡检）")
    sp.add_argument("--full", action="store_true", help="全量重扫历史字幕（默认仅增量扫描新入库场次）")
    sp.add_argument("--since", default=None, help="手动指定增量起始日期 YYYY-MM-DD")
    sp.add_argument("--min-priority", type=int, default=70, help="最低候选优先级分数，默认 70")
    sp.add_argument("--batch-size", type=int, default=25, help="每批导出候选数，默认 25")
    sp.add_argument("--max-batches", type=int, default=5, help="本次最多新导出批次数，默认 5")
    sp.add_argument("--no-local-extract", action="store_true", help="关闭零 AI 本地规则提取")
    sp.add_argument("--with-batches", action="store_true", help="额外打包 Gemini 批次文件（默认关闭，纯本地离线运行）")
    sp.add_argument("--no-static", action="store_true", help="不刷新静态快照")
    sp.set_defaults(func=cmd_update_all)

    sp = sub.add_parser("audit-health", help="全库账目健康巡检（检查缺失原因/上下文/还债凭证/日期异常/重复）")
    sp.add_argument("--fix", action="store_true", help="同时自动补全缺失上下文并修复忽略标记")
    sp.set_defaults(func=cmd_audit_health)

    sp = sub.add_parser("serve", help="启动本地 Web 服务（公开欠账站 + 本地审校工作台）")
    sp.add_argument("--host", default=None)
    sp.add_argument("--port", type=int, default=None)
    sp.add_argument("--public-only", action="store_true", help="仅挂载公网只读接口，不开启 /admin")
    sp.add_argument("--reload", action="store_true")
    sp.set_defaults(func=cmd_serve)

    return p


def main(argv: Optional[List[str]] = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
