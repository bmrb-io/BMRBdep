""" Catches mistyped e-mail addresses before a deposition is created. """

import logging

import dns.exception
import dns.name
import dns.resolver
from validate_email import validate_email

from bmrbdep.exceptions import RequestError

# How long each DNS lookup may take
_LOOKUP_SECONDS = 3


def _domain_accepts_email(domain: str) -> bool:
    """ Returns whether e-mail can be sent to a domain, going by DNS alone. Raises NXDOMAIN if there is no such
    domain. """

    try:
        # A domain says that it doesn't accept e-mail with a single record naming the root (RFC 7505)
        return any(_.exchange != dns.name.root for _ in dns.resolver.resolve(domain, 'MX', lifetime=_LOOKUP_SECONDS))
    except dns.resolver.NoAnswer:
        pass

    # Without any MX records, e-mail goes to the address of the domain itself (RFC 5321, section 5.1)
    for record_type in ('A', 'AAAA'):
        try:
            dns.resolver.resolve(domain, record_type, lifetime=_LOOKUP_SECONDS)
            return True
        except dns.resolver.NoAnswer:
            pass
    return False


def check_email_address(address: str) -> None:
    """ Raises a RequestError if e-mail definitely can't be sent to an address. This doesn't contact its e-mail
    server, or check that the address exists: receiving the validation e-mail is what proves that. """

    if not validate_email(address):
        raise RequestError("The e-mail you provided is not a valid e-mail. Please check the e-mail you "
                           "provided for typos.")

    domain = address.rsplit('@', 1)[1]
    try:
        if not _domain_accepts_email(domain):
            raise RequestError("The e-mail you provided is invalid. There is no e-mail server at '%s'. (Do you "
                               "have a typo in the part of your e-mail after the @?)" % domain)
    except (dns.resolver.NXDOMAIN, dns.name.LabelTooLong, dns.name.NameTooLong, dns.name.EmptyLabel,
            dns.name.IDNAException):
        raise RequestError("The e-mail you provided is invalid. The domain '%s' is not a valid domain." % domain)
    except dns.exception.DNSException as err:
        # The lookup failed, which says nothing about the address. The depositor has no way around this check, so
        #  let them continue.
        logging.warning("Could not look up the e-mail domain '%s': %r", domain, err)
