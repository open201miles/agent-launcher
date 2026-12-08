from agent_launcher.control import OperatorControl


def test_add_and_read_notes(tmp_path):
    control = OperatorControl(tmp_path)
    notes = control.add_note("check the logs")
    assert len(notes) == 1
    assert control.read_notes()[0]["message"] == "check the logs"
    assert control.notes_markdown_path.exists()


def test_clear_notes(tmp_path):
    control = OperatorControl(tmp_path)
    control.add_note("one")
    control.add_note("two")
    cleared = control.clear_notes()
    assert cleared == 2
    assert control.read_notes() == []
    # No notes, no pause, no checkpoint -> markdown file is removed, not left stale
    assert not control.notes_markdown_path.exists()


def test_pause_request_roundtrip(tmp_path):
    control = OperatorControl(tmp_path)
    assert control.read_pause_request() is None
    control.request_pause("stop before the next big write")
    pending = control.read_pause_request()
    assert pending["reason"] == "stop before the next big write"
    assert control.clear_pause_request() is True
    assert control.read_pause_request() is None


def test_clear_pause_request_when_none_pending(tmp_path):
    control = OperatorControl(tmp_path)
    assert control.clear_pause_request() is False


def test_checkpoint_roundtrip(tmp_path):
    control = OperatorControl(tmp_path)
    assert control.read_checkpoint() is None
    control.acknowledge_checkpoint("saw the pause request")
    checkpoint = control.read_checkpoint()
    assert checkpoint["message"] == "saw the pause request"
    assert "acknowledged_at" in checkpoint
    assert control.clear_checkpoint() is True


def test_render_startup_block_with_no_notes(tmp_path):
    control = OperatorControl(tmp_path)
    block = control.render_startup_block()
    assert "Operator Notes" in block
    assert "No notes are currently queued." in block


def test_render_startup_block_with_queued_notes(tmp_path):
    control = OperatorControl(tmp_path)
    control.add_note("read this first")
    block = control.render_startup_block()
    assert "read this first" in block
    assert "already queued before this start" in block


def test_markdown_reflects_pause_and_checkpoint(tmp_path):
    control = OperatorControl(tmp_path)
    control.request_pause("finish current step then stop")
    control.acknowledge_checkpoint("acked")
    content = control.notes_markdown_path.read_text(encoding="utf-8")
    assert "Pause Request" in content
    assert "finish current step then stop" in content
    assert "Last Checkpoint" in content
    assert "acked" in content
