"""Tester for `config/price_bars.yaml`: skyggen på dagsbarer med én bar per økt."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from bedrock.config.price_bars import PriceBarsConfig, load_price_bars_config

REPO = Path(__file__).resolve().parents[2]


def test_missing_file_means_no_shadow(tmp_path: Path) -> None:
    assert not load_price_bars_config(tmp_path / "finnes_ikke.yaml").shadow


def test_repo_file_is_valid_and_the_shadow_is_on() -> None:
    config = load_price_bars_config(REPO / "config" / "price_bars.yaml")

    assert config.shadow
    assert {"Gold", "Coffee", "Cotton"} < config.contracts.keys()


@pytest.mark.parametrize(
    "text",
    [
        "shadow: sessions",
        "shadwo: true",
        "contracts: {Gold: {root: GC, exchange: CMX, months: GJMQY}}",  # ingen måned
        "session: {roll: 17}",
        "session: {roll_hour: 25}",
        "hourly: {pause_sec: -1}",
    ],
)
def test_mistakes_in_the_file_are_rejected(tmp_path: Path, text: str) -> None:
    path = tmp_path / "price_bars.yaml"
    path.write_text(text)

    with pytest.raises(ValidationError):
        load_price_bars_config(path)


def test_empty_file_gives_defaults(tmp_path: Path) -> None:
    path = tmp_path / "price_bars.yaml"
    path.write_text("# tom\n")

    assert load_price_bars_config(path) == PriceBarsConfig()
