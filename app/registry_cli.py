from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path

from quant.calendar import utc
from research.governance import GatePolicy
from research.registry import STAGES, Candidate, Registry, hypothesis_from_attribution, load_reviewer_key


def register_registry_commands(commands) -> None:
    entry = commands.add_parser(
        "research-registry", help="Review independently verified paper strategy gates"
    )
    entry.add_argument("--database", type=Path, default=Path(".data/research_registry.sqlite3"))
    actions = entry.add_subparsers(dest="operation", required=True)
    operations = (
        "status",
        "enroll-reviewer",
        "register",
        "evaluate",
        "advance",
        "rollback",
        "hypotheses",
        "experiment",
    )
    for operation in operations:
        action = actions.add_parser(operation)
        if operation in {"register", "hypotheses", "experiment"}:
            action.add_argument("input", type=Path)
        if operation == "hypotheses":
            action.add_argument("--local-ai", action="store_true")
        if operation == "experiment":
            action.add_argument("dataset", type=Path)
            action.add_argument("--output", required=True, type=Path)
        if operation in {"advance", "evaluate"}:
            action.add_argument("version")
            action.add_argument("stage", choices=STAGES[1:])
            action.add_argument("--as-of", help="A cutoff for the observed forward shadow interval")
        if operation == "advance":
            action.add_argument(
                "artifact", type=Path, nargs="?", help="Optional independently computed report"
            )
        if operation == "evaluate":
            action.add_argument("--output", type=Path, help="Write a report to a new file")
        if operation in {"enroll-reviewer", "register", "advance", "rollback"}:
            action.add_argument("--reviewer", required=operation != "register")
            action.add_argument("--review-key", type=Path, required=operation != "register")
        if operation == "register":
            action.add_argument("--dataset", type=Path)
            action.add_argument("--split", type=Path)
            action.add_argument("--policy", type=Path)
    entry.set_defaults(adaptive_handler=registry_command)


def _write_report(path: Path, report: dict) -> None:
    with path.open("x", encoding="utf-8") as output:
        json.dump(report, output, indent=2, ensure_ascii=False, allow_nan=False, default=str)
        output.write("\n")


def _hypotheses(args) -> dict:
    evidence = json.loads(args.input.read_text(encoding="utf-8"))
    report = hypothesis_from_attribution(evidence)
    if args.local_ai:
        from common.config import Settings
        from common.local import LocalModel, LocalUnavailable
        from research.agent import propose

        settings = Settings()
        model = LocalModel(settings.llama_bin, settings.llama_model, settings.llama_gpu_layers)
        try:
            proposal = asyncio.run(propose(model, evidence))
            report["local_ai"] = proposal.model_dump(mode="json")
        except LocalUnavailable:
            report["local_ai_status"] = "local_model_unavailable"
    return report


def _operation(args) -> dict:
    if args.operation == "hypotheses":
        return _hypotheses(args)
    if args.operation == "experiment":
        from research.agent import Experiment, run_experiment

        specification = Experiment.model_validate_json(args.input.read_bytes())
        report = asyncio.run(run_experiment(specification, args.dataset))
        _write_report(args.output, report)
        return report
    args.database.parent.mkdir(parents=True, exist_ok=True)
    with Registry(args.database) as registry:
        if args.operation == "evaluate":
            report = registry.evaluate(
                args.version, args.stage, as_of=utc(args.as_of) if args.as_of else None
            )
            if args.output:
                _write_report(args.output, report)
            return report
        actor = getattr(args, "reviewer", None)
        key_path = getattr(args, "review_key", None)
        key = load_reviewer_key(key_path) if key_path is not None else None
        if args.operation == "enroll-reviewer":
            registry.enroll_reviewer(actor, key)
        elif args.operation == "register":
            policy = (
                GatePolicy.model_validate_json(args.policy.read_bytes()) if args.policy is not None else None
            )
            registry.register(
                Candidate.model_validate_json(args.input.read_bytes()),
                dataset_path=args.dataset,
                split_path=args.split,
                policy=policy,
                actor=actor,
                reviewer_key=key,
            )
        elif args.operation == "advance":
            registry.advance(
                args.version,
                args.stage,
                args.artifact,
                actor=actor,
                reviewer_key=key,
                as_of=utc(args.as_of) if args.as_of else None,
            )
        elif args.operation == "rollback":
            registry.rollback(actor=actor, reviewer_key=key)
        return registry.status()


def registry_command(args) -> None:
    try:
        report = _operation(args)
        print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False, default=str))
    except (OSError, sqlite3.Error, TypeError, ValueError) as exc:
        raise SystemExit(f"Registry error: {exc}") from exc
