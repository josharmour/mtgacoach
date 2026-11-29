from arenamcp.commentary import setup


def test_discovery_finds_local_announcers_source_without_chatterbox_keys(tmp_path):
    aoa_repo = tmp_path / "arenaonair"
    (aoa_repo / "arenaonair").mkdir(parents=True)
    (aoa_repo / "arenaonair" / "llm_booth.py").write_text("# stub\n")

    result = setup.discover(
        {
            "commentary_python": "/usr/bin/python3",
            "commentary_aoa_source": str(aoa_repo),
            "tts_provider": "chatterbox_local",
            "chatterbox_server_url": "http://old-lan",
            "chatterbox_key_file": "/old.key",
        },
        home=tmp_path,
        repository=tmp_path / "repo",
    )
    assert result.announcers_available is True
    assert result.values == {
        "commentary_python": "/usr/bin/python3",
        "commentary_aoa_source": str(aoa_repo),
    }


def test_discovery_reports_unavailable_when_announcers_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(setup.importlib.util, "find_spec", lambda name: None)
    result = setup.discover({}, home=tmp_path, repository=tmp_path / "repo")
    assert result.announcers_available is False
    assert result.values == {"commentary_python": "", "commentary_aoa_source": ""}
