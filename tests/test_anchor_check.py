from unittest.mock import MagicMock

import pandas as pd
import pytest

from quant.tasks import anchor


@pytest.mark.parametrize("correlation,alert", [(0.95, False), (0.949, True)])
def test_anchor_threshold(monkeypatch, tmp_path, correlation, alert):
    service = MagicMock()
    router = MagicMock()
    members = pd.DataFrame({"symbol": ["600000.SH"]})
    monkeypatch.setattr(anchor, "load_members", lambda root: members)
    monkeypatch.setattr(anchor, "load_index_daily", lambda root: members)
    monkeypatch.setattr(anchor, "DefaultBackend", MagicMock())
    monkeypatch.setattr(anchor, "get_settings", MagicMock())
    monkeypatch.setattr(anchor, "build_router", lambda *args, **kwargs: router)
    result = MagicMock(correlation=correlation)
    monkeypatch.setattr(anchor, "run_anchor", lambda *args, **kwargs: result)
    anchor.execute_anchor(
        task_service=service,
        task_id=5,
        connect_fn=MagicMock(),
        data_dir=tmp_path,
        params={"trade_date": "2026-12-30"},
    )
    assert router.send.called == alert
    assert service.fail.called == alert
    assert service.succeed.called != alert
    if alert:
        assert router.send.call_args.args[0].kind == "alert"
