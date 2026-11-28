

def test_models_removed_while_being_counted_are_not_installed(tmp_path, monkeypatch):
    """Seen on Windows: the walk met a folder that had just been deleted."""

    from pathlib import Path

    from pitrac_easy_connect.pi import ml_models

    folder = tmp_path / "spin-predictor"
    folder.mkdir()
    (folder / "model.onnx").write_bytes(b"x")

    def vanished(self, pattern):
        raise FileNotFoundError(str(self / "gone"))

    monkeypatch.setattr(Path, "rglob", vanished)
    assert ml_models._files_under(folder) == []
