"""The folders the tool was given as `demo`, before it was published, move to suse-demo once."""

from suse_demo import paths


def test_an_old_config_folder_moves_once(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    (tmp_path / "demo" / "secrets" / "e1").mkdir(parents=True)
    (tmp_path / "demo" / "trust.json").write_text("{}")
    assert paths.config_dir() == tmp_path / "suse-demo"
    assert (tmp_path / "suse-demo" / "trust.json").read_text() == "{}"
    assert (tmp_path / "suse-demo" / "secrets" / "e1").is_dir()
    assert not (tmp_path / "demo").exists()


def test_an_old_cache_folder_moves_once(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    (tmp_path / "demo" / "tofu").mkdir(parents=True)
    assert paths.cache_dir() == tmp_path / "suse-demo"
    assert (tmp_path / "suse-demo" / "tofu").is_dir()


def test_another_tools_demo_folder_is_left_alone(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    (tmp_path / "demo").mkdir()
    (tmp_path / "demo" / "settings.ini").write_text("not ours")
    assert paths.config_dir() == tmp_path / "suse-demo"
    assert (tmp_path / "demo" / "settings.ini").is_file()


def test_the_new_folder_wins_when_both_exist(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    (tmp_path / "demo").mkdir()
    (tmp_path / "demo" / "trust.json").write_text('{"old": 1}')
    (tmp_path / "suse-demo").mkdir()
    (tmp_path / "suse-demo" / "trust.json").write_text('{"new": 1}')
    assert (paths.config_dir() / "trust.json").read_text() == '{"new": 1}'
    assert (tmp_path / "demo" / "trust.json").is_file()
