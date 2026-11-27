from autoreel.config import Settings


def test_folders_are_created(tmp_path):
    settings = Settings(data_dir=tmp_path / "data")
    settings.ensure_dirs()

    for folder in (
        settings.uploads_dir,
        settings.work_dir,
        settings.outputs_dir,
        settings.logs_dir,
    ):
        assert folder.is_dir()


def test_default_database_is_sqlite_inside_data_dir(tmp_path):
    settings = Settings(data_dir=tmp_path, database_url=None)
    assert settings.db_url.startswith("sqlite:///")
    assert settings.db_url.endswith("autoreel.db")
