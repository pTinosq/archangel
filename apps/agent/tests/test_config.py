from agent import config


def test_the_conversation_uses_the_main_model_unless_given_its_own(monkeypatch):
    monkeypatch.delenv("ARCHANGEL_CHAT_MODEL", raising=False)
    monkeypatch.setenv("ARCHANGEL_MODEL", "cheap/one")
    assert config.chat_model() == "cheap/one"
    monkeypatch.setenv("ARCHANGEL_CHAT_MODEL", "")  # set but empty, as a cleared variable is
    assert config.chat_model() == "cheap/one"
    monkeypatch.setenv("ARCHANGEL_CHAT_MODEL", "strong/two")
    assert config.chat_model() == "strong/two" and config.model() == "cheap/one"
