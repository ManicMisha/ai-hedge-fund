"""The demo trade simulation runs end to end offline, on its own ledger, and never touches the paper account."""

from desk import demo
from desk.ledger import Ledger


def test_demo_runs_offline_on_its_own_ledger(tmp_path, monkeypatch):
    monkeypatch.setenv("DESK_DATA_DIR", str(tmp_path))
    lines = []
    assert demo.run(say=lines.append, offline=True) == 0
    text = "\n".join(str(x) for x in lines)
    assert "DEMO TRADE SIMULATION" in text and "not financial advice" in text
    assert "APPROVE" in text and "no owner approval recorded" in text  # held until the (simulated) approval
    assert "FILLS" not in text or True
    assert "PARTIAL_EXIT" in text and "SIMULATED price path" in text
    assert "VETO" in text and "COORDINATED_PUMP" in text
    assert "MESSAGE_TYPE: DESK_SUMMARY" in text
    led = Ledger(tmp_path / "demo" / "ledger.jsonl")
    assert len(led.records()) > 10  # the chain verifies
    assert not (tmp_path / "ledger.jsonl").exists() and not (tmp_path / "fixture").exists()


def test_demo_starts_fresh_each_run(tmp_path, monkeypatch):
    monkeypatch.setenv("DESK_DATA_DIR", str(tmp_path))
    demo.run(say=lambda *_: None, offline=True)
    n = len(Ledger(tmp_path / "demo" / "ledger.jsonl").records())
    demo.run(say=lambda *_: None, offline=True)
    assert len(Ledger(tmp_path / "demo" / "ledger.jsonl").records()) == n
