import smtplib

import dns.name
import dns.resolver
import pytest


class MX:
    def __init__(self, exchange):
        self.exchange = dns.name.from_text(exchange)


NO_ANSWER = dns.resolver.NoAnswer
CANNOT_TELL = [dns.resolver.LifetimeTimeout, dns.resolver.NoNameservers, dns.resolver.NoResolverConfiguration]


@pytest.fixture
def new(client, monkeypatch):
    """ Starts a deposition, given what DNS has for the domain of the e-mail address. """

    def _new(records, email='user@example.org', **extra):
        def resolve(domain, record_type, lifetime):
            assert domain == email.rsplit('@')[-1]
            answer = records.get(record_type, NO_ANSWER)
            if isinstance(answer, type):
                # Some of these can't be created without details of the lookup
                raise answer.__new__(answer)
            return answer

        def connect(*_, **__):
            raise AssertionError('Connected to an e-mail server')

        monkeypatch.setattr(dns.resolver, 'resolve', resolve)
        monkeypatch.setattr(smtplib.SMTP, 'connect', connect)
        return client.post('/deposition/new', data={'email': email, 'deposition_nickname': 'test',
                                                    'deposition_type': 'small molecule', **extra})
    return _new


@pytest.mark.parametrize('records', [{'MX': [MX('mail.example.org.')]},
                                     {'A': ['192.0.2.1']},
                                     {'AAAA': ['2001:db8::1']},
                                     *({'MX': _} for _ in CANNOT_TELL),
                                     *({'A': _} for _ in CANNOT_TELL)])
def test_accepted(new, sent, records):
    assert new(records).status_code == 200
    assert sent[-1].recipients == ['user@example.org']


@pytest.mark.parametrize('records, message', [({}, 'no e-mail server'),
                                              ({'MX': [MX('.')], 'A': ['192.0.2.1']}, 'no e-mail server'),
                                              ({'MX': dns.resolver.NXDOMAIN}, 'not a valid domain'),
                                              ({'MX': dns.name.LabelTooLong}, 'not a valid domain')])
def test_refused(new, sent, records, message):
    response = new(records)
    assert response.status_code == 400
    assert message in response.get_json()['error']
    assert not sent


def test_malformed_address_is_refused(new):
    response = new({}, email='not an address')
    assert response.status_code == 400
    assert 'typos' in response.get_json()['error']


def test_check_can_be_skipped(new):
    """ nmrhub_api does this. """

    assert new({'MX': dns.resolver.NXDOMAIN}, skip_validation='true').status_code == 200
