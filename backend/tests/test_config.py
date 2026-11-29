from app.config import setting


def test_external_env_file_is_a_fallback_below_process_environment(tmp_path, monkeypatch):
    external = tmp_path / 'deployment.env'
    external.write_text('REPAIR_CONFIG_TEST=file-value\n', encoding='utf-8')
    monkeypatch.setenv('INTERVIEW_BANK_ENV_FILE', str(external))
    monkeypatch.delenv('REPAIR_CONFIG_TEST', raising=False)
    assert setting('REPAIR_CONFIG_TEST') == 'file-value'
    monkeypatch.setenv('REPAIR_CONFIG_TEST', 'process-value')
    assert setting('REPAIR_CONFIG_TEST') == 'process-value'


def test_explicit_env_path_overrides_external_fallback(tmp_path, monkeypatch):
    external = tmp_path / 'deployment.env'
    explicit = tmp_path / 'test.env'
    external.write_text('REPAIR_CONFIG_TEST=deployment\n', encoding='utf-8')
    explicit.write_text('REPAIR_CONFIG_TEST=explicit\n', encoding='utf-8')
    monkeypatch.setenv('INTERVIEW_BANK_ENV_FILE', str(external))
    monkeypatch.delenv('REPAIR_CONFIG_TEST', raising=False)
    assert setting('REPAIR_CONFIG_TEST', config_path=explicit) == 'explicit'
