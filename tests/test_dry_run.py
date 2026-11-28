from app.dry_run import SOURCE, run_dry_run


async def test_historical_tariff_end_to_end():
    output = await run_dry_run()
    result = output["result"]
    assert output["source"] == SOURCE
    assert output["input_characters"] > 35_000
    assert output["market_data"] == "synthetic dry-run OHLCV"
    assert result["priority"] == "P0"
    assert result["backend"] == "local_llm"
    assert output["model_calls"] == 1
    assert output["emitted_topics"] == ["enriched.signals", "trade.proposals"]
    assert "CHASE_RISK" in result["quant"]["flags"]
    assert output["paper"]["signals"] == 1
    assert output["paper"]["observations"] == 3
