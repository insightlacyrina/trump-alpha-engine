from __future__ import annotations

import asyncio
import json
from pathlib import Path

from research.registry import STAGES, Candidate, Registry, hypothesis_from_attribution


def register_registry_commands(commands) -> None:
    entry = commands.add_parser("research-registry", help="Research candidate approval and paper-only promotion")
    entry.add_argument("--database", type=Path, default=Path(".data/research_registry.sqlite3"))
    actions = entry.add_subparsers(dest="operation", required=True)
    for operation in ("status", "register", "advance", "rollback", "hypotheses", "experiment"):
        action = actions.add_parser(operation)
        if operation in {"register", "hypotheses", "experiment"}:
            action.add_argument("input", type=Path)
        if operation == "hypotheses":
            action.add_argument("--local-ai", action="store_true")
        if operation == "experiment":
            action.add_argument("dataset", type=Path)
            action.add_argument("--output", required=True, type=Path)
        if operation == "advance":
            action.add_argument("version")
            action.add_argument("stage", choices=STAGES[1:])
            action.add_argument("artifact", type=Path)
        if operation in {"advance", "rollback"}:
            action.add_argument("--reviewer", required=True)
    entry.set_defaults(adaptive_handler=registry_command)


def registry_command(args) -> None:
    if args.operation == "hypotheses":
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
    elif args.operation == "experiment":
        from research.agent import Experiment, run_experiment

        specification = Experiment.model_validate_json(args.input.read_bytes())
        report = asyncio.run(run_experiment(specification, args.dataset))
        with args.output.open("x", encoding="utf-8") as output:
            json.dump(report, output, indent=2, ensure_ascii=False, default=str)
    else:
        args.database.parent.mkdir(parents=True, exist_ok=True)
        with Registry(args.database) as registry:
            if args.operation == "register":
                registry.register(Candidate.model_validate_json(args.input.read_bytes()))
            elif args.operation == "advance":
                registry.advance(args.version, args.stage, args.artifact, actor=args.reviewer)
            elif args.operation == "rollback":
                registry.rollback(actor=args.reviewer)
            report = registry.status()
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
