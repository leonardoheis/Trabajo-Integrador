import pytest

from classiflow.settings import Settings

_SettingsClass = type(Settings)


class TestJwtSecretValidation:
    @pytest.mark.parametrize("value", ["", "your_secret_key"])
    def test_rejects_insecure_default(self, value: str, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("JWT_SECRET_KEY", value)
        with pytest.raises(ValueError, match="JWT_SECRET_KEY"):
            _SettingsClass()

    def test_accepts_a_real_secret(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("JWT_SECRET_KEY", "a-real-32-plus-character-secret-value")
        settings = _SettingsClass()
        assert settings.JWT_SECRET_KEY == "a-real-32-plus-character-secret-value"
