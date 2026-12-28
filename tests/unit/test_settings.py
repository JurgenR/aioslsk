import logging

from aioslsk.settings import CredentialsSettings, Settings


def test_credentialsRepr_omitsPassword(caplog):
    password = 's3cret-value'
    credentials = CredentialsSettings(username='user0', password=password)
    settings = Settings(credentials=credentials)

    for rendered in (repr(credentials), str(credentials), repr(settings), str(settings)):
        assert password not in rendered
        assert 'user0' in rendered

    assert credentials.password == password
    assert settings.model_dump()['credentials']['password'] == password
    assert credentials == CredentialsSettings(username='user0', password=password)
    assert credentials != CredentialsSettings(username='user0', password='other-secret')

    with caplog.at_level(logging.WARNING):
        logging.getLogger('aioslsk.settings').warning('%s', settings)
        logging.getLogger('aioslsk.settings').warning('%r', credentials)

    assert password not in caplog.text
