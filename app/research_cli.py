from __future__ import annotations

import asyncio
import json
from dataclasses import asdict
from datetime import timedelta

from quant.calendar import utc


def research_command(args):
    if args.action == "export-quotes":
        from research.pit import PointInTimeStore

        with PointInTimeStore(args.input) as store:
            return asdict(store.export_quotes_parquet(
                args.output, utc(args.start), utc(args.end), as_of=utc(args.as_of),
            ))
    if args.action == "seal":
        from research.validation import seal

        return seal(args.input, args.output, utc(args.validation_at), utc(args.test_at),
                    as_of=utc(args.as_of) if args.as_of else None)
    if args.action == "validate":
        from research.validation import locked, matched_trials, parameter_grid, purged_folds, walk_forward

        manifest, partitions = locked(args.input, args.output)
        train = parameter_grid(partitions["training"], (.55, .65, .75, .85))
        chosen = max((item for item in train if item["eligible"]), key=lambda row: row["mean_net"], default=None)
        result = {"manifest": manifest, "training_grid": train,
                  "sizes": {key: len(rows) for key, rows in partitions.items()},
                  "validation": None, "locked_test": None}
        research_rows = partitions["training"] + partitions["validation"]
        result["walk_forward"] = []
        for training, holdout in walk_forward(research_rows, timedelta(days=90), timedelta(days=30),
                                              timedelta(days=1)):
            grid = parameter_grid(training, (.55, .65, .75, .85))
            cutoff = max((item for item in grid if item["eligible"]), key=lambda item: item["mean_net"], default=None)
            if cutoff:
                result["walk_forward"].append({
                    "train_n": len(training), "test_n": len(holdout), "threshold": cutoff["threshold"],
                    "result": matched_trials(holdout, cutoff["threshold"], costs=(0, .001), latency_seconds=0),
                })
        result["purged_folds"] = [
            {"training": len(a), "test": len(b)} for a, b in purged_folds(research_rows)
        ] if len(research_rows) >= 5 else []
        if chosen:
            result["validation"] = matched_trials(partitions["validation"], chosen["threshold"],
                                                  costs=(0, .0005, .001), latency_seconds=0)
            if args.test_report:
                with args.test_report.open("x", encoding="utf-8") as writer:
                    evaluation = matched_trials(partitions["test"], chosen["threshold"],
                                                costs=(0, .0005, .001), latency_seconds=0)
                    json.dump({"manifest": manifest, "parameters": chosen, "locked_test": evaluation}, writer, indent=2)
                result["locked_test"] = "written"
        return result
    data = json.loads(args.input.read_text(encoding="utf-8"))
    if args.action == "replay":
        from research.replay import portfolio_replay

        return asyncio.run(portfolio_replay(
            data, slippage_bps=args.slippage_bps, latency_ms=args.latency_ms,
            block_chase_risk=False if args.allow_chase else None,
        ))
    from research.event_study import event_study
    from research.validation import MODES

    if data["mode"] not in MODES or not data["data_version"]:
        raise ValueError("Event study requires explicit data provenance")
    return {
        "mode": data["mode"], "data_version": data["data_version"],
        "result": asdict(event_study(data["bars"], **data["parameters"])),
    }
